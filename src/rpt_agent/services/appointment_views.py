"""Read-only views of every booking, ours and Stride's, for the staff dashboard.

One record shape feeds the calendar, the lead page booking card, the home page and
the board, so each place tags and words a booking the same way:

- ``elliot``: our voice agent booked it on a call (``appointments.booking_source='voice_agent'``).
- ``sheet_lead``: one of our leads, booked another way (front desk in Stride, the
  text link, or staff from the calendar).
- ``stride_only``: a Stride patient who never was one of our leads.
"""

import re
from datetime import datetime

from .staff_access import FULL_ACCESS, AccessScope, booking_office_sql, stride_visit_office_sql
from .stride_import import CANCELLED_STATUSES, LATE_CANCEL_STATUSES, NO_SHOW_STATUSES

TAG_ELLIOT, TAG_SHEET_LEAD, TAG_STRIDE_ONLY = "elliot", "sheet_lead", "stride_only"
# Stride words (and API letters) for a visit that is still on the books, and for one
# the patient attended. Unmarked is Stride's default before check-in.
BOOKED_STATUSES = {"o", "open", "u", "unmarked", "confirmed"}
COMPLETED_STATUSES = {"checked in", "c"}
ACTIVE_STATES = {"booking", "scheduled", "unknown"}
# The dashboard's zone when nothing better is known (frontend display.ts CLINIC_TZ).
DEFAULT_TIMEZONE = "America/Los_Angeles"
# Every booking our engine makes is a new patient's first visit.
NATIVE_VISIT_TYPE = "Initial Evaluation"
# The calendar's source: who the visit belongs to (same split as the tag, shorter words).
SOURCE_OF_TAG = {TAG_ELLIOT: "elliot", TAG_SHEET_LEAD: "sheet", TAG_STRIDE_ONLY: "stride"}
# Stride's export Status column, letter or word -> one stable value. The export has no
# "pending": an appointment Stride has not approved yet is simply not in the file, so it
# is ours alone (approval "waiting"). "open" was our early guess at the letter O (owner,
# 2026-10-26: O is Confirmed); a visit "open" is still unconfirmed, so it reads unmarked.
STRIDE_STATUS = {
    "": "unmarked", "u": "unmarked", "unmarked": "unmarked", "open": "unmarked",
    "o": "confirmed", "confirmed": "confirmed",
    "c": "checked_in", "checked in": "checked_in", "checked-in": "checked_in",
    "a": "cancelled", "cancel": "cancelled", "cancelled": "cancelled", "canceled": "cancelled",
    "l": "late_cancel", "late cancel": "late_cancel",
    "n": "no_show", "no show": "no_show",
}
# Visit kinds the calendar colours by. First-visit words win ("Evaluation & Treatment" is a
# first visit); a re-evaluation is not one ("eval" right after "re", "re-" or "re " is not counted).
_FIRST_VISIT = re.compile(r"\b(initial|new patient|first visit|ie)\b|(?<![a-z-])(?<!re )eval", re.IGNORECASE)
_FOLLOW_UP = re.compile(r"follow|\bf/u\b|re[\s-]?eval|treatment|daily|progress", re.IGNORECASE)
_CONFIRMATION = re.compile(r"\b(booked|all set|you're set|you are set|confirmed|scheduled you)\b", re.IGNORECASE)
_SPEAKER = re.compile(r"^\s*(ai|assistant|bot|agent|user|customer|patient)\s*:\s*(.+)$", re.IGNORECASE)


def normalise_state(raw, *, imported: bool) -> str:
    state = str(raw or "scheduled").strip().lower()
    if not imported:
        return state
    if state in LATE_CANCEL_STATUSES:
        return "late_cancel"
    if state in CANCELLED_STATUSES:
        return "cancelled"
    if state in NO_SHOW_STATUSES:
        return "no_show"
    if state in COMPLETED_STATUSES:
        return "completed"
    if state in BOOKED_STATUSES:
        return "scheduled"
    return state


