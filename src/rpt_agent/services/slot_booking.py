"""Find and book appointment slots for the voice agent.

find_slots answers "when can I come in?" from the local slot cache: the lead's
location and case type pick the clinicians (the client's assignment list), the
caller's wish picks the date range, and the three nearest open times are
offered and remembered for the call.

book_slot books one of those times. It follows the usual pattern for booking
against a calendar we do not own:

1. Hold the slot locally (one active hold per slot, enforced by a unique index),
   so two calls can never book the same time.
2. Re-check that one slot live in Stride; the cache only decides what to offer.
3. Create patient, case, appointment, saving each Stride id as soon as it
   exists, so a retry resumes instead of duplicating.
4. Stride's own overlap check (is_pending=true) is the final guard.
5. An unclear result (a timeout after Stride may have saved) is never retried
   blindly: the booking is marked unknown and staff are asked to confirm.

Every reply is one plain line for the voice model. A live call cannot wait, so
Stride is called with a short timeout and no retries, and the whole tool stops
before booking_tool_deadline_seconds.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from ..config import Settings, get_settings
from ..db import transaction
from ..observability import WorkflowTrace
from ..providers import ProviderClients, ProviderError
from .availability_sync import (
    booking_now,
    cache_chunks,
    chunk_max_age,
    sync_target,
    sync_targets,
)
from .clinic_directory import (
    FEMALE_SQL_PATTERN,
    MALE_SQL_PATTERN,
    PELVIC_SQL_PATTERN,
    Directory,
    is_pelvic,
    load_directory,
    not_offered_sentence,
    pelvic_fits,
)
from .lead_review import demo_code_for_reason
from .lead_status import mark_booked
from .review import flag_lead_for_review
from .sheet_sync import enqueue_sheet_update

WHEN_VALUES = (
    "earliest", "today", "tomorrow", "this_week", "next_week", "in_two_weeks", "specific_date",
    "next_month", "specific_month",
)
TIME_OF_DAY = {
    "morning": (clock_time(0, 0), clock_time(12, 0)),
    "afternoon": (clock_time(12, 0), clock_time(17, 0)),
    "evening": (clock_time(17, 0), clock_time(23, 59, 59)),
}
OFFER_COUNT = 3
# Rows read per therapist when offers are spread over therapists (search_slots `spread`).
SPREAD_ROWS_PER_THERAPIST = 10
# A booking may use any slot this call was offered within this window.
OFFER_MEMORY = timedelta(minutes=60)
# A text conversation is slow: the patient may answer the offered times hours later (SMS agent plan
# 1d, owner 2026-11-02), so offers made by text are kept for a day. Conversation keys "sms:<lead_id>".
SMS_CONVERSATION_PREFIX = "sms:"
SMS_OFFER_MEMORY = timedelta(hours=24)

logger = logging.getLogger(__name__)


def offer_memory(call_key: str) -> timedelta:
    return SMS_OFFER_MEMORY if call_key.startswith(SMS_CONVERSATION_PREFIX) else OFFER_MEMORY
NAME_PREFIXES = {"dr", "doctor", "mr", "mrs", "ms", "miss"}
# A request for a female or male therapist instead of a name (owner, 2026-11-27): "a female
# therapist", "male", "a woman". The agents pass it as the therapist name; clinicians.gender
# (migration 061) decides. Filler words may come with it; any other word makes it a name.
GENDER_WORDS = {
    "female": "female", "woman": "female", "women": "female", "lady": "female", "ladies": "female",
    "girl": "female",
    "male": "male", "man": "male", "men": "male",
}
GENDER_FILLER = {"a", "an", "any", "the", "therapist", "therapists", "provider", "providers",
                 "pt", "physical", "physiotherapist", "physio", "clinician", "specialist",
                 "practitioner", "pelvic", "health", "one", "someone", "please", "only", "with",
                 "i", "d", "id", "would", "like", "prefer", "preferably", "rather", "want",
                 "need", "see", "if", "possible"}


class BookingToolError(Exception):
    """A failure the caller cannot fix; sent to Vapi as the tool's error."""


class WhichService(ValueError):
    """WHICH_SERVICE: the case fits several services (`fits`); the agent asks which one."""

    def __init__(self, message: str, fits: list[str]):
        super().__init__(message)
        self.fits = fits


@dataclass
class BookingContext:
    lead: dict[str, Any]
    location: dict[str, Any]
    case_type: dict[str, Any]
    clinicians: list[dict[str, Any]]
    now_local: datetime
    settings: Settings = field(repr=False)
    sync_state: dict[int, dict[str, Any]] = field(default_factory=dict)
    booking_enabled: bool = False
    # SMS "anything else?" (owner, 2026-11-29): only times after this clinic-local moment (the last
    # time already offered), so the rest of that day comes before later days. None = as before.
    offered_until: datetime | None = None

    @property
    def timezone(self) -> str:
        return self.location["timezone"]


# ---------------------------------------------------------------------------
# Context: lead -> location -> case type -> clinicians
# ---------------------------------------------------------------------------

# One round trip loads everything a tool needs: the database is ~170 ms away
# from the API, so separate queries add up to seconds on a live call.
CONTEXT_SQL = """
with lead as (
  select id,practice_id,status,location,lead_type,email,phone_e164,stride_patient_id,
         stride_case_id,is_test
  from leads where id=%(lead_id)s
), loc as (
  select bl.id,bl.name,bl.stride_location_id,bl.timezone,bl.city,bl.state,bl.zip
  from booking_locations bl, lead
  where bl.practice_id=lead.practice_id and bl.is_active
    and lower(bl.name)=lower(coalesce(nullif(%(location)s,''),lead.location,''))
), wanted as (
  select w.name,w.spoken,w.name ~ '__PELVIC__' as pelvic,
         case when w.name ~ '__FEMALE__' and w.name !~ '__MALE__' then 'female'
              when w.name ~ '__MALE__' and w.name !~ '__FEMALE__' then 'male' end as gender
  from (select lower(trim(coalesce(nullif(%(case_type)s,''),lead.lead_type,''))) as name,
               %(case_type)s<>'' as spoken from lead) w
), pelvic_fit as (
  -- A pelvic case ("Pelvic floor", "pelvic PT") that names no service exactly: the services named
  -- pelvic, less the other gender's when the case names one (clinic_directory.pelvic_fits).
  select s.id from (
    select ct.id,case when lower(ct.name) ~ '__FEMALE__' and lower(ct.name) !~ '__MALE__' then 'female'
                      when lower(ct.name) ~ '__MALE__' and lower(ct.name) !~ '__FEMALE__' then 'male'
                 end as gender
    from case_types ct, lead
    where ct.practice_id=lead.practice_id and ct.is_active and lower(ct.name) ~ '__PELVIC__'
  ) s, wanted
  where wanted.pelvic and (wanted.gender is null or s.gender is null or s.gender=wanted.gender)
), kind as (
  -- The service said on the call wins, else the lead's case from the Sheet. Each matches the name
  -- or one of its aliases ("Ortho", "pelvic floor"), else a unique partial match ("pelvic"), else
  -- the one pelvic service a pelvic case fits; only the Sheet's case may fall back to the practice
  -- default (seen on demo 2026-10-14: "Pelvic" in the Sheet used to get the default case).
  select id,name,stride_appointment_type_id,duration_minutes from (
    select ct.id,ct.name,ct.stride_appointment_type_id,ct.duration_minutes,
      case when lower(ct.name)=wanted.name
                or wanted.name=any(select lower(alias) from unnest(ct.aliases) alias) then 0
           when wanted.name<>'' and strpos(lower(ct.name),wanted.name)>0
                and (select count(*) from case_types other
                      where other.practice_id=ct.practice_id and other.is_active
                        and strpos(lower(other.name),wanted.name)>0)=1 then 1
           when ct.id in (select id from pelvic_fit) and (select count(*) from pelvic_fit)=1 then 2
           -- Not for a case that fits several services ("pelvic": the male and the female
           -- evaluation, 2026-11-27): that gets WHICH_SERVICE, never the default. Never for a
           -- pelvic case (2026-12-11, "Pelvic floor" got an orthopedic therapist): it is a pelvic
           -- service, WHICH_SERVICE or UNKNOWN_SERVICE.
           when ct.is_default and not wanted.spoken and not wanted.pelvic
                and (select count(*) from case_types other
                      where other.practice_id=ct.practice_id and other.is_active
                        and wanted.name<>'' and strpos(lower(other.name),wanted.name)>0)<2 then 3
      end as rank
    from case_types ct, lead, wanted
    where ct.practice_id=lead.practice_id and ct.is_active
  ) ranked where rank is not null order by rank limit 1
)
select row_to_json(lead) as lead,
       (select row_to_json(loc) from loc) as location,
       (select row_to_json(kind) from kind) as case_type,
       (select coalesce(json_agg(json_build_object('id',c.id,'stride_user_id',c.stride_user_id,
                'display_name',c.display_name,'credentials',c.credentials,'bio',c.bio,
                'gender',c.gender)
                order by c.display_name),'[]'::json)
          from clinician_assignments ca join clinicians c on c.id=ca.clinician_id and c.is_active
         where ca.is_active and ca.booking_location_id=(select id from loc)
           and ca.case_type_id=(select id from kind)) as clinicians,
       (select json_object_agg(s.chunk, json_build_object('last_success_at',s.last_success_at,
                'window_start',s.window_start))
          from availability_sync_state s
         where s.booking_location_id=(select id from loc)
           and s.duration_minutes=(select duration_minutes from kind)) as sync_state,
       (select string_agg(bl.name, ', ' order by bl.name) from booking_locations bl
         where bl.practice_id=lead.practice_id and bl.is_active) as location_names,
       (select string_agg(ct.name, ', ' order by ct.name) from case_types ct
         where ct.practice_id=lead.practice_id and ct.is_active) as case_type_names,
       (select string_agg(ct.name||' = '||array_to_string(ct.aliases, ', '), '; ' order by ct.name)
          from case_types ct where ct.practice_id=lead.practice_id and ct.is_active
           and cardinality(ct.aliases)>0) as service_aliases,
       -- What this clinic offers and where this service is offered (v_location_services, migration
       -- 059): a pair that is not offered gets one plain sentence, no second round trip.
       (select coalesce(json_agg(vs.case_type_name order by vs.case_type_name),'[]'::json)
          from v_location_services vs where vs.booking_location_id=(select id from loc))
         as location_services,
       (select coalesce(json_agg(vs.location_name order by vs.location_name),'[]'::json)
          from v_location_services vs where vs.case_type_id=(select id from kind)) as service_locations,
       coalesce((select stride_booking_enabled from practice_settings ps
                  where ps.practice_id=lead.practice_id), false) as booking_enabled
from lead
""".replace("__PELVIC__", PELVIC_SQL_PATTERN).replace("__FEMALE__", FEMALE_SQL_PATTERN).replace(
    "__MALE__", MALE_SQL_PATTERN)


# The SMS agent's test chat (sandbox) talks to a made-up lead that is not in the database: the same
# context query with the lead's fields given instead of read, so clinic, case type, clinicians and the
# holiday rules are exactly the booking engine's (SMS agent plan section 12).
SANDBOX_CONTEXT_SQL = """
with lead as (
  select null::uuid as id,%(practice_id)s::bigint as practice_id,null::text as status,
         %(lead_location)s::text as location,%(lead_type)s::text as lead_type,null::text as email,
         null::text as phone_e164,null::bigint as stride_patient_id,null::bigint as stride_case_id,
         true as is_test
""" + CONTEXT_SQL[CONTEXT_SQL.index("), loc as"):]


def load_context(
    conn, lead_id: str, *, location_name: str | None = None, case_type_name: str | None = None,
    settings: Settings | None = None, call_key: str | None = None,
) -> BookingContext:
    """`call_key` (find_slots, book_slot): a lead whose case fits several services ("Pelvic floor")
    and a tool call that names none uses the service of the times offered on this call."""
    settings = settings or get_settings()
    wanted_case = (case_type_name or "").strip()

    def context_row(case: str):
        row = conn.execute(
            CONTEXT_SQL,
            {"lead_id": lead_id, "location": (location_name or "").strip(), "case_type": case},
        ).fetchone()
        if not row:
            raise BookingToolError("I could not find this patient's record.")
        return row

    row = context_row(wanted_case)
    try:
        return _context_from_row(row, location_name, wanted_case, settings)
    except ValueError as error:
        picked = _picked_service(conn, row, wanted_case, call_key, error)
        if not picked:
            raise
    return _context_from_row(context_row(picked), location_name, picked, settings)