def booking_tag(row) -> str:
    if row.get("booking_source") == "voice_agent":
        return TAG_ELLIOT
    return TAG_SHEET_LEAD if row.get("lead_id") else TAG_STRIDE_ONLY


def stride_status(raw) -> str:
    """Stride's export status as unmarked / confirmed / checked_in / cancelled / late_cancel /
    no_show. A word Stride adds later passes through (lowercase, underscores), never hidden."""
    key = str(raw or "").strip().lower()
    return STRIDE_STATUS.get(key) or re.sub(r"[^a-z0-9]+", "_", key).strip("_")


def visit_kind(type_name: str | None, type_id=None, first_visit_types=frozenset()) -> str:
    """first_visit / follow_up / other, by the appointment type's name; a Stride type id we
    book first visits with (case_types.stride_appointment_type_id) is a first visit too."""
    name = type_name or ""
    if (type_id is not None and type_id in first_visit_types) or _FIRST_VISIT.search(name):
        return "first_visit"
    if _FOLLOW_UP.search(name):
        return "follow_up"
    return "other"


def patient_name(first, last, full) -> str:
    """"Last, First" as Stride shows it; a lone full name is split on its last word."""
    first, last = (str(first or "").strip(), str(last or "").strip())
    if first and last:
        return f"{last}, {first}"
    words = str(full or "").split()
    if len(words) > 1:
        return f"{words[-1]}, {' '.join(words[:-1])}"
    return words[0] if words else (last or first or "Patient name unavailable")


def approval(state: str, *, imported: bool) -> str:
    """in_stride once Stride's export has the visit. Ours alone and still on the books =
    waiting for the front desk to approve it in Stride (Elliot books it as pending). Ours
    alone and no longer on the books (cancelled before Stride ever showed it) = not_in_stride."""
    if imported:
        return "in_stride"
    return "waiting" if state in ACTIVE_STATES else "not_in_stride"


def booked_by(row, *, imported: bool) -> str:
    """Who put the visit on the books: voice_agent, staff, or stride (front desk / link)."""
    source = row.get("booking_source")
    if source == "voice_agent":
        return "voice_agent"
    if source == "manual":
        return "staff"
    return "stride" if imported else "booking_service"


def booking_quote(transcript: str | None) -> str | None:
    """What the patient said just before Elliot confirmed the visit.

    Vapi's stored report has no per-message timings, so the confirmation is found by
    wording: the first assistant line that says the visit is booked, and the last
    patient line before it that says something (not just "yes").
    """
    turns = []
    for line in (transcript or "").splitlines():
        match = _SPEAKER.match(line)
        if match:
            role = "patient" if match[1].lower() in {"user", "customer", "patient"} else "agent"
            turns.append((role, match[2].strip()))
    for index, (role, text) in enumerate(turns):
        if role == "agent" and _CONFIRMATION.search(text):
            for earlier_role, earlier in reversed(turns[:index]):
                if earlier_role == "patient" and len(earlier.split()) >= 4:
                    return earlier if len(earlier) <= 240 else earlier[:237].rstrip() + "…"
            return None
    return None


def record(row, *, imported: bool, first_visit_types=frozenset()) -> dict:
    start, end = row["start_utc"], row.get("end_utc")
    duration = (end - start).total_seconds() / 60 if start and end else None
    provider_key = row["id"] if imported else row.get("stride_appointment_id")
    offset = row.get("call_offset_seconds")
    state = normalise_state(row.get("state"), imported=imported)
    tag = booking_tag(row)
    visit_type = row.get("type") or ("Appointment" if imported else NATIVE_VISIT_TYPE)
    practitioner_id = str(row.get("clinician_id") or "unassigned")
    practitioner_name = row.get("clinician_name") or "Unassigned practitioner"
    # Another office's lead with a visit here: the visit shows, the way into the lead does not.
    linked = row if row.get("lead_visible", True) else {}
    return {
        "id": f"stride:{provider_key}" if provider_key is not None else f"booking:{row['id']}",
        "lead_id": linked.get("lead_id"),
        "full_name": row.get("full_name") or "Patient name unavailable",
        "start_utc": start,
        "end_utc": end,
        # The clinic's own zone (its booking location's), so the dashboard shows the time the
        # patient was told (Elliot texts and says clinic time); the practice zone when unknown.
        "timezone": row.get("timezone") or DEFAULT_TIMEZONE,
        "duration_minutes": duration if duration and duration > 0 else None,
        "practitioner_id": practitioner_id,
        "practitioner_name": practitioner_name,
        "location": row.get("location") or "Location unavailable",
        "case_title": row.get("case_title") or "Case unavailable",
        "type": visit_type,
        "state": state,
        "needs_staff_review": bool(row.get("needs_staff_review")),
        # Was "Stride" / "Booking service" until 2026-10-26 (no reader); that is record_from now.
        "source": SOURCE_OF_TAG[tag],
        "record_from": "Stride" if imported else "Booking service",
        "lead_source": linked.get("lead_source"),
        "stride_appointment_id": row.get("stride_appointment_id"),
        "tag": tag,
        "approval": approval(state, imported=imported),
        "stride_status": stride_status(row.get("state")) if imported else None,
        "visit_type": visit_type,
        "visit_kind": visit_kind(visit_type, row.get("appointment_type_id"), first_visit_types),
        "patient_name": patient_name(row.get("first_name"), row.get("last_name"), row.get("full_name")),
        "clinician": {"id": practitioner_id, "name": practitioner_name,
                      "role": row.get("clinician_role") or None},
        "location_id": row.get("location_id"),
        "booked_by": booked_by(row, imported=imported),
        "booked_at": row.get("booked_at"),
        "call_log_id": linked.get("call_log_id"),
        "call_offset_seconds": int(offset) if offset is not None and offset >= 0 else None,
    }


# A visit's zone (2026-11-13): its clinic's own (booking_locations.timezone), else the practice's.
# The demo's clinics are on a New York Stride location, so Elliot texts "10:00 AM" Eastern; the
# dashboard showed that visit at 7:00 AM Pacific. Ours: our booking's location. Stride's: the
# clinic on its Stride location id (the import reads Stride's clock in the Stride zone, so the
# visit then shows the clock Stride shows), else our booking's location when it is one of ours.
_STRIDE_CLINIC_ZONE = (
    "(select bls.timezone from booking_locations bls where bls.practice_id=sa.practice_id "
    "and bls.stride_location_id=sa.location_id order by bls.is_active desc,bls.id limit 1)"
)


# Our booking row, when we made the visit, and the call it was made on.
_OURS = (
    "a.booking_source,a.created_at as hold_at,cl.id as call_log_id,"
    "extract(epoch from a.created_at-cl.dialed_at) as call_offset_seconds"
)


def _office_columns(scope: AccessScope, office_sql: str) -> str:
    """The visit's clinic name, and whether the viewer may open its lead (a patient of another
    office can still have a visit here)."""
    return (f"(select named.name from booking_locations named where named.id={office_sql}) as office,"
            + (scope.leads("l") if scope.limited else "true") + " as lead_visible,")


def _lead_case(scope: AccessScope) -> str:
    """The lead's case as a visit's label, only for whoever may open that lead."""
    return f"case when {scope.leads('l')} then l.lead_type end" if scope.limited else "l.lead_type"