def _picked_service(conn, row, wanted_case: str, call_key: str | None,
                    error: ValueError) -> str | None:
    """The service a WHICH_SERVICE / UNKNOWN_SERVICE reply already has an answer for, else None.

    Breaker 2026-12-11, for a "Pelvic floor" lead (no service on file):
    - a tool call with no case_type after a search for one pelvic evaluation on this call (the
      prompt books with "never case_type") would ask female or male again: the service offered on
      this call is the answer;
    - a bare gender word as case_type ("male", "men") was not a service ("male" is in both pelvic
      names): with a pelvic lead it picks that gender's pelvic evaluation."""
    names = [name for name in (row["case_type_names"] or "").split(", ") if name]
    gender = wanted_gender(wanted_case) if wanted_case else None
    if gender and is_pelvic((row["lead"] or {}).get("lead_type")):
        fits = pelvic_fits(f"pelvic {gender}", names)
        return fits[0] if len(fits) == 1 else None
    if wanted_case or not call_key or not isinstance(error, WhichService):
        return None
    offered = conn.execute(
        "select ct.name from slot_offers o join case_types ct on ct.id=o.case_type_id "
        "where o.call_id=%s and o.lead_id=%s and o.offered_at>now()-%s and ct.name=any(%s) "
        "order by o.offered_at desc limit 1",
        (call_key, row["lead"]["id"], offer_memory(call_key), error.fits),
    ).fetchone()
    return offered["name"] if offered else None


def sandbox_context(
    conn, *, practice_id: int, location_name: str | None, case_type_name: str | None,
    referral_word: str | None = None, settings: Settings | None = None,
    now_local: datetime | None = None,
) -> BookingContext:
    """BookingContext for a made-up lead (SMS agent test chat). Reads only; `now_local` is the test
    chat's clock (None = the booking calendar's now)."""
    settings = settings or get_settings()
    wanted_case = (case_type_name or "").strip()
    row = conn.execute(
        SANDBOX_CONTEXT_SQL,
        {"practice_id": practice_id, "lead_location": (location_name or "").strip(),
         "lead_type": wanted_case or (referral_word or "").strip(),
         "location": (location_name or "").strip(), "case_type": wanted_case},
    ).fetchone()
    if not row:
        raise BookingToolError("No practice is set up for the test chat.")
    context = _context_from_row(row, location_name, wanted_case, settings)
    if now_local is not None:
        tz = ZoneInfo(context.timezone)
        context.now_local = (now_local.replace(tzinfo=tz) if now_local.tzinfo is None
                             else now_local.astimezone(tz))
    return context


def _context_from_row(row, location_name: str | None, wanted_case: str,
                      settings: Settings) -> BookingContext:
    lead, names = row["lead"], row["location_names"] or ""
    wanted = (location_name or lead["location"] or "").strip()
    if not wanted:
        raise ValueError(f"NEED_LOCATION: ask which clinic the caller prefers: {names}.")
    location = row["location"]
    if not location:
        raise ValueError(
            f"UNKNOWN_LOCATION: we have no clinic called {wanted}. Our clinics are {names}."
        )
    case_type = row["case_type"]
    asked_case = wanted_case or str(lead.get("lead_type") or "").strip()
    if not case_type and asked_case:
        # "pelvic" fits both pelvic evaluations (male, female; owner 2026-11-27): ask, never guess,
        # also for a Sheet case typed before the split.
        names = [name for name in (row["case_type_names"] or "").split(", ") if name]
        fits = [name for name in names if asked_case.lower() in name.lower()]
        if not fits:
            # "Pelvic floor", "pelvic PT" (2026-12-11): both pelvic evaluations, never the default.
            fits = pelvic_fits(asked_case, names)
        if len(fits) > 1:
            raise WhichService(
                f"WHICH_SERVICE: {asked_case} could be {' or '.join(fits)}. Ask the caller which "
                "one they need.", fits,
            )
        raise ValueError(
            f"UNKNOWN_SERVICE: we don't book {asked_case}. Our services are "
            f"{row['case_type_names'] or 'none'}. Ask which one they need."
        )
    if not case_type:
        raise BookingToolError("No case type is configured for booking.")
    if not row["clinicians"]:
        raise ValueError(not_offered_message(
            location["name"], case_type["name"], row.get("location_services") or [],
            row.get("service_locations") or []))
    # One entry per cache chunk (availability_sync.cache_chunks): {0: {...}, 1: {...}}.
    sync_state = {
        int(chunk): {
            "last_success_at": datetime.fromisoformat(state["last_success_at"])
            if state["last_success_at"] else None,
            "window_start": date.fromisoformat(state["window_start"])
            if state["window_start"] else None,
        }
        for chunk, state in (row["sync_state"] or {}).items()
    }
    return BookingContext(
        lead=lead, location=location, case_type=case_type, clinicians=row["clinicians"],
        now_local=booking_now(settings, location["timezone"]), settings=settings,
        sync_state=sync_state, booking_enabled=row["booking_enabled"],
    )


def not_offered_message(clinic: str, service: str, clinic_services: list[str],
                        service_clinics: list[str]) -> str:
    """NO_CLINICIANS for a clinic + service that clinic does not offer (owner, 2026-11-26), with the
    directory's plain sentence the agent can repeat ("Laguna Niguel only offers Physical Therapy -
    Pelvic. Physical Therapy is offered at Dana Point and Mission Viejo.") and, when another clinic
    offers it, an "Offered at:" list the SMS prompt branches on."""
    others = [name for name in service_clinics if name.strip().lower() != clinic.strip().lower()]
    sentence = not_offered_sentence(clinic, clinic_services, service, others)
    if others:
        return (f"NO_CLINICIANS: {sentence} Offered at: {', '.join(others)}. "
                "Ask if one of those works.")
    return (f"NO_CLINICIANS: {sentence} Offer to text the booking link or connect them with the "
            "front desk.")


def call_case_variables(conn, lead_id: str) -> dict[str, str]:
    """Call variables for the booking agent: the lead's service and every service we book."""
    row = conn.execute(CONTEXT_SQL, {"lead_id": lead_id, "location": "", "case_type": ""}).fetchone()
    if not row:
        return {"case_type": "", "case_types_offered": "", "service_aliases": ""}
    return {
        "case_type": (row["case_type"] or {}).get("name", ""),
        "case_types_offered": row["case_type_names"] or "",
        # Everyday words per service ("Physical Therapy = ortho, orthopedic; ..."): the agent maps
        # "it's for ortho" to a service instead of asking the caller to pick between names.
        "service_aliases": row["service_aliases"] or "",
    }


def _name_tokens(value: str) -> list[str]:
    tokens = re.findall(r"[a-z]+", value.lower())
    return [token for token in tokens if token not in NAME_PREFIXES]


def wanted_gender(name: str | None) -> str | None:
    """'female' / 'male' when the words ask for a therapist's gender, not a name ("a female
    therapist", "Male", "a woman please"); None for a name or a mix ("female or male")."""
    words = [token for token in _name_tokens(name or "") if token not in GENDER_FILLER]
    genders = {GENDER_WORDS.get(token) for token in words}
    return genders.pop() if words and len(genders) == 1 and None not in genders else None


# A therapist the patient rules out (breaker and reviewer, 2026-11-29): only a value that is
# exactly "not <X>" (or "anyone but <X>" / "anyone except <X>") where <X> is one therapist at this
# clinic or a gender word. Read word by word, "not Alan" matched Alan and the search offered him. Anything else
# ("no preference", "not sure", "Alan but mornings", "not Alen") takes the path it took before.
NOT_PREFIX = re.compile(r"^(?:not|anyone but|anyone except)\s+(.+)$", re.IGNORECASE)
OPPOSITE_GENDER = {"female": "male", "male": "female"}
# Words that turn a name around; only used to never guess a name from such a value (see
# sms_agent_tools.resolve_therapist), never to search.
NEGATION_WORDS = re.compile(r"\b(?:not|no|but|except|excluding|besides|without|other than|"
                            r"apart from|instead of|rather than)\b", re.IGNORECASE)


def ruled_out_words(name: str | None) -> str | None:
    """<X> of a therapist value that is exactly "not <X>" (any case and spacing), else None."""
    found = NOT_PREFIX.match(" ".join(str(name or "").split()))
    return found.group(1) if found and _name_tokens(found.group(1)) else None


def excluded_therapist(clinicians: list[dict[str, Any]], name: str | None) -> dict[str, Any] | None:
    """The one clinician here a "not <X>" value rules out, else None (strict: <X> must match
    exactly one of them, every word, as match_clinicians reads a name)."""
    words = ruled_out_words(name)
    if words is None or wanted_gender(words):
        return None
    hits = [c for c in clinicians if _names_match(c["display_name"], words)]
    return hits[0] if len(hits) == 1 else None


def excluded_gender(name: str | None) -> str | None:
    """A ruled-out gender is a request for the other one: "not female" / "anyone except a man"."""
    words = ruled_out_words(name)
    gender = wanted_gender(words) if words else None
    return OPPOSITE_GENDER[gender] if gender else None


def without(clinicians: list[dict[str, Any]], excluded: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in clinicians if c is not excluded]


def spoken_therapist(clinicians: list[dict[str, Any]], name: str,
                     pool: list[dict[str, Any]] | None = None) -> str:
    """A therapist value in words for a reply: "Thao Nguyen", "a female therapist", "anyone but
    Alan Rome"; else the value as given."""
    if pool is not None and len(pool) == 1:
        return pool[0]["display_name"]
    if gender := gender_request(clinicians, name):
        return f"a {gender} therapist"
    if (excluded := excluded_therapist(clinicians, name)) is not None:
        return f"anyone but {excluded['display_name']}"
    return name


def gender_request(clinicians: list[dict[str, Any]], name: str | None) -> str | None:
    """The gender a therapist request asks for, as match_clinicians reads it: None when the words
    name a real therapist here, or are a name, not a gender (reviewer 2026-11-27)."""
    if opposite := excluded_gender(name):
        return opposite
    gender = wanted_gender(name)
    tokens = _name_tokens(name or "")
    if not gender or any(all(token in _name_tokens(c["display_name"]) for token in tokens)
                         for c in clinicians):
        return None
    return gender


def no_gender_message(context: BookingContext, gender: str,
                      directory: Directory | None = None) -> str:
    """No therapist of that gender sees this service at this clinic. With the clinic directory it
    also says where one does, or that no clinic has one (owner, 2026-11-29: a Dana Point patient
    asking for a woman was sent to Mission Viejo, which has none either)."""
    names = ", ".join(_described(c) for c in context.clinicians)
    service = context.case_type["name"]
    # A therapist with no gender set (clinicians.gender null) is never counted as either, so "no
    # clinic has a female therapist" could be wrong (breaker, 2026-11-29): then the reply only says
    # what our list shows ("lists") and the missing gender is logged for staff to fill in.
    unset = [c["display_name"] for c in context.clinicians if not c.get("gender")]
    if directory is not None:
        unset += [name for _, people in _elsewhere(context, directory,
                                                   lambda therapist: not therapist.gender)
                  for name in people]
    if unset:
        logger.warning("therapist_gender_missing", extra={"count": len(set(unset))})
    has = "lists" if unset else "has"
    reply = (f"NO_THERAPIST_OF_GENDER: no {gender} therapist "
             f"{'is listed for' if unset else 'sees'} {service} patients at "
             f"{context.location['name']}. Therapists there: {names}.")
    if directory is None:
        return (f"{reply} Tell the caller, then ask if any therapist is fine and search again "
                "without a therapist.")
    places = _elsewhere(context, directory, lambda therapist: therapist.gender == gender)
    if places:
        listed = ", ".join(f"{clinic.name} ({_and(people)})" for clinic, people in places)
        others = _or([clinic.name for clinic, _ in places])
        return (f"{reply} A {gender} therapist sees {service} patients at: {listed}. Tell the "
                f"caller, then offer: any therapist here, {others}, or the front desk.")
    return (f"{reply} No clinic {has} a {gender} therapist for {service}. Tell the caller, then "
            "offer: any therapist here or the front desk.")


def no_other_therapist_message(context: BookingContext, excluded: dict[str, Any],
                               directory: Directory | None = None) -> str:
    """Everyone who sees this service at this clinic is the therapist the patient ruled out; with
    the directory, where other therapists see it (reviewer, 2026-11-29)."""
    person, service = excluded["display_name"], context.case_type["name"]
    reply = (f"NO_OTHER_THERAPIST: {person} is the only therapist who sees {service} patients at "
             f"{context.location['name']}. Never search for {person}.")
    places = (_elsewhere(context, directory, lambda therapist: therapist.name != person)
              if directory is not None else [])
    if places:
        listed = ", ".join(f"{clinic.name} ({_and(people)})" for clinic, people in places)
        return (f"{reply} Others see {service} at: {listed}. Offer: "
                f"{_or([clinic.name for clinic, _ in places])}, {person} after all, or the front "
                "desk.")
    if directory is not None:
        return f"{reply} No other clinic has another therapist for {service}. Offer: {person} " \
               "after all, or the front desk."
    return f"{reply} Offer: {person} after all, or the front desk."


# Read by sms_agent_tools.maybe_wrong_surname: keep the wording in one place.
NO_SUCH_NAME_PREFIX = "NO_SUCH_THERAPIST: no therapist named"
SEVERAL_ELSEWHERE_MARK = "who see them elsewhere"


def no_such_therapist_message(context: BookingContext, name: str,
                              directory: Directory | None = None) -> str:
    """No therapist by that name sees this service at this clinic. With the clinic directory the
    reply says what is true (owner, 2026-11-29): they see this service at another clinic (offer it),
    they don't see this service anywhere, or nobody has that name (the reply as before)."""
    here = ", ".join(c["display_name"] for c in context.clinicians)
    service, clinic_name = context.case_type["name"], context.location["name"]
    plain = (f"{NO_SUCH_NAME_PREFIX} {name} sees {service} patients at "
             f"{clinic_name}. Therapists there: {here}. Ask if one of them is fine, or offer the "
             "earliest time with any therapist.")
    if directory is None or not _name_tokens(name):
        return plain
    # Each therapist the words name (match_clinicians' rule) -> the other clinics where they see
    # this service.
    named: dict[int, tuple[str, list[str]]] = {}
    # "female Priya" / "a woman, Priya Desai": the gender words keep the name from matching, so
    # look again with the name words only (breaker, 2026-11-29).
    core = " ".join(t for t in _name_tokens(name)
                    if t not in GENDER_WORDS and t not in GENDER_FILLER)
    spoken = name if any(_names_match(t.name, name) for c in directory.clinics
                         for t in c.therapists) or not core else core
    for clinic in directory.clinics:
        for therapist in clinic.therapists:
            if _names_match(therapist.name, spoken):
                clinics = named.setdefault(therapist.id, (therapist.name, []))[1]
                if clinic.id != context.location["id"] and service in therapist.services:
                    clinics.append(clinic.name)
    elsewhere = [(person, clinics) for person, clinics in named.values() if clinics]
    if len(elsewhere) == 1:
        person, clinics = elsewhere[0]
        return (f"NO_SUCH_THERAPIST: {person} doesn't see {service} patients at {clinic_name}; "
                f"they see them at {_and(clinics)}. Therapists at {clinic_name}: {here}. Offer: "
                f"{_or(clinics)} with {person}, a therapist here, or the front desk.")
    if elsewhere:
        listed = "; ".join(f"{person} at {_and(clinics)}" for person, clinics in elsewhere)
        return (f"NO_SUCH_THERAPIST: no therapist named {name} sees {service} patients at "
                f"{clinic_name}. Therapists named {name} {SEVERAL_ELSEWHERE_MARK}: {listed}. "
                f"Therapists at {clinic_name}: {here}. Ask which one they mean, then offer: that "
                "clinic with that therapist, a therapist here, or the front desk.")
    if named:
        people = [person for person, _ in named.values()]
        verb = "doesn't" if len(people) == 1 else "don't"
        return (f"NO_SUCH_THERAPIST: {_and(people)} {verb} see {service} patients. Therapists "
                f"here: {here}. Ask if one of them is fine, or offer the front desk.")
    return plain


def therapist_directory(conn, context: BookingContext) -> Directory | None:
    """The clinic directory for the NO_SUCH_THERAPIST / NO_THERAPIST_OF_GENDER replies: one query,
    run only on those error paths (None without a connection or practice)."""
    practice_id = context.lead.get("practice_id")
    if conn is None or practice_id is None:
        return None
    try:
        # A savepoint, so a failed read leaves the caller's transaction usable.
        with conn.transaction():
            return load_directory(conn, practice_id)
    except Exception:  # the extra sentence is a nicety: fall back to the plain reply
        logger.exception("therapist_directory_failed")
        return None


def _elsewhere(context: BookingContext, directory: Directory, keep) -> list[tuple[Any, list[str]]]:
    """Other active clinics where a therapist `keep` accepts sees this patient's service, with their
    names, in the directory's clinic order."""
    service = directory.service_by_id(context.case_type["id"])
    if service is None:
        return []
    places = []
    for clinic in directory.clinics:
        if clinic.id == context.location["id"]:
            continue
        people = [t.name for t in clinic.therapists_for(service) if keep(t)]
        if people:
            places.append((clinic, people))
    return places


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _or(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} or {names[-1]}"


def _names_match(display_name: str, name: str) -> bool:
    """Every word the caller said is in the therapist's name ('Dr. Nguyen', 'Thao')."""
    wanted = _name_tokens(name)
    return bool(wanted) and all(token in _name_tokens(display_name) for token in wanted)


def _described(clinician: dict[str, Any]) -> str:
    gender = clinician.get("gender")
    return f"{clinician['display_name']} ({gender})" if gender else clinician["display_name"]