def load_records(conn, practice_id: int, *, scope: AccessScope, lower: datetime | None = None,
                 upper: datetime | None = None, lead_ids: list | None = None,
                 limit: int = 2000, waiting_only: bool = False,
                 newest_first: bool = False) -> tuple[list[dict], bool]:
    """Every booking in [lower, upper) (open ends allowed), optionally for some leads.

    scope: whose offices and services; other visits are left out in SQL, before the limit.
    Returns (records sorted by start, truncated). Stride's copy of a visit wins over
    ours once imported, because Stride is the record (cancellations included).
    waiting_only: only our visits Stride has not shown yet and still on the books.
    newest_first: sort (and keep, when over the limit) the latest visits first.
    """
    lead_filter = [str(i) for i in lead_ids] if lead_ids is not None else None
    if lead_filter == []:
        return [], False
    tables = optional_tables(conn)
    booking = tables["booking"]
    window = (lower, lower, upper, upper)
    # Once Stride has the visit, its copy (even a removed one) is the truth, not ours.
    mirror_filter = (
        "and not exists(select 1 from stride_appointments sa where sa.practice_id=a.practice_id "
        "and sa.stride_id=a.stride_appointment_id) "
        if tables["imports"] else ""
    )
    native = conn.execute(
        "select a.id,a.lead_id,l.full_name,l.first_name,l.last_name,a.appointment_type_id,a.start_utc,a.end_utc,a.clinician_id,"
        "a.location_id,l.location,coalesce(ct.name," + _lead_case(scope) + ") as case_title,"
        "l.source_system as lead_source,a.state,a.needs_staff_review,a.stride_appointment_id,"
        "coalesce(a.confirmed_at,a.booked_at,a.created_at) as booked_at," + _OURS + ","
        + (_office_columns(scope, booking_office_sql("a", "l")) if booking else "")
        + ("coalesce(bl.timezone,p.timezone)" if booking else "p.timezone") + " as timezone "
        "from appointments a join leads l on l.id=a.lead_id "
        "join practices p on p.id=a.practice_id "
        + ("left join booking_locations bl on bl.id=a.booking_location_id " if booking else "")
        + "left join case_types ct on ct.id=a.case_type_id "
        "left join call_logs cl on a.call_id is not null and cl.vapi_call_id=a.call_id "
        "where a.practice_id=%s and (%s::timestamptz is null or a.start_utc>=%s) "
        "and (%s::timestamptz is null or a.start_utc<%s) "
        "and (%s::uuid[] is null or a.lead_id=any(%s::uuid[])) and a.state<>'failed' "
        + (f"and {scope.bookings('a', 'l')} " if scope.limited else "")
        + ("and a.state in ('booking','scheduled','unknown') and a.start_utc is not null "
           if waiting_only else "")
        + mirror_filter + ("order by a.start_utc desc,a.id desc limit %s" if newest_first
                           else "order by a.start_utc,a.id limit %s"),
        (practice_id, *window, lead_filter, lead_filter, limit + 1),
    ).fetchall()
    imported = []
    if tables["imports"] and not waiting_only:
        imported = conn.execute(
            "select sa.stride_id as id,sp.lead_id,"
            "coalesce(nullif(sp.first_name,''),l.first_name) as first_name,"
            "coalesce(nullif(sp.last_name,''),l.last_name) as last_name,"
            "sa.appointment_type_id,su.credentials as clinician_role,"
            "coalesce(l.full_name,nullif(trim(concat_ws(' ',sp.first_name,sp.last_name)),'')) "
            "as full_name,sa.start_utc,sa.end_utc,sa.clinician_id,sa.clinician_name,"
            "sa.location_id,sa.location_name as location,coalesce(sc.title," + _lead_case(scope) + ") as case_title,"
            "sa.appointment_type as type,sa.status as state,l.source_system as lead_source,"
            "sa.stride_id as stride_appointment_id,"
            "coalesce(a.confirmed_at,a.booked_at,sa.stride_created_at,sa.created_at) as booked_at,"
            + _OURS + ","
            + (_office_columns(scope, stride_visit_office_sql("sa")) if booking else "")
            + (f"coalesce({_STRIDE_CLINIC_ZONE},abl.timezone,p.timezone)" if booking else "p.timezone")
            + " as timezone "
            "from stride_appointments sa join practices p on p.id=sa.practice_id "
            "left join stride_patients sp on sp.practice_id=sa.practice_id "
            "and sp.stride_id=sa.patient_stride_id and sp.deleted_at is null "
            "left join stride_cases sc on sc.practice_id=sa.practice_id "
            "and sc.stride_id=sa.case_stride_id and sc.deleted_at is null "
            "left join leads l on l.id=sp.lead_id and l.practice_id=sa.practice_id "
            "left join stride_users su on su.practice_id=sa.practice_id "
            "and su.stride_id=sa.clinician_id and su.deleted_at is null "
            "left join appointments a on a.practice_id=sa.practice_id "
            "and a.stride_appointment_id=sa.stride_id "
            + ("left join booking_locations abl on abl.id=a.booking_location_id " if booking else "")
            + "left join call_logs cl on a.call_id is not null and cl.vapi_call_id=a.call_id "
            "where sa.practice_id=%s and sa.deleted_at is null "
            "and (%s::timestamptz is null or sa.start_utc>=%s) "
            "and (%s::timestamptz is null or sa.start_utc<%s) "
            "and (%s::uuid[] is null or l.id=any(%s::uuid[])) "
            + (f"and {scope.stride_visits('sa')} " if scope.limited else "")
            + ("order by sa.start_utc desc,sa.stride_id desc limit %s" if newest_first
               else "order by sa.start_utc,sa.stride_id limit %s"),
            (practice_id, *window, lead_filter, lead_filter, limit + 1),
        ).fetchall()
    names, location_names, clinics, roles = practitioner_names(conn, practice_id, tables["booking"])
    first_visits = first_visit_types(conn, practice_id, tables["booking"])
    for row in native + imported:
        # The clinic the visit is at (staff_access), so the label and who may see it agree. When that
        # rule finds none, the Stride location id may not guess one either.
        row["location"] = row.get("office") or clinic_name(
            None if "office" in row else row.get("location_id"), row.get("location"), location_names, clinics)
        # Our own clinician list (credentials typed by the clinic) wins over Stride's users export.
        row["clinician_role"] = roles.get(str(row.get("clinician_id"))) or row.get("clinician_role")
    for row in native + imported:
        # Our display name for a clinician we know ("Bob Brown"), on every source alike; the
        # export's own wording ("Brown, Bob") only for a clinician not in our list.
        row["clinician_name"] = names.get(str(row.get("clinician_id"))) or row.get("clinician_name")
    imported_ids = {r["stride_appointment_id"] for r in imported}
    records = [record(r, imported=True, first_visit_types=first_visits) for r in imported]
    records += [record(r, imported=False, first_visit_types=first_visits) for r in native
                if r["stride_appointment_id"] not in imported_ids]
    records.sort(key=lambda r: (r["start_utc"], r["id"]), reverse=newest_first)
    return records[:limit], len(records) > limit