def match_clinicians(clinicians: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    """Every word the caller said must appear in the clinician's name ('Dr. Nguyen', 'Thao'); a
    gender request ("a female therapist") matches every clinician of that gender."""
    wanted = _name_tokens(name)
    if not wanted:
        return []
    if opposite := excluded_gender(name):
        return [clinician for clinician in clinicians if clinician.get("gender") == opposite]
    if (excluded := excluded_therapist(clinicians, name)) is not None:
        return without(clinicians, excluded)  # never the therapist they ruled out
    named = [clinician for clinician in clinicians if _names_match(clinician["display_name"], name)]
    # A real name wins ("Guy Smith" is a person); only then the words as a gender.
    gender = None if named else wanted_gender(name)
    if gender:
        return [clinician for clinician in clinicians if clinician.get("gender") == gender]
    return named


# ---------------------------------------------------------------------------
# Date windows
# ---------------------------------------------------------------------------

def _month_end(first: date) -> date:
    return _add_months(first, 1) - timedelta(days=1)


def _add_months(first: date, months: int) -> date:
    index = first.year * 12 + first.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _spoken_month(first: date) -> str:
    return first.strftime("%B %Y")


def date_window(
    when: str, now_local: datetime, horizon_days: int, specific: date | None = None,
    month: date | None = None,
) -> tuple[date, date]:
    """The days a search looks at. A window past the cache end is answered as too far by _offer."""
    today = now_local.date()
    last = today + timedelta(days=horizon_days - 1)
    monday = today - timedelta(days=today.weekday())
    if when == "earliest":
        return today, last
    if when == "today":
        return today, today
    if when == "tomorrow":
        return today + timedelta(days=1), today + timedelta(days=1)
    if when == "this_week":
        return today, monday + timedelta(days=6)
    if when == "next_week":
        return monday + timedelta(days=7), monday + timedelta(days=13)
    if when == "in_two_weeks":
        return monday + timedelta(days=14), monday + timedelta(days=20)
    if when == "specific_date":
        if specific is None:
            raise ValueError("NEED_DATE: specific_date needs the date as YYYY-MM-DD.")
        if specific < today:
            raise ValueError(
                f"PAST_DATE: {_spoken_date(specific)} has already passed. Ask for another day."
            )
        return specific, specific
    if when == "next_month":
        first = _add_months(today.replace(day=1), 1)
        return first, _month_end(first)
    if when == "specific_month":
        if month is None:
            raise ValueError("NEED_MONTH: specific_month needs the month as YYYY-MM.")
        if _month_end(month) < today:
            raise ValueError(
                f"PAST_DATE: {_spoken_month(month)} has already passed. Ask for another month."
            )
        return max(month, today), _month_end(month)
    raise ValueError(f"BAD_WHEN: when must be one of {', '.join(WHEN_VALUES)}.")


def clinic_real_today(now_local: datetime) -> date:
    """The real date at the clinic (never the pinned demo day); one place, so tests can set it."""
    return datetime.now(now_local.tzinfo).date()


def pinned_calendar_date(asked: date | None, now_local: datetime, pinned: date | None,
                         horizon_days: int, real_today: date | None = None) -> date | None:
    """A day the agent named, moved onto the pinned demo calendar (BOOKING_TODAY_OVERRIDE).

    The agent turns "Thursday afternoon" into a date from the real calendar (its prompt knows today's
    real date), but the demo's openings exist only around the pinned day, so it found nothing (demo
    call 2026-10-20). A date inside the pinned calendar is kept; a real-calendar date keeps its day of
    the week and its distance from today ("this Thursday" -> the first Thursday of the pinned
    calendar, "next Tuesday" a week later). Without a pinned day (production) nothing changes.
    """
    if asked is None or pinned is None:
        return asked
    if pinned <= asked <= pinned + timedelta(days=horizon_days):
        return asked
    real_today = real_today or clinic_real_today(now_local)
    if asked < real_today:
        # A real past day is past, even if it is after the pinned day (Oct 1 with June 15 pinned
        # was called "too far ahead").
        raise ValueError(f"PAST_DATE: {_spoken_date(asked)} has already passed. Ask for another day.")
    moved = pinned + timedelta(days=(asked - real_today).days)
    return moved + timedelta(days=(asked.weekday() - moved.weekday()) % 7)


def pinned_today_or_tomorrow(when: str, now_local: datetime, pinned: date | None,
                             horizon_days: int, real_today: date | None = None) -> date | None:
    """The day a today / tomorrow search looks at on the pinned demo calendar (None: no pin, or
    another search).

    Emma's test 2026-11-12 (a Thursday): "Friday mornings are best" was searched as tomorrow, and
    tomorrow on the calendar pinned to Wed Jul 15 is Thu Jul 16, so Elliot said "nothing Thu Jul 16
    morning". Today and tomorrow now keep their real day of the week, like a named day does.
    """
    if pinned is None or when not in ("today", "tomorrow"):
        return None
    real_today = real_today or clinic_real_today(now_local)
    asked = real_today + timedelta(days=1 if when == "tomorrow" else 0)
    moved = pinned + timedelta(days=(asked - real_today).days)
    return moved + timedelta(days=(asked.weekday() - moved.weekday()) % 7)


def pinned_calendar_month(asked: date | None, now_local: datetime, pinned: date | None,
                          cache_days: int, real_today: date | None = None) -> date | None:
    """A month the agent named (its first day), moved onto the pinned demo calendar.

    Same rule as pinned_calendar_date: a month inside the pinned calendar is kept; a real-calendar
    month keeps its distance from the real month ("December" said in October -> two months after
    the pinned month). Without a pinned day nothing changes.
    """
    if asked is None or pinned is None:
        return asked
    if pinned.replace(day=1) <= asked <= pinned + timedelta(days=cache_days - 1):
        return asked
    real_month = (real_today or clinic_real_today(now_local)).replace(day=1)
    if asked < real_month:
        raise ValueError(
            f"PAST_DATE: {_spoken_month(asked)} has already passed. Ask for another month."
        )
    months = (asked.year - real_month.year) * 12 + asked.month - real_month.month
    return _add_months(pinned.replace(day=1), months)


def _spoken_date(value: date) -> str:
    return value.strftime("%A, %B %d").replace(" 0", " ")


def _spoken_time(value: clock_time) -> str:
    return value.strftime("%I:%M %p").lstrip("0")


def _describe(slot: dict[str, Any]) -> str:
    return (
        f"{_spoken_date(slot['local_date'])} ({slot['local_date'].isoformat()}) at "
        f"{_spoken_time(slot['local_time'])} with {slot['display_name']}"
    )


# ---------------------------------------------------------------------------
# Cache freshness and search
# ---------------------------------------------------------------------------

def _fast_providers(settings: Settings) -> ProviderClients:
    """Stride client for a live call: short timeout, no retries."""
    return ProviderClients(settings.model_copy(update={
        "request_timeout_seconds": settings.booking_stride_timeout_seconds,
        "http_retry_attempts": 1,
    }))


def chunks_for(context: BookingContext, start: date, end: date) -> list[int]:
    """The cache chunks (availability_sync.cache_chunks) a search from start to end reads."""
    chunks = cache_chunks(context.now_local.date(), context.settings.booking_cache_days)
    return [chunk.index for chunk in chunks if chunk.start <= end and chunk.end >= start] or [0]


def stale_chunks(context: BookingContext, chunks: list[int]) -> list[int]:
    """Chunks too old to offer from: never synced, synced on another day, or past their max age."""
    starts = {chunk.index: chunk.start
              for chunk in cache_chunks(context.now_local.date(), context.settings.booking_cache_days)}
    stale = []
    for index in chunks:
        state = context.sync_state.get(index)
        if not (
            state
            and state["last_success_at"] is not None
            and datetime.now(UTC) - state["last_success_at"] < chunk_max_age(context.settings, index)
            and state["window_start"] == starts.get(index)
        ):
            stale.append(index)
    return stale


def cache_is_fresh(context: BookingContext, chunks: list[int] | None = None) -> bool:
    return not stale_chunks(context, chunks if chunks is not None else [0])


def refresh_cache(
    trace: WorkflowTrace, context: BookingContext, providers: ProviderClients,
    chunks: list[int] | None = None,
) -> None:
    """Refresh this location's stale chunks inline when the background sync is late."""
    chunks = chunks if chunks is not None else [0]
    with transaction() as conn:
        targets = [
            target for target in sync_targets(conn, context.location["id"])
            if target["duration_minutes"] == context.case_type["duration_minutes"]
        ]
    if not targets:
        return
    try:
        sync_target(trace, targets[0], providers=providers, settings=context.settings,
                    chunks=chunks)
    except ProviderError:
        # Offer from the older cache; the booking re-checks live anyway.
        trace.log("availability_inline_sync_failed", booking_location_id=context.location["id"])
        if any((context.sync_state.get(index) or {}).get("last_success_at") is None
               for index in chunks):
            raise


# Never offer or book a visit on a clinic holiday (practice_settings.holidays, the list the cadence
# uses: "YYYY-MM-DD" closes the day, {"date": ..., "close": "HH:MM"} closes from that time). The
# Stride sandbox has no holiday blocks, so the agent booked Sat July 4 (2026-10-22). The slot's
# local_date / local_time are at the clinic location's time zone.
NOT_ON_HOLIDAY_SQL = (
    "not exists(select 1 from practice_settings ps "
    "cross join lateral jsonb_array_elements(coalesce(ps.holidays,'[]'::jsonb)) h "
    "where ps.practice_id=s.practice_id "
    "and coalesce(h->>'date', h#>>'{}')=to_char(s.local_date,'YYYY-MM-DD') "
    "and (coalesce(h->>'close','') !~ '^[0-9]{1,2}:[0-9]{2}' "
    "or s.local_time+make_interval(mins=>s.duration_minutes)>(h->>'close')::time))"
)


def search_slots(
    conn,
    context: BookingContext,
    *,
    start: date,
    end: date,
    clinician_ids: list[int],
    time_of_day: str | None = None,
    limit: int = OFFER_COUNT,
    spread: bool = False,
) -> list[dict[str, Any]]:
    """The nearest open times, one per start time. `spread` (times offered on a voice call, owner
    2026-12-10: all three offers were Prajna's while others were free): the earliest time of each
    different therapist first, then a second time from the same therapist only to make up the
    count. A pool of one therapist (a name asked for) gets their nearest times, as before."""
    earliest = context.now_local + timedelta(minutes=context.settings.booking_min_notice_minutes)
    if context.offered_until is not None:
        earliest = max(earliest, context.offered_until + timedelta(seconds=1))
    window = TIME_OF_DAY.get(time_of_day or "")
    rows = conn.execute(
        # per_therapist caps each therapist's rows, so with `spread` one busy therapist's many
        # times cannot fill the 60 rows read and hide the others' earliest times.
        "select id,clinician_id,local_date,local_time,start_utc,end_utc,timezone,display_name,"
        "stride_user_id from (select s.id,s.clinician_id,s.local_date,s.local_time,s.start_utc,"
        "s.end_utc,s.timezone,c.display_name,c.stride_user_id,"
        "row_number() over (partition by s.clinician_id order by s.start_utc) as per_therapist "
        "from availability_slots s "
        "join clinicians c on c.id=s.clinician_id "
        "where s.booking_location_id=%s and s.duration_minutes=%s and s.status='open' "
        "and s.clinician_id = any(%s) and s.start_utc>=%s and s.local_date between %s and %s "
        "and (%s::time is null or s.local_time>=%s::time) "
        "and (%s::time is null or s.local_time<%s::time) "
        # Not while the same therapist has an overlapping time held or booked, at any visit length:
        # since 2026-11-27 Priya and Marcus see 30- and 45-minute visits, so a 9:00 45-minute
        # booking also blocks the 9:00 and 9:30 30-minute times until the next sync.
        "and not exists(select 1 from slot_holds h join availability_slots o on o.id=h.slot_id "
        "where o.clinician_id=s.clinician_id and o.start_utc<s.end_utc and o.end_utc>s.start_utc "
        "and h.status='active' and h.expires_at>now()) "
        "and not exists(select 1 from availability_slots b where b.clinician_id=s.clinician_id "
        "and b.status='booked' and b.start_utc<s.end_utc and b.end_utc>s.start_utc) "
        "and " + NOT_ON_HOLIDAY_SQL + ") found where per_therapist<=%s "
        "order by start_utc,display_name limit 60",
        (
            context.location["id"], context.case_type["duration_minutes"], clinician_ids,
            earliest.astimezone(UTC), start, end,
            window[0] if window else None, window[0] if window else None,
            window[1] if window else None, window[1] if window else None,
            SPREAD_ROWS_PER_THERAPIST if spread else 60,
        ),
    ).fetchall()
    # Several clinicians often share a start time; offer distinct times.
    seen: set[datetime] = set()
    picked: list[dict[str, Any]] = []

    def take(row) -> None:
        seen.add(row["start_utc"])
        picked.append(row)

    if spread:
        therapists: set[Any] = set()
        for row in rows:
            if len(picked) == limit:
                break
            if row["clinician_id"] not in therapists and row["start_utc"] not in seen:
                therapists.add(row["clinician_id"])
                take(row)
    for row in rows:
        if len(picked) == limit:
            break
        if row["start_utc"] not in seen:
            take(row)
    return sorted(picked, key=lambda row: row["start_utc"])


def _remember_offers(conn, call_key: str, context: BookingContext, slots: list[dict]) -> None:
    if slots:
        conn.execute(
            "insert into slot_offers(call_id,lead_id,slot_id,case_type_id) "
            "select %s,%s,unnest(%s::bigint[]),%s",
            (call_key, context.lead["id"], [slot["id"] for slot in slots], context.case_type["id"]),
        )


def _offer_text(slots: list[dict[str, Any]]) -> str:
    return "; ".join(f"({index}) {_describe(slot)}" for index, slot in enumerate(slots, 1))


BOOK_HINT = (
    "Offer these times in plain words, without the numbers in brackets or the dates in "
    "parentheses. When the caller picks one, call book_appointment with that date (YYYY-MM-DD) "
    "and time."
)


def _long_date(value: date) -> str:
    return value.strftime("%A, %B %d, %Y").replace(" 0", " ")


# Searches for a day or month the caller named; their replies leave out the last-bookable-day note
# unless the day is too far ahead.
NAMED_WHEN = ("specific_date", "specific_month", "next_month")


def _today_note(context: BookingContext) -> str:
    """The booking calendar's today, which the agent must use for dates the caller says, and how far
    ahead we book, so it can answer "how far out can I book?" (chat simulation, 2026-10-23)."""
    return (
        f"Calendar today: {_long_date(context.now_local.date())}. Last bookable day: "
        f"{_long_date(_booking_end(context))}; searches without a named date or month look up to "
        f"{_spoken_date(_horizon_end(context))}."
    )


def find_slots(
    trace: WorkflowTrace,
    *,
    lead_id: str,
    call_id: str | None,
    when: str,
    specific_date: date | None = None,
    time_of_day: str | None = None,
    clinician_name: str | None = None,
    location_name: str | None = None,
    case_type_name: str | None = None,
    month: date | None = None,
    settings: Settings | None = None,
    providers: ProviderClients | None = None,
    same_day_first: bool = False,
    after: clock_time | None = None,
    forward_first: bool = False,
    spread: bool = False,
) -> str:
    """`spread` (voice agent only, owner 2026-12-10): the times offered are the earliest of
    different therapists (search_slots). The SMS agent leaves it off: its "anything else?" search
    starts after the last time it listed, so its offers must be the earliest times with no gaps."""
    settings = settings or get_settings()
    providers = providers or _fast_providers(settings)
    if time_of_day and time_of_day not in TIME_OF_DAY:
        raise ValueError("BAD_TIME_OF_DAY: time_of_day must be morning, afternoon or evening.")
    call_key = call_id or f"direct:{lead_id}"
    # Normal case (fresh cache): load, search and remember offers in one transaction.
    with transaction() as conn:
        context = load_context(conn, lead_id, location_name=location_name,
                               case_type_name=case_type_name, settings=settings,
                               call_key=call_key)
        search = _search(context, settings, when=when, specific_date=specific_date, month=month,
                         clinician_name=clinician_name, conn=conn)
        if isinstance(search, str):
            return search
        _only_after(context, search, when, after)
        # A default search reads only the first chunk, as before; a later date or month also
        # reads the chunk(s) it falls in (its fallbacks use whatever else is cached).
        needed = sorted({0, *chunks_for(context, search.start,
                                        min(search.end, _search_limit(context, search.end)))})
        stale = stale_chunks(context, needed)
        if not stale:
            return _offer(trace, conn, context, call_key, search, time_of_day, clinician_name, when,
                          same_day_first=same_day_first, forward_first=forward_first,
                          spread=spread)
    refresh_cache(trace, context, providers, stale)
    with transaction() as conn:
        return _offer(trace, conn, context, call_key, search, time_of_day, clinician_name, when,
                      same_day_first=same_day_first, forward_first=forward_first, spread=spread)


def find_slots_readonly(
    trace: WorkflowTrace,
    conn,
    context: BookingContext,
    *,
    when: str,
    specific_date: date | None = None,
    time_of_day: str | None = None,
    clinician_name: str | None = None,
    month: date | None = None,
    same_day_first: bool = False,
    after: clock_time | None = None,
    forward_first: bool = False,
    spread: bool = False,
) -> str:
    """find_slots for the SMS agent's test chat: the same search and reply on the cached openings,
    but nothing is remembered and Stride is never called (the sandbox writes nothing)."""
    if time_of_day and time_of_day not in TIME_OF_DAY:
        raise ValueError("BAD_TIME_OF_DAY: time_of_day must be morning, afternoon or evening.")
    search = _search(context, context.settings, when=when, specific_date=specific_date,
                     month=month, clinician_name=clinician_name, conn=conn)
    if isinstance(search, str):
        return search
    _only_after(context, search, when, after)
    return _offer(trace, conn, context, None, search, time_of_day, clinician_name, when,
                  same_day_first=same_day_first, forward_first=forward_first, spread=spread)


def _only_after(context: BookingContext, search: _Search, when: str,
                after: clock_time | None) -> None:
    """SMS "anything else?": the search starts after `after` on the day asked (specific_date), so
    the rest of that day comes first, then later days. The voice agent never passes it."""
    if after is None:
        return
    if when != "specific_date":
        raise ValueError("BAD_AFTER_TIME: after_time needs when=specific_date with the day of the "
                         "last time offered.")
    context.offered_until = datetime.combine(search.start, after,
                                             tzinfo=ZoneInfo(context.timezone))


@dataclass
class _Search:
    start: date
    end: date
    pool: list[dict[str, Any]]
    asked: str | None
    moved: str


def _search(context: BookingContext, settings: Settings, *, when: str,
            specific_date: date | None, month: date | None,
            clinician_name: str | None, conn=None) -> _Search | str:
    """The days and clinicians a search looks at, or the NO_SUCH_THERAPIST reply. `conn` reads the
    clinic directory for the no-such-therapist / no-gender replies (other clinics); without one they
    name only this clinic."""
    if when == "specific_month" and month is None and specific_date is not None:
        month = specific_date.replace(day=1)  # the model sent a day of the month instead
    if when != "specific_date":
        specific_date = None
    month = month.replace(day=1) if when == "specific_month" and month else None
    # As the caller said it, for the too-far reply.
    asked = (_spoken_date(specific_date) if specific_date
             else _spoken_month(month) if month else None)
    asked_date, asked_month = specific_date, month
    specific_date = pinned_calendar_date(specific_date, context.now_local,
                                         settings.booking_today_override,
                                         settings.booking_cache_days)
    month = pinned_calendar_month(month, context.now_local, settings.booking_today_override,
                                  settings.booking_cache_days)
    # The demo pin moved the asked day or month: the reply says it is the answer to it.
    moved = (f" for the day asked (on the booking calendar: {_spoken_date(specific_date)})"
             if specific_date and specific_date != asked_date
             else f" for the month asked (on the booking calendar: {_spoken_month(month)})"
             if month and month != asked_month else "")
    start, end = date_window(when, context.now_local, settings.booking_horizon_days,
                             specific_date, month)
    day = pinned_today_or_tomorrow(when, context.now_local, settings.booking_today_override,
                                   settings.booking_horizon_days)
    if day is not None:
        start = end = day
        # With the year, so the SMS agent can name the day searched (sms_agent_tools.name_search_day).
        moved = f" (on the booking calendar: {_long_date(day)})"
    pool = context.clinicians
    if clinician_name:
        pool = match_clinicians(context.clinicians, clinician_name)
        if not pool and (excluded := excluded_therapist(context.clinicians,
                                                        clinician_name)) is not None:
            return no_other_therapist_message(context, excluded,
                                              therapist_directory(conn, context))
        if not pool and (gender := gender_request(context.clinicians, clinician_name)):
            return no_gender_message(context, gender, therapist_directory(conn, context))
        if not pool:
            return no_such_therapist_message(context, clinician_name,
                                             therapist_directory(conn, context))
    return _Search(start, end, pool, asked, moved)


def _horizon_end(context: BookingContext) -> date:
    """The last day a default search looks at (booking_horizon_days from the calendar's today)."""
    return context.now_local.date() + timedelta(days=context.settings.booking_horizon_days - 1)


def _booking_end(context: BookingContext) -> date:
    """The last day we cache and book (booking_cache_days from the booking calendar's today)."""
    return context.now_local.date() + timedelta(days=context.settings.booking_cache_days - 1)


def _search_limit(context: BookingContext, end: date) -> date:
    """How far a search and its fallbacks look: the default window for a default search (exactly
    as before 2026-10-23), the whole cache for a named later date or month."""
    return _horizon_end(context) if end <= _horizon_end(context) else _booking_end(context)


def _too_far_note(asked: str, booking_end: date) -> str:
    return (
        f"{asked} is too far ahead to book yet; we can only book up to "
        f"{_spoken_date(booking_end)}."
    )


def _offer(
    trace: WorkflowTrace, conn, context: BookingContext, call_key: str | None, search: _Search,
    time_of_day: str | None, clinician_name: str | None, when: str, *, same_day_first: bool = False,
    forward_first: bool = False, spread: bool = False,
) -> str:
    """The reply to a search; `call_key` None = read-only (the SMS test chat): nothing remembered.

    `same_day_first` (SMS agent, client 2026-11-17): nothing at the time of day asked offers the
    other times on the day(s) asked before any later day ("Friday mornings" -> Friday afternoon).
    `forward_first` (SMS agent, owner 2026-11-29): nothing in the range asked looks on to the last
    bookable day before the nearest times from today, which can be earlier than the day asked
    (c11: the week of Dec 21 got Nov 30). Off = the reply as before (voice).
    """
    start, end, pool, asked, moved = (search.start, search.end, search.pool, search.asked,
                                      search.moved)
    ids = [clinician["id"] for clinician in pool]
    where = f"{context.case_type['name']} at {context.location['name']}"
    gender = gender_request(context.clinicians, clinician_name)
    who = f" with {spoken_therapist(context.clinicians, clinician_name, pool)}" if (
        clinician_name and (len(pool) == 1 or gender
                            or excluded_therapist(context.clinicians, clinician_name))) else ""
    today, horizon_end = context.now_local.date(), _search_limit(context, end)
    too_far = start > _booking_end(context)
    # The calendar and last-bookable-day note only where it is needed: a too-far reply, and a search
    # without a named day or month. On a named day inside the window it made the agent compare the
    # real date with the pinned last day and say "too far ahead" although times were found (chat
    # sims 2026-10-23: November 30, Thanksgiving, December 2 with June 15 pinned).
    named = when in NAMED_WHEN
    limits = f" {_today_note(context)}" if too_far or not named else ""
    if not too_far:
        slots = search_slots(conn, context, start=start, end=min(end, horizon_end),
                             clinician_ids=ids, time_of_day=time_of_day, spread=spread)
        if slots:
            if call_key is not None:
                _remember_offers(conn, call_key, context, slots)
            trace.log("slots_offered", count=len(slots), when=when)
            return f"OPENINGS for {where}{who}{moved}: {_offer_text(slots)}. {BOOK_HINT}{limits}"
    # Nothing in the wished-for range: the next times after it (the time of day first), else the
    # nearest times from today. Searching only after it said NO_OPENINGS when the asked day was
    # late in the window, or past it, although earlier days were open (QA 2026-10-22: Nov 26
    # asked, 35 days out; Thanksgiving, the last day).
    tries = [] if too_far else [(end + timedelta(days=1), horizon_end, time_of_day, "Next")]
    if same_day_first and time_of_day and not too_far:
        tries.insert(0, (start, min(end, horizon_end), None, "Same day"))
    if time_of_day and not too_far:
        tries.append((start, horizon_end, None, "Next"))
    if forward_first and not too_far and _booking_end(context) > horizon_end:
        tries.append((end + timedelta(days=1), _booking_end(context), time_of_day, "Next"))
        if time_of_day:
            tries.append((end + timedelta(days=1), _booking_end(context), None, "Next"))
    tries.append((today, horizon_end, time_of_day, "Nearest"))
    if time_of_day:
        tries.append((today, horizon_end, None, "Nearest"))
    later: list[dict[str, Any]] = []
    for since, until, wanted_time, label in tries:
        if since <= until:
            later = search_slots(conn, context, start=since, end=until, clinician_ids=ids,
                                 time_of_day=wanted_time, spread=spread)
        if later:
            break
    note = _too_far_note(asked or _spoken_date(start), horizon_end) + " " if too_far else ""
    if not later:
        return _no_openings(context, pool, clinician_name, note,
                            days=(horizon_end - today).days + 1)
    if call_key is not None:
        _remember_offers(conn, call_key, context, later)
    trace.log("slots_offered", count=len(later), when=when, fallback=True, too_far=too_far)
    if too_far:
        # NOTHING_IN_RANGE is a code the prompt already offers the listed times for.
        return (
            f"NOTHING_IN_RANGE: {note}Tell the caller that, then offer the nearest openings for "
            f"{where}{who}: {_offer_text(later)}. {BOOK_HINT}{limits}"
        )
    if label == "Same day":
        return (
            f"NOTHING_IN_RANGE: no {where}{who} {time_of_day} openings{moved}. "
            f"Other times on the day asked: {_offer_text(later)}. {BOOK_HINT}{limits}"
        )
    if label == "Nearest" and forward_first:
        return (
            f"NOTHING_IN_RANGE: no {where}{who} openings{moved} on or after the day asked. Say "
            f"there is nothing that day or later; the nearest openings are before it: {_offer_text(later)}. {BOOK_HINT}{limits}"
        )
    if label == "Nearest":
        return (
            f"NOTHING_IN_RANGE: no {where}{who} openings{moved} for that time or later. "
            f"Nearest openings: {_offer_text(later)}. {BOOK_HINT}{limits}"
        )
    return (
        f"NOTHING_IN_RANGE: no {where}{who} openings{moved} for that time. "
        f"Next openings: {_offer_text(later)}. {BOOK_HINT}{limits}"
    )


def _no_openings(context: BookingContext, pool: list[dict[str, Any]], clinician_name: str | None,
                 note: str = "", *, days: int) -> str:
    if (excluded := excluded_therapist(context.clinicians, clinician_name)) is not None:
        # Reviewer / breaker 2026-11-29: "search again without a therapist" would offer the very
        # therapist they ruled out, and pool[0] named only one of the others.
        person = excluded["display_name"]
        return (
            f"NO_OPENINGS_FOR_THERAPIST: {note}No one but {person} has {context.case_type['name']} "
            f"openings at {context.location['name']} in the next {days} days. Never search "
            f"without a therapist (that offers {person}). Ask if {person} is fine after all, or "
            "offer the front desk; another clinic only if the patient names one."
        )
    gender = gender_request(context.clinicians, clinician_name)
    if gender and len(pool) < len(context.clinicians):
        return (
            f"NO_OPENINGS_FOR_THERAPIST: {note}No {gender} therapist has openings in the next "
            f"{days} days. Ask if any other therapist is fine, then search again without a "
            "therapist name."
        )
    if clinician_name and len(pool) < len(context.clinicians):
        return (
            f"NO_OPENINGS_FOR_THERAPIST: {note}{pool[0]['display_name']} has no openings in the "
            f"next {days} days. Ask if any other therapist is fine, then search again without a "
            "therapist name."
        )
    # After the too-far note the sentence starts again, so "No".
    return (
        f"NO_OPENINGS: {note}{'No' if note else 'no'} {context.case_type['name']} at "
        f"{context.location['name']} openings in the next {days} days. Offer to text the booking "
        "link or transfer to the team."
    )


def list_providers(
    *, lead_id: str, location_name: str | None = None, case_type_name: str | None = None,
    settings: Settings | None = None,
) -> str:
    """Who the caller can see: clinicians for this service at this clinic, from our own tables."""
    with transaction() as conn:
        context = load_context(conn, lead_id, location_name=location_name,
                               case_type_name=case_type_name, settings=settings)
    return providers_text(context)


def providers_text(context: BookingContext) -> str:
    """The PROVIDERS reply for a loaded context (voice tool, SMS agent and its test chat)."""
    people = []
    for clinician in context.clinicians:
        details = "; ".join(
            part for part in (clinician.get("gender"), clinician.get("credentials"),
                              clinician.get("bio")) if part
        )
        people.append(f"{clinician['display_name']}" + (f" ({details})" if details else ""))
    return (
        f"PROVIDERS for {context.case_type['name']} at {context.location['name']}: "
        f"{'; '.join(people)}. Answer only from this list; do not add anything else about them. "
        "Then ask if they would like one of them, or whoever is available first."
    )


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------

# Another patient's live hold on an overlapping time of the same therapist (any visit length).
OVERLAP_HOLD_SQL = (
    "select 1 from slot_holds h join availability_slots o on o.id=h.slot_id "
    "join availability_slots me on me.id=%s "
    "where h.id<>%s and h.lead_id<>%s and h.status='active' and h.expires_at>now() "
    "and o.clinician_id=me.clinician_id and o.start_utc<me.end_utc and o.end_utc>me.start_utc "
    "limit 1"
)

@dataclass
class Patient:
    first_name: str
    last_name: str
    date_of_birth: date
    email: str | None = None


def clean_spelled_name(value: str) -> str:
    """Rejoin a name the voice model split while copying spelled letters ('Chaub h ary').

    Only when a stray single letter is present: real multi-word names ('De La Cruz')
    have no one-letter parts and are left alone.
    """
    parts = value.split()
    if len(parts) > 1 and any(len(part) == 1 for part in parts):
        joined = "".join(parts)
        return joined[:1].upper() + joined[1:].lower()
    return value


def birth_date_today(context: BookingContext) -> date:
    """The real clinic date, for checking a date of birth (voice and text).

    Never the demo's pinned booking calendar (BOOKING_TODAY_OVERRIDE): with it pinned to Jul 15 2026,
    a date of birth after that day was "not possible" and every booking by text failed with
    BAD_DATE_OF_BIRTH (test chat, 2026-11-03). Without a pinned day (production) this is the same
    date as before."""
    return datetime.now(context.now_local.tzinfo).date()


def validate_patient(arguments: dict[str, Any], today: date) -> Patient:
    first = clean_spelled_name(str(arguments.get("first_name") or "").strip())
    last = clean_spelled_name(str(arguments.get("last_name") or "").strip())
    if not first or not last:
        raise ValueError("MISSING_NAME: confirm the caller's first and last name, then try again.")
    if len(first) > 100 or len(last) > 100:
        raise ValueError("BAD_NAME: the name is too long. Confirm it with the caller.")
    raw_dob = str(arguments.get("date_of_birth") or "").strip()
    try:
        dob = date.fromisoformat(raw_dob)
    except ValueError:
        raise ValueError(
            "BAD_DATE_OF_BIRTH: send date_of_birth as YYYY-MM-DD, for example 1990-04-26."
        ) from None
    if dob > today or dob.year < today.year - 120:
        raise ValueError("BAD_DATE_OF_BIRTH: that date of birth is not possible. Confirm it again.")
    email = str(arguments.get("email") or "").strip().lower() or None
    if email and not EMAIL_PATTERN.fullmatch(email):
        raise ValueError("BAD_EMAIL: that email address is not valid. Confirm it or skip it.")
    return Patient(first, last, dob, email)


EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def save_given_email(trace: WorkflowTrace, lead_id: str, arguments: dict[str, Any]) -> None:
    """Keep the email the patient gave (on the call or by text) on the lead, if it has none.

    Client, 2026-12-14: some Sheet rows have no email, so Elliot asks for it before booking. It is
    saved before the booking runs, in its own transaction, so it stays even when the booking is
    refused or fails (booking off, slot taken). An email already on file (from the Sheet) is never
    replaced. The Sheet's empty Email cell is filled by the next snapshot (sheet_direct).
    """
    email = str(arguments.get("email") or "").strip().lower()
    if not email or not EMAIL_PATTERN.fullmatch(email):
        return
    try:
        with transaction() as conn:
            saved = conn.execute(
                "update leads set email=%s where id=%s and coalesce(trim(email),'')='' returning id",
                (email, lead_id),
            ).fetchone()
            if saved:
                enqueue_sheet_update(conn, lead_id=lead_id, event_type="lead_email_given",
                                     source_key=f"email:{lead_id}")
        if saved:
            trace.log("lead_email_saved", lead_id=lead_id)
    except Exception as exc:  # noqa: BLE001 - never stop the booking over the email
        trace.log("lead_email_save_failed", lead_id=lead_id, error_category=type(exc).__name__)


def parse_clock(value: str) -> clock_time:
    text = re.sub(r"\s+", " ", str(value).strip().upper()).replace(".", "")
    for pattern in ("%I %p", "%I:%M %p", "%I%p", "%I:%M%p", "%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, pattern).replace(tzinfo=UTC).time()
        except ValueError:
            continue
    raise ValueError("BAD_TIME: send the time like 9:00 AM or 14:30.")


def _stride_phone(phone: str | None) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits


class _Deadline:
    def __init__(self, settings: Settings):
        self.started = time.monotonic()
        self.limit = settings.booking_tool_deadline_seconds
        self.step = settings.booking_stride_timeout_seconds

    def allows_another_call(self) -> bool:
        return time.monotonic() - self.started + self.step <= self.limit


def _find_slot_for_booking(
    conn, context: BookingContext, call_key: str, wanted_date: date, wanted_time: clock_time,
    clinician_name: str | None,
    slot_id: int | None = None,
) -> dict[str, Any] | None:
    pool = context.clinicians
    if clinician_name:
        pool = match_clinicians(context.clinicians, clinician_name) or []
        if not pool:
            return None
    rows = conn.execute(
        "select s.id,s.clinician_id,s.local_date,s.local_time,s.start_utc,s.end_utc,s.timezone,"
        "s.status,c.display_name,c.stride_user_id,"
        "exists(select 1 from slot_offers o where o.slot_id=s.id and o.call_id=%s "
        "and o.offered_at>now()-%s) as offered "
        "from availability_slots s join clinicians c on c.id=s.clinician_id "
        "where s.booking_location_id=%s and s.duration_minutes=%s and s.clinician_id = any(%s) "
        "and s.local_date=%s and s.local_time=%s and s.status='open' "
        "and (%s::bigint is null or s.id=%s) and " + NOT_ON_HOLIDAY_SQL + " "
        "order by offered desc,c.display_name",
        (call_key, offer_memory(call_key), context.location["id"],
         context.case_type["duration_minutes"],
         [c["id"] for c in pool], wanted_date, wanted_time, slot_id, slot_id),
    ).fetchall()
    earliest = context.now_local + timedelta(minutes=context.settings.booking_min_notice_minutes)
    for row in rows:
        if row["start_utc"] >= earliest.astimezone(UTC):
            return row
    return None


def open_slot(conn, context: BookingContext, call_key: str, wanted_date: date,
              wanted_time: clock_time, clinician_name: str | None) -> dict[str, Any] | None:
    """The open cached slot at that date and time (with that therapist, if named), or None. Read
    only: the SMS agent's read-back card checks the time is still open before showing it."""
    return _find_slot_for_booking(conn, context, call_key, wanted_date, wanted_time, clinician_name)


def alternatives(trace: WorkflowTrace, context: BookingContext, call_key: str | None,
                 day: date, clinician_name: str | None = None, *, spread: bool = False) -> str:
    """Other openings from that day on; `call_key` None = read-only (nothing remembered)."""
    return _alternatives(trace, context, call_key, day, clinician_name, spread=spread)


def _alternatives(trace: WorkflowTrace, context: BookingContext, call_key: str | None,
                  day: date, clinician_name: str | None = None, *, spread: bool = False) -> str:
    horizon_end = _search_limit(context, day)
    too_far = (_too_far_note(_spoken_date(day), horizon_end) + " "
               if day > _booking_end(context) else "")
    today = context.now_local.date()
    # A gender request keeps its gender for the other times (breaker 2026-11-27: a "female
    # therapist" got male times after TAKEN); a named therapist stays as before (any therapist).
    gender = gender_request(context.clinicians, clinician_name)
    pool = [c for c in context.clinicians if c.get("gender") == gender] if gender else []
    # A therapist they ruled out stays out (reviewer / breaker 2026-11-29: "not Alan" got Alan's
    # times after NOT_AVAILABLE).
    excluded = excluded_therapist(context.clinicians, clinician_name)
    if excluded is not None:
        pool = without(context.clinicians, excluded)
        if not pool:
            return (f"There are no other openings soon with anyone but "
                    f"{excluded['display_name']}. Offer the front desk.")
    ids = [c["id"] for c in (pool or context.clinicians)]
    with transaction() as conn:
        slots = [] if too_far else search_slots(conn, context, start=max(day, today),
                                                end=horizon_end, clinician_ids=ids, spread=spread)
        if not slots and day > today:
            # Nothing on or after that day: the nearest times from today (it said "no other
            # openings soon" while earlier days were open, QA 2026-10-22).
            slots = search_slots(conn, context, start=today, end=horizon_end, clinician_ids=ids,
                                 spread=spread)
        if slots and call_key is not None:
            _remember_offers(conn, call_key, context, slots)
    if not slots:
        return "There are no other openings soon. Offer to text the booking link or transfer."
    trace.log("slots_offered", count=len(slots), alternatives=True)
    return f"{too_far}Other openings: {_offer_text(slots)}. {BOOK_HINT}"


def _returning_patient(conn, lead: dict[str, Any], patient: Any, case_text: str) -> int | None:
    """The Stride patient this booking is a repeat of, when the new case is a different one.

    Stride refuses a second patient with the same name and birthday and has no search, so the
    patient comes from our own data: an earlier lead with a Stride patient, the same birthday and
    the same phone or name (Elliot may have booked under the name spoken on the call), or Stride's
    imported files (same name and birthday). Returns None (front desk) when no single patient is
    found, or when that patient already has this case (by meaning: "Ortho" = "Physical Therapy").
    """
    from .lead_actions import _case_key  # local: lead_actions imports the worker

    first = " ".join(patient.first_name.lower().split())
    last = " ".join(patient.last_name.lower().split())
    found = conn.execute(
        "select l.stride_patient_id as patient_id,l.lead_type as case_text,"
        "(lower(trim(l.first_name))=%(first)s and lower(trim(l.last_name))=%(last)s) as by_name "
        "from leads l "
        "where l.practice_id=%(p)s and l.id<>%(lead)s and l.stride_patient_id is not null "
        "and l.date_of_birth=%(dob)s and (l.phone_e164=%(phone)s or "
        " (lower(trim(l.first_name))=%(first)s and lower(trim(l.last_name))=%(last)s)) "
        "union all "
        "select p.stride_id,c.title,true from stride_patients p "
        "left join stride_cases c on c.patient_stride_id=p.stride_id and c.practice_id=p.practice_id "
        " and c.deleted_at is null "
        "where p.practice_id=%(p)s and p.deleted_at is null and p.date_of_birth=%(dob)s "
        "and lower(trim(p.first_name))=%(first)s and lower(trim(p.last_name))=%(last)s",
        {"p": lead["practice_id"], "lead": lead["id"], "dob": patient.date_of_birth,
         "phone": lead["phone_e164"], "first": first, "last": last},
    ).fetchall()
    # Stride matches on name + birthday, so a name match wins; the phone alone (another family
    # member, or an earlier test under another name) is used only when no name matches.
    found = [row for row in found if row["by_name"]] or found
    patients = {row["patient_id"] for row in found}
    if len(patients) != 1:
        return None
    wanted = _case_key(conn, lead["practice_id"], case_text)
    if any(_case_key(conn, lead["practice_id"], row["case_text"]) == wanted
           for row in found if row["case_text"]):
        return None
    return patients.pop()


def _existing_booking(conn, lead_id: str) -> dict[str, Any] | None:
    return conn.execute(
        "select a.id,a.state,a.start_utc,a.stride_appointment_id,bl.name as location_name,"
        "bl.timezone from appointments a left join booking_locations bl "
        "on bl.id=a.booking_location_id where a.lead_id=%s "
        "and a.state in ('booking','scheduled','unknown') order by a.id desc limit 1",
        (lead_id,),
    ).fetchone()


IN_PROGRESS = "IN_PROGRESS: a booking for this patient is already being made. Wait a moment."
# What the agent says whenever a booking did not go through or is unclear (owner, 2026-10-26: never
# promise a text for a booking that was not made; the lead always goes to Needs Review instead).
FRONT_DESK_LINE = ("Tell the caller our front desk team will take care of their appointment and reach "
                   "out to them shortly.")


# A request that finds this patient's earlier attempt still running waits for it this long (no locks
# held) before answering IN_PROGRESS. An instant IN_PROGRESS made the agent retry at once, so the
# patient heard "One moment, please, while I confirm your appointment" three times in a few seconds,
# then the front desk line, while the first request went on to book (tester, 2026-10-26). Kept well
# under the book_appointment tool's 30 s timeout; the tool deadline (24 s) still bounds the request.
IN_PROGRESS_WAIT_SECONDS = 12.0
IN_PROGRESS_POLL_SECONDS = 1.0
# stride_error of an attempt that failed because the time was taken (the agent offers other times).
SLOT_GONE_ERROR = "slot no longer open in Stride"
SLOT_REFUSED_ERROR = "Stride refused the slot"


def _in_progress(conn, lead_id: str) -> str:
    """Answer IN_PROGRESS and remember it on this patient's attempt still running.

    After IN_PROGRESS the agent books again at most twice and may then tell the patient the front
    desk will take care of it; if that attempt ends failed, also as "taken", the lead must reach
    Needs Review (owner, 2026-10-26). Marked by lead, not by this request's own booking key: two
    requests for different times meet on the one-active-booking-per-lead index, and the key of the
    request that lost matched no row (tester, 2026-10-26).
    """
    conn.execute(
        "update appointments set in_progress_reply_at=now() where lead_id=%s and state='booking'",
        (lead_id,),
    )
    return IN_PROGRESS


def _attempt_after_wait(lead_id: str) -> dict[str, Any] | None:
    """This patient's newest attempt, once it has left 'booking' or the wait is over.

    Polls in short separate transactions, so the running attempt is never blocked by us.
    """
    until = time.monotonic() + IN_PROGRESS_WAIT_SECONDS
    while True:
        with transaction() as conn:
            row = conn.execute(
                "select id,state,stride_error from appointments where lead_id=%s "
                "order by updated_at desc,id desc limit 1",
                (lead_id,),
            ).fetchone()
        if not row or row["state"] != "booking" or time.monotonic() + IN_PROGRESS_POLL_SECONDS > until:
            return row
        time.sleep(IN_PROGRESS_POLL_SECONDS)


def _already_booked(conn, appointment_id: int) -> str:
    """ALREADY_BOOKED with what the agent's closing needs: day, time, therapist, clinic."""
    row = conn.execute(
        "select a.start_utc,bl.name as location_name,bl.timezone,c.display_name "
        "from appointments a left join booking_locations bl on bl.id=a.booking_location_id "
        "left join clinicians c on c.practice_id=a.practice_id and c.stride_user_id=a.clinician_id "
        "where a.id=%s limit 1",
        (appointment_id,),
    ).fetchone()
    text = "an appointment"
    if row and row["start_utc"] is not None and row["timezone"]:
        local = row["start_utc"].astimezone(ZoneInfo(row["timezone"]))
        text = f"{_spoken_date(local.date())} at {_spoken_time(local.time())}"
        if row["display_name"]:
            text += f" with {row['display_name']}"
        if row["location_name"]:
            text += f" at our {row['location_name']} clinic"
    return (f"ALREADY_BOOKED: this patient already has {text}. Do not book again; confirm it to the "
            "caller with the short closing from your instructions.")


def _close_attempt(appointment_id: int, hold_id: int, *, state: str, error: str,
                   slot_id: int | None = None, slot_gone: bool = False) -> bool:
    """End a booking attempt; returns whether the agent was told IN_PROGRESS about it."""
    with transaction() as conn:
        closed = conn.execute(
            "update appointments set state=%s,stride_error=%s,needs_staff_review=%s,"
            "updated_at=now() where id=%s returning in_progress_reply_at is not null as told",
            (state, error[:500], state == "unknown", appointment_id),
        ).fetchone()
        conn.execute(
            "update slot_holds set status='released',released_at=now() "
            "where id=%s and status='active'",
            (hold_id,),
        )
        if slot_gone and slot_id is not None:
            conn.execute(
                "update availability_slots set status='gone',updated_at=now() "
                "where id=%s and status='open'",
                (slot_id,),
            )
    return bool(closed and closed["told"])


# Who booked: the voice agent on a call, or staff from the dashboard calendar. It is stored on the
# appointment and in the lead's history, so reports can tell them apart.
# appointments.booking_source has a check constraint (link, call, sms, manual, voice_agent): a staff
# booking from the dashboard is stored as 'manual'. (A first version stored 'staff' and every
# calendar booking failed on demo, 2026-10-14; migration 038 now puts the constraint in our files.)
# The SMS agent ("Elliot by text", 2026-11-02) books with source 'sms' (allowed by the constraint).
BOOKING_SOURCES = {"voice_agent": ("voice_agent", "voice_booking", "voice booking"),
                   "staff": ("manual", "staff_booking", "staff booking"),
                   "sms": ("sms", "sms_booking", "text booking")}
# Sources whose patient hears or reads "our front desk team will take care of it" when a booking is
# not made, so the lead must reach Needs Review. A staff booking shows its error to the staff member.
PATIENT_TOLD_SOURCES = {"voice_agent", "sms"}


def _booked_elsewhere(conn, lead_id: str) -> str | None:
    """A lead booked from Stride or the Sheet has no row in `appointments`; still never book twice.

    Without this a staff (calendar) or voice booking made a second real Stride appointment for a
    lead the Stride import had already marked booked (found in the PR #14 review, 2026-10-14).
    """
    row = conn.execute(
        "select l.status,(select min(s.start_utc) from stride_patients p join stride_appointments s "
        " on s.practice_id=p.practice_id and s.patient_stride_id=p.stride_id and s.deleted_at is null "
        " and s.start_utc>now() and lower(coalesce(s.status,'')) not in "
        " ('cancel','cancelled','late cancel','no show','a','l','n') where p.lead_id=l.id) as next_visit "
        "from leads l where l.id=%s",
        (lead_id,),
    ).fetchone()
    if not row:
        return None
    if row["next_visit"] is not None:
        return "an upcoming appointment in Stride"
    if row["status"] == "booked":
        return "a booking on record"
    return None


def _flag(lead_id: str, reason: str) -> None:
    # The dashboard's "Booking" group: front desk only, never Continue, because the patient may be
    # booked already; Stride's next file books the lead by itself (stride_leads.mark_leads_booked_from_stride).
    with transaction() as conn:
        flag_lead_for_review(conn, lead_id, reason, code=demo_code_for_reason(reason) or "booking_unclear",
                             source="booking")


def flag_booking_error(lead_id: str) -> None:
    """The book-appointment route failed outright: unclear whether anything reached Stride."""
    _flag(lead_id, "Unexpected error during voice booking; confirm in Stride")


NOT_MADE_REASON = "Booking did not go through on the call; book with the patient"


NOT_MADE_BY_TEXT_REASON = "Booking did not go through by text; book with the patient"


def _flag_not_made(lead_id: str, why: str, *, by_text: bool = False) -> None:
    # The booking surely was not made (Stride refused, or we stopped before the appointment
    # step), but the patient heard "our front desk team will take care of your appointment"
    # (owner, 2026-10-26): Needs Review, "Booking" group (front desk only). A booking later on this
    # call, or in Stride's next file, settles it (mark_booked clears the review).
    with transaction() as conn:
        # by_text: the SMS agent's booking; the card says "by text" instead of "on the call".
        reason = NOT_MADE_BY_TEXT_REASON if by_text else NOT_MADE_REASON
        details = {"on_call": True, "why": why, **({"by_text": True} if by_text else {})}
        flag_lead_for_review(conn, lead_id, f"{reason} ({why})", code="booking_failed",
                             source="booking", details=details)


def _after_running_attempt(lead_id: str, *, voice: bool, again, by_text: bool = False) -> str:
    """Wait for this patient's running attempt, then answer as if it had just finished.

    Booked, unclear or still running: `again()` (this request once more, without waiting) gives
    ALREADY_BOOKED, UNCONFIRMED or IN_PROGRESS through the usual checks. Failed because the time was
    taken: also `again()`, the normal flow (that time is no longer offered, so other openings; or
    this request's own, different time is booked). Failed otherwise (Stride error, out of time):
    that attempt already sent the lead to review; the patient hears the front desk line.
    """
    row = _attempt_after_wait(lead_id)
    error = (row or {}).get("stride_error") or ""
    if not row or row["state"] != "failed" or error.startswith((SLOT_GONE_ERROR, SLOT_REFUSED_ERROR)):
        return again()
    if voice:
        with transaction() as conn:
            lead = conn.execute("select needs_review from leads where id=%s", (lead_id,)).fetchone()
        if not (lead and lead["needs_review"]):
            _flag_not_made(lead_id, "booking did not go through while the caller waited",
                           by_text=by_text)
    return f"FOLLOW_UP: I could not finish the booking just now. {FRONT_DESK_LINE}"


def book_slot(
    trace: WorkflowTrace,
    *,
    lead_id: str,
    call_id: str | None,
    arguments: dict[str, Any],
    settings: Settings | None = None,
    providers: ProviderClients | None = None,
    source: str = "voice_agent",
    _deadline: _Deadline | None = None,
) -> str:
    stored_source, history_source, label = BOOKING_SOURCES[source]
    settings = settings or get_settings()
    providers = providers or _fast_providers(settings)
    # Set only when book_slot runs again after waiting for a running attempt: then it never waits
    # twice, and the tool deadline still counts from the start of the request.
    may_wait = _deadline is None
    deadline = _deadline or _Deadline(settings)
    # "voice" = a patient was told the front desk will take care of it (voice call or text).
    voice = source in PATIENT_TOLD_SOURCES
    # Other times after TAKEN / NOT_AVAILABLE mix therapists on a voice call only (find_slots).
    voice_call = source == "voice_agent"

    def other_times() -> str:
        return _alternatives(trace, context, call_key, wanted_date, clinician_name,
                             spread=voice_call)

    def again() -> str:
        return book_slot(trace, lead_id=lead_id, call_id=call_id, arguments=arguments,
                         settings=settings, providers=providers, source=source, _deadline=deadline)

    call_key = call_id or f"direct:{lead_id}"
    if may_wait:  # first pass only; a retry after waiting has already saved it
        save_given_email(trace, lead_id, arguments)
    raw_date = str(arguments.get("date") or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_date):
        raise ValueError("BAD_DATE: send the appointment date as YYYY-MM-DD.")
    wanted_date = date.fromisoformat(raw_date)
    wanted_time = parse_clock(str(arguments.get("time") or ""))
    clinician_name = str(arguments.get("clinician_name") or "").strip() or None
    raw_slot = arguments.get("slot_id")
    if raw_slot not in (None, "") and not str(raw_slot).isdigit():
        raise ValueError("BAD_SLOT: the slot id must be a number.")
    slot_id = int(raw_slot) if raw_slot not in (None, "") else None

    running = False
    with transaction() as conn:
        context = load_context(conn, lead_id, location_name=arguments.get("location"),
                               case_type_name=arguments.get("case_type"), settings=settings,
                               call_key=call_key)
        patient = validate_patient(arguments, birth_date_today(context))
        if not context.booking_enabled:
            raise BookingToolError("Booking is switched off for this practice.")
        existing = _existing_booking(conn, lead_id)
        if existing and existing["state"] == "booking" and may_wait:
            running = True
        elif existing:
            if existing["state"] == "scheduled":
                return _already_booked(conn, existing["id"])
            if existing["state"] == "booking":
                return _in_progress(conn, lead_id)
            return (
                "UNCONFIRMED: an earlier booking for this patient needs staff to confirm it. "
                f"{FRONT_DESK_LINE}"
            )
        else:
            elsewhere = _booked_elsewhere(conn, lead_id)
            if elsewhere:
                return f"ALREADY_BOOKED: this patient already has {elsewhere}. Do not book again."
            slot = _find_slot_for_booking(conn, context, call_key, wanted_date, wanted_time,
                                          clinician_name, slot_id=slot_id)
    if running:
        return _after_running_attempt(lead_id, voice=voice, again=again,
                                      by_text=source == "sms")
    if slot is None:
        return (
            f"NOT_AVAILABLE: {_spoken_time(wanted_time)} on {_spoken_date(wanted_date)} is not "
            f"an open time. {other_times()}"
        )

    # 1. Hold the slot and open the booking record (one transaction).
    with transaction() as conn:
        conn.execute(
            "update slot_holds set status='expired',released_at=now() "
            "where slot_id=%s and status='active' and expires_at<=now()",
            (slot["id"],),
        )
        # One hold at a time per therapist: two patients holding overlapping times of different
        # lengths (30 and 45 min, 2026-11-27) would both pass Stride's live check.
        conn.execute("select id from clinicians where id=%s for update", (slot["clinician_id"],))
        hold = conn.execute(
            "insert into slot_holds(slot_id,lead_id,call_id,expires_at) "
            "values(%s,%s,%s,now()+%s) on conflict do nothing returning id",
            (slot["id"], lead_id, call_id, timedelta(seconds=settings.booking_hold_seconds)),
        ).fetchone()
        clash = hold and conn.execute(OVERLAP_HOLD_SQL, (slot["id"], hold["id"], lead_id)).fetchone()
        if clash:
            conn.execute("delete from slot_holds where id=%s", (hold["id"],))
        taken = False
        if clash:
            taken = True
        elif not hold:
            # The same patient's second request (the agent retried while the first was still
            # booking) must not hear "someone is booking that time": only another patient's
            # hold is TAKEN. Nothing is booked here either way.
            mine = conn.execute(
                "select (select id from appointments where lead_id=%s and state='booking' "
                "order by id desc limit 1) as appointment_id,"
                "exists(select 1 from slot_holds where slot_id=%s and lead_id=%s "
                "and status='active') as holds",
                (lead_id, slot["id"], lead_id),
            ).fetchone()
            if mine["appointment_id"] and may_wait:
                running = True
            elif mine["appointment_id"] or mine["holds"]:
                return _in_progress(conn, lead_id)
            else:
                taken = True
        else:
            start_utc = slot["start_utc"]
            booking_key = f"{lead_id}:{start_utc.isoformat()}"
            reuse = conn.execute(
                "select id from appointments where booking_key=%s and state='failed' for update",
                (booking_key,),
            ).fetchone()
            values = (
                slot["id"], hold["id"], context.case_type["id"], context.location["id"], call_id,
                slot["stride_user_id"], context.location["stride_location_id"],
                context.case_type["stride_appointment_type_id"],
            )
            if reuse:
                conn.execute(
                    "update appointments set state='booking',stride_error=null,"
                    "needs_staff_review=false,in_progress_reply_at=null,slot_id=%s,slot_hold_id=%s,"
                    "case_type_id=%s,booking_location_id=%s,call_id=%s,clinician_id=%s,location_id=%s,"
                    "appointment_type_id=%s,updated_at=now() where id=%s",
                    (*values, reuse["id"]),
                )
                appointment_id = reuse["id"]
            else:
                created = conn.execute(
                    "insert into appointments(lead_id,practice_id,booking_source,state,booking_key,"
                    "slot_id,slot_hold_id,case_type_id,booking_location_id,call_id,clinician_id,"
                    "location_id,appointment_type_id,start_utc,end_utc) "
                    "values(%s,%s,%s,'booking',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                    "on conflict do nothing returning id",
                    (lead_id, context.lead["practice_id"], stored_source, booking_key, *values,
                     slot["start_utc"], slot["end_utc"]),
                ).fetchone()
                if not created:
                    # This patient already has an attempt running (one active booking per lead).
                    conn.execute(
                        "update slot_holds set status='released',released_at=now() where id=%s",
                        (hold["id"],),
                    )
                    if not may_wait:
                        return _in_progress(conn, lead_id)
                    running = True
                else:
                    appointment_id = created["id"]
            if not running:
                # The date the patient confirmed on the call; compared with the Sheet's for staff.
                conn.execute("update appointments set patient_dob=%s where id=%s",
                             (patient.date_of_birth, appointment_id))
    if running:
        return _after_running_attempt(lead_id, voice=voice, again=again,
                                      by_text=source == "sms")
    if taken:
        return (
            f"TAKEN: someone is booking {_spoken_time(wanted_time)} on {_spoken_date(wanted_date)} "
            f"right now. {other_times()}"
        )
    hold_id = hold["id"]
    trace.log("slot_held", appointment_id=appointment_id, slot_id=slot["id"])

    def give_up(state: str, error: str, *, gone: bool = False) -> bool:
        return _close_attempt(appointment_id, hold_id, state=state, error=error,
                              slot_id=slot["id"], slot_gone=gone)

    # Only the voice agent promises the front desk (`voice`); a staff booking from the calendar
    # shows its error to the staff member who is booking.
    def time_taken(error: str) -> str:
        # Elliot offers other times, so no review: unless this attempt already answered
        # IN_PROGRESS, after which the patient may have heard "the front desk will take care".
        if give_up("failed", error, gone=True) and voice:
            _flag_not_made(lead_id, "time taken while the caller waited", by_text=source == "sms")
        return ("TAKEN: that time was just taken. "
                f"{other_times()}")

    def follow_up(error: str, why: str) -> str:
        give_up("failed", error)
        if voice:
            _flag_not_made(lead_id, why, by_text=source == "sms")
        return f"FOLLOW_UP: I could not finish the booking just now. {FRONT_DESK_LINE}"

    stage = "availability"
    try:
        # 2. Live re-check of this one slot.
        live = providers.stride_availability(
            trace,
            location=context.location["stride_location_id"],
            duration=context.case_type["duration_minutes"],
            clinician_ids=str(slot["stride_user_id"]),
            start_date=slot["local_date"],
            end_date=slot["local_date"],
        )
        wanted_clock = slot["local_time"].strftime("%H:%M:%S")
        if not any(item.local_date == slot["local_date"].isoformat()
                   and item.local_time == wanted_clock for item in live):
            return time_taken(SLOT_GONE_ERROR)

        # 3a. Patient (reused when an earlier attempt already created it).
        lead = context.lead
        patient_id = lead["stride_patient_id"]
        if not patient_id:
            if not deadline.allows_another_call():
                return follow_up("tool deadline reached before patient creation",
                                 "ran out of time before the patient step")
            stage = "patient"
            try:
                patient_id = providers.stride_create(trace, "patients", {
                    "first_name": patient.first_name,
                    "last_name": patient.last_name,
                    "date_of_birth": patient.date_of_birth.isoformat(),
                    "contact_info": {
                        "mobile_phone_number": _stride_phone(lead["phone_e164"]),
                        "personal_email": patient.email or lead["email"] or "",
                        "preferred_contact_method": "P",
                        "appointment_reminder_text": True,
                    },
                    # Stride needs an address and we have none for the patient: the visit's
                    # clinic town (booking_locations, migration 059), else the .env defaults.
                    "primary_address": {
                        "address_1": settings.booking_default_address_1,
                        "city": context.location.get("city") or settings.booking_default_city,
                        "state": context.location.get("state") or settings.booking_default_state,
                        "zip_code": context.location.get("zip") or settings.booking_default_zip,
                        "address_type": "H",
                    },
                })
            except ProviderError as exc:
                # A returning patient with a new problem is booked on a new case (owner, 2026-11-09:
                # a patient treated for pelvic who comes back with a knee must not wait for the front
                # desk). The same case again stays with the front desk (PATIENT_EXISTS below).
                if exc.ambiguous or "already exists" not in str(exc).lower():
                    raise
                with transaction() as conn:
                    returning = _returning_patient(conn, lead, patient,
                                                   lead["lead_type"] or context.case_type["name"])
                if not returning:
                    raise
                patient_id = returning
                trace.log("booking_returning_patient", stride_patient_id=patient_id)
            with transaction() as conn:
                conn.execute("update leads set stride_patient_id=%s where id=%s",
                             (patient_id, lead_id))
        # The appointment row names its patient too (it stayed empty: row 258, 2026-10-22), also
        # when the visit itself ends unclear, so the later Stride check knows whom to look for.
        with transaction() as conn:
            conn.execute("update appointments set stride_patient_id=%s where id=%s",
                         (patient_id, appointment_id))

        # 3b. Case. Stride allows one Initial Evaluation per case, so a case is
        # reused only while no appointment has been made on it.
        case_id = lead["stride_case_id"]
        if case_id:
            with transaction() as conn:
                used = conn.execute(
                    "select 1 from appointments where stride_case_id=%s "
                    "and stride_appointment_id is not null limit 1",
                    (case_id,),
                ).fetchone()
            if used:
                case_id = None

        def create_case() -> int:
            title = (lead["lead_type"] or context.case_type["name"]).strip().title()
            new_id = providers.stride_create(trace, "cases",
                                             {"patient_id": patient_id, "title": title})
            with transaction() as conn:
                conn.execute("update leads set stride_case_id=%s where id=%s", (new_id, lead_id))
                conn.execute("update appointments set stride_case_id=%s where id=%s",
                             (new_id, appointment_id))
            return new_id

        if not case_id:
            if not deadline.allows_another_call():
                return follow_up("tool deadline reached before case creation",
                                 "ran out of time before the case step")
            stage = "case"
            case_id = create_case()
        else:
            with transaction() as conn:
                conn.execute("update appointments set stride_case_id=%s where id=%s",
                             (case_id, appointment_id))

        # 3c. Appointment. is_pending makes Stride itself refuse an overlap.
        appointment_payload = {
            "case_id": case_id,
            "primary_attendee": slot["stride_user_id"],
            "location": context.location["stride_location_id"],
            "appointment_type": context.case_type["stride_appointment_type_id"],
            "start_date_utc": slot["start_utc"].astimezone(UTC).isoformat(),
            "end_date_utc": slot["end_utc"].astimezone(UTC).isoformat(),
            "is_pending": True,
            "appointment_status": "O",
            "place_of_service": "O",
        }
        if not deadline.allows_another_call():
            return follow_up("tool deadline reached before appointment creation",
                             "ran out of time before the appointment step")
        stage = "appointment"
        try:
            stride_appointment_id = providers.stride_create(trace, "appointments",
                                                            appointment_payload)
        except ProviderError as exc:
            # The case already has an evaluation: make a fresh case and try once more.
            if "initial evaluation" in str(exc) and deadline.allows_another_call():
                stage = "case"
                case_id = create_case()
                if not deadline.allows_another_call():
                    return follow_up("tool deadline reached after replacing the case",
                                     "ran out of time before the appointment step")
                stage = "appointment"
                stride_appointment_id = providers.stride_create(
                    trace, "appointments", {**appointment_payload, "case_id": case_id}
                )
            else:
                raise
    except ProviderError as exc:
        detail = str(exc).lower()
        if exc.ambiguous:
            give_up("unknown", f"{stage}: {exc}")
            _flag(lead_id, f"Stride {stage} result unclear during {label}; confirm in Stride")
            trace.log("booking_unknown", stage=stage)
            return (
                "UNCONFIRMED: the booking system did not answer clearly. Do not try again. "
                f"{FRONT_DESK_LINE}"
            )
        if stage == "patient" and "already exists" in detail:
            give_up("failed", "Stride: patient already exists")
            _flag(lead_id, "Stride says this patient already exists; staff must book manually")
            return f"PATIENT_EXISTS: this patient is already in our system. {FRONT_DESK_LINE}"
        if stage == "appointment" and ("overlap" in detail or "already exists" in detail):
            return time_taken(f"{SLOT_REFUSED_ERROR}: {exc}")
        trace.log("booking_failed", stage=stage, error_code=exc.code)
        return follow_up(f"{stage}: {exc}", f"Stride error at the {stage} step")
    except Exception as exc:  # noqa: BLE001 - Stride may have saved something
        give_up("unknown", f"{stage}: unexpected {type(exc).__name__}")
        _flag(lead_id, f"Unexpected error during {label}; confirm in Stride")
        return (
            "UNCONFIRMED: something went wrong while booking. Do not try again. "
            f"{FRONT_DESK_LINE}"
        )

    # 4. Record the booking. Stride is the source of truth from here on.
    raw_event = str(arguments.get("outreach_event_id") or "").strip()
    _finish_booking(trace, context, slot, appointment_id, hold_id, stride_appointment_id,
                    patient_id, case_id, patient,
                    event_id=int(raw_event) if raw_event.isdigit() else None,
                    history_source=history_source,
                    # Booked by text: the agent's "booked" text is the confirmation (plan section 5),
                    # so the separate confirmation SMS sent after a voice booking is not queued.
                    confirmation_text=source != "sms")
    duration = context.case_type["duration_minutes"]
    return (
        f"BOOKED: {_spoken_date(slot['local_date'])} at {_spoken_time(slot['local_time'])} with "
        f"{slot['display_name']} at our {context.location['name']} clinic, {duration} minutes. "
        "Confirm it to the caller with the short closing from your instructions; a text with "
        "the details is on its way."
    )


def _finish_booking(
    trace: WorkflowTrace, context: BookingContext, slot: dict[str, Any], appointment_id: int,
    hold_id: int, stride_appointment_id: int, patient_id: int, case_id: int, patient: Patient,
    *, event_id: int | None = None, history_source: str = "voice_booking",
    confirmation_text: bool = True,
) -> None:
    lead = context.lead
    lead_id = str(lead["id"])
    try:
        with transaction() as conn:
            conn.execute(
                "update appointments set state='scheduled',stride_appointment_id=%s,"
                "stride_case_id=%s,stride_patient_id=%s,confirmed_at=now(),updated_at=now() where id=%s",
                (stride_appointment_id, case_id, patient_id, appointment_id),
            )
            conn.execute("update slot_holds set status='booked' where id=%s", (hold_id,))
            conn.execute("update availability_slots set status='booked',updated_at=now() "
                         "where id=%s", (slot["id"],))
            # The same therapist's overlapping open times of other lengths are gone too.
            conn.execute(
                "update availability_slots o set status='gone',updated_at=now() "
                "from availability_slots me where me.id=%s and o.id<>me.id "
                "and o.clinician_id=me.clinician_id and o.status='open' "
                "and o.start_utc<me.end_utc and o.end_utc>me.start_utc", (slot["id"],))
            conn.execute("update leads set stride_patient_id=%s,stride_case_id=%s where id=%s",
                         (patient_id, case_id, lead_id))
            mark_booked(conn, lead_id, history_source)
            if event_id is not None:
                # Settle this call as booked now, so a later end-of-call summary
                # that reads it differently cannot undo the booking.
                conn.execute(
                    "update outreach_events set status='delivered',settled_at=now(),"
                    "settled_by='tool',outcome='booked' where id=%s and lead_id=%s "
                    "and channel='call' and status not in ('delivered','failed','skipped')",
                    (event_id, lead_id),
                )
            if confirmation_text:
                conn.execute(
                    "insert into notification_log(lead_id,appointment_id,notification_type,channel,"
                    "status,payload) values(%s,%s,'sms_appointment_booked','sms','queued',%s) "
                    "on conflict do nothing",
                    (lead_id, appointment_id,
                     Jsonb({"start_utc": slot["start_utc"].astimezone(UTC).isoformat()})),
                )
            enqueue_sheet_update(conn, lead_id=lead_id, event_type="lead_booked",
                                 source_key=f"appointment:{appointment_id}")
            # Test leads are synthetic; they must never reach the client's CRM.
            if not lead["is_test"]:
                handoff_id = str(uuid4())
                conn.execute(
                    "insert into integration_outbox(event_id,event_type,aggregate_id,payload,"
                    "status,destination) values(%s,'appointment.booked.v1',%s,%s,'pending','keap') "
                    "on conflict(event_id) do nothing",
                    (handoff_id, str(appointment_id), Jsonb({
                        "event_type": "appointment.booked.v1",
                        "event_id": handoff_id,
                        "lead_id": lead_id,
                        "first_name": patient.first_name,
                        "last_name": patient.last_name,
                        "email": patient.email or lead["email"],
                        "phone": lead["phone_e164"],
                        "birthday": patient.date_of_birth.isoformat(),
                        "appointment_type_id": context.case_type["stride_appointment_type_id"],
                        "appointment_start_utc": slot["start_utc"].astimezone(UTC).isoformat(),
                        "provider_id": slot["stride_user_id"],
                        "stride_appointment_id": stride_appointment_id,
                    })),
                )
    except Exception as exc:  # noqa: BLE001 - the appointment exists in Stride
        trace.log("booking_local_sync_failed", appointment_id=appointment_id,
                  error_category=type(exc).__name__)
        _flag(lead_id, f"Booked in Stride (appointment {stride_appointment_id}) but our records "
                       "did not update; reconcile")
        return
    trace.log("booking_confirmed", appointment_id=appointment_id,
              stride_appointment_id=stride_appointment_id)