_TABLES: dict = {}


def optional_tables(conn) -> dict:
    """Which optional tables exist. Once both do they always will, so ask the database once."""
    if _TABLES.get("imports") and _TABLES.get("booking"):
        return _TABLES
    found = conn.execute(
        "select to_regclass('public.stride_appointments') is not null as imports,"
        "to_regclass('public.clinician_assignments') is not null as booking"
    ).fetchone()
    _TABLES.update(found)
    return dict(found)


def clinic_name(location_id, raw: str | None, by_id: dict, clinics=()) -> str | None:
    """Our clinic name for a visit, so the dashboard's location filter matches every source.

    A Stride location id that belongs to exactly one clinic maps first. Otherwise the row's
    own name is used (our bookings: the lead's clinic), shortened to our clinic name when it
    contains one ("Rausch PT – Laguna Niguel" -> "Laguna Niguel").
    """
    if location_id in by_id:
        return by_id[location_id]
    if raw:
        for name in sorted(set(clinics) | set(by_id.values()), key=len, reverse=True):
            if name and name.lower() in raw.lower():
                return name
    return raw


def first_visit_types(conn, practice_id: int, booking_tables: bool = True) -> frozenset:
    """Stride appointment type ids our booking engine books (all first visits)."""
    if not booking_tables:
        return frozenset()
    rows = conn.execute(
        "select distinct stride_appointment_type_id as id from case_types where practice_id=%s",
        (practice_id,),
    ).fetchall()
    return frozenset(r["id"] for r in rows if r.get("id") is not None)


def practitioner_names(conn, practice_id: int, booking_tables: bool = True):
    """Clinician names by Stride user id, clinic names by (unshared) Stride location id, all
    clinics, and clinician credentials (role) by Stride user id."""
    if not booking_tables:
        return {}, {}, [], {}
    rows = conn.execute(
        "select c.stride_user_id as id,c.display_name as name,c.credentials,bl.name as location,"
        "bl.stride_location_id from clinicians c "
        "left join clinician_assignments ca on ca.clinician_id=c.id and ca.is_active "
        "left join booking_locations bl on bl.id=ca.booking_location_id and bl.is_active "
        "where c.practice_id=%s",
        (practice_id,),
    ).fetchall()
    clinics = {r["location"] for r in rows if r["location"]}
    # The Stride demo has one location for all three clinics; an id shared by several
    # clinics says nothing about which one, so only one-to-one ids map.
    by_id: dict = {}
    for r in rows:
        if r["stride_location_id"] is not None and r["location"]:
            by_id.setdefault(r["stride_location_id"], set()).add(r["location"])
    return (
        {str(r["id"]): r["name"] for r in rows},
        {key: names.pop() for key, names in by_id.items() if len(names) == 1},
        sorted(clinics),
        {str(r["id"]): r["credentials"] for r in rows if r.get("credentials")},
    )


def status_bucket(state: str) -> str:
    if state in ACTIVE_STATES:
        return "booked"
    if state in {"cancelled", "late_cancel"}:
        return "cancelled"
    return state  # completed, no_show, rescheduled, or a Stride word we do not know


def pick_booking(records: list[dict], now: datetime) -> dict | None:
    """The booking a lead's page should lead with: the next visit still on the books,
    else the latest visit whatever happened to it (cancelled, completed, no show)."""
    upcoming = [r for r in records if status_bucket(r["state"]) == "booked" and r["start_utc"] >= now]
    if upcoming:
        return min(upcoming, key=lambda r: r["start_utc"])
    return max(records, key=lambda r: r["start_utc"]) if records else None


def lead_bookings(conn, practice_id: int, lead_ids: list, now: datetime) -> dict[str, dict]:
    """The booking to show for each lead, keyed by lead id (leads without one are absent)."""
    # Every visit of these leads: the callers only ask for leads their viewer may open, and a
    # patient's own booking is part of the lead wherever it is.
    records, _ = load_records(conn, practice_id, scope=FULL_ACCESS, lead_ids=lead_ids, limit=5000)
    by_lead: dict[str, list[dict]] = {}
    for r in records:
        if r["lead_id"]:
            by_lead.setdefault(str(r["lead_id"]), []).append(r)
    return {lead: pick_booking(items, now) for lead, items in by_lead.items()}


def dob_check(conn, lead_id) -> dict | None:
    """The patient gave a different birthday on the booking call than the lead has (the Sheet's).

    Booked anyway with the patient's date; staff correct the Sheet, and the Sheet's profile sync
    then updates the lead, which clears this.
    """
    row = conn.execute(
        "select l.date_of_birth as on_file,a.patient_dob as said from appointments a "
        "join leads l on l.id=a.lead_id where a.lead_id=%s and a.patient_dob is not null "
        "and l.date_of_birth is not null and a.patient_dob<>l.date_of_birth "
        "and a.state in ('booking','scheduled','unknown') order by a.created_at desc limit 1",
        (lead_id,),
    ).fetchone()
    return {"on_file": row["on_file"].isoformat(), "said": row["said"].isoformat()} if row else None


def booking_card(conn, practice_id: int, lead_id, now: datetime) -> dict | None:
    """The lead page booking card: the chosen visit plus, for Elliot, the call moment."""
    chosen = lead_bookings(conn, practice_id, [lead_id], now).get(str(lead_id))
    if not chosen:
        return None
    card = {**chosen, "quote": None, "dob_check": dob_check(conn, lead_id)}
    if chosen["call_log_id"]:
        call = conn.execute(
            "select coalesce(ct.transcript_text,cl.transcript_text) as transcript_text "
            "from call_logs cl left join call_transcripts ct on ct.call_log_id=cl.id where cl.id=%s",
            (chosen["call_log_id"],),
        ).fetchone()
        card["quote"] = booking_quote(call and call["transcript_text"])
    return card


def waiting_records(conn, practice_id: int, now: datetime, limit: int = 500, *,
                    scope: AccessScope) -> tuple[list[dict], bool]:
    """Our visits Stride has not shown yet (waiting for approval): upcoming soonest first,
    then past ones newest first (past and still waiting: the front desk never approved it)."""
    # Two loads so a long tail of old unapproved visits can never push upcoming ones out.
    upcoming, more_upcoming = load_records(conn, practice_id, scope=scope, lower=now, limit=limit,
                                            waiting_only=True)
    past, more_past = load_records(conn, practice_id, scope=scope, upper=now,
                                   limit=max(limit - len(upcoming), 0),
                                   waiting_only=True, newest_first=True)
    return upcoming + past, more_upcoming or more_past


def open_slots(conn, practice_id: int, lower: datetime, upper: datetime, timezone: str,
               now: datetime, *, scope: AccessScope) -> list[dict]:
    """Open slots cached from Stride's availability API (availability_slots, status open) in
    [lower, upper), from now on, per clinician, clinic (booking location: `location_id`,
    `location`) and clinic-local day. Nothing is estimated: the calendar draws these open and
    everything else closed. Each slot once per clinic; clinics sharing one Stride location (the
    demo's three) each list it, so a location filter shows only that clinic's open time. Only as
    fresh as the last sync, and only inside the cache window (today to 90 days ahead).
    Clock times and days are the clinic's own zone (`timezone`, its booking location's, else
    `timezone` given), like its visits, so an open time and the visit booked into it line up."""
    if not optional_tables(conn)["booking"]:
        return []
    rows = conn.execute(
        "select distinct c.stride_user_id as id,c.display_name as name,bl.id as location_id,"
        "bl.name as location,bl.timezone as zone,"
        "s.start_utc at time zone coalesce(bl.timezone,%s) as start_local,"
        "s.end_utc at time zone coalesce(bl.timezone,%s) as end_local "
        "from availability_slots s join clinicians c on c.id=s.clinician_id "
        "join booking_locations bl on bl.id=s.booking_location_id "
        "where s.practice_id=%s and c.is_active and s.status='open' and s.start_utc>=%s and s.start_utc<%s "
        f"and {scope.slots('s')} "
        "order by c.display_name,c.stride_user_id,bl.name,bl.id,start_local,end_local",
        (timezone, timezone, practice_id, max(lower, now), upper),
    ).fetchall()
    days: dict[tuple, dict] = {}
    for r in rows:
        key = (str(r["id"]), r["start_local"].date(), r["location_id"])
        day = days.setdefault(key, {"date": key[1].isoformat(), "practitioner_id": key[0],
                                    "practitioner_name": r["name"], "location_id": r["location_id"],
                                    "location": r["location"],
                                    "timezone": r.get("zone") or timezone, "slots": []})
        day["slots"].append({"start_local": r["start_local"].isoformat(timespec="minutes"),
                             "end_local": r["end_local"].isoformat(timespec="minutes")})
    return list(days.values())
