"""The clinic directory: every clinic fact staff may change, read from the database (owner, 2026-11-26).

Clinics (booking_locations: address, phone, front desk hours, time zone, default, order), the services
we book (case_types) and who does what where (clinician_assignments) used to be spread over code and
prompts (front_desk.py hours, sms_agent_texts.py addresses, a Literal in the dashboard, enums in the
SMS tool schema). Now one query loads them and everything else reads this module.

The rule (migration 059, view v_location_services): a clinic OFFERS a service when at least one active
therapist is assigned to it there. So "Laguna Niguel only does pelvic" is an assignment change, and
a lead, a dashboard lead, a demo form lead or a booking for a pair no clinic offers is refused with
`describe_not_offered`'s sentence, which staff and the agents can repeat word for word.

`load_directory` is one round trip (the database is ~170 ms from the API); callers load it once per
request / tick and pass the `Directory` around, never one query per lead.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as clock_time
from typing import Any
from zoneinfo import ZoneInfo

from .staff_access import (
    FEMALE_SQL_PATTERN,
    MALE_SQL_PATTERN,
    PELVIC_SQL_PATTERN,
    SEPARATORS_SQL_PATTERN,
    SPACES_PATTERN,
    VAGUE_WORDS,
    AccessScope,
)

# The refusal code for a clinic + service the clinic does not offer: Sheet Start / Restart, dashboard
# lead, demo form lead (with describe_not_offered's sentence).
CASE_NOT_OFFERED = "case_not_offered_at_location"

DIRECTORY_SQL = """
with clinics as (
  select bl.id,bl.name,bl.address_1,bl.city,bl.state,bl.zip,bl.phone,bl.timezone,
         bl.front_desk_hours,bl.front_desk_last_call_minutes,bl.is_default,bl.sort_order
  from booking_locations bl
  where bl.practice_id=%(practice_id)s and bl.is_active
), services as (
  select ct.id,ct.name,ct.aliases,ct.is_default,ct.stride_appointment_type_id,ct.duration_minutes
  from case_types ct
  where ct.practice_id=%(practice_id)s and ct.is_active
), pairs as (
  -- The same joins as v_location_services, plus the therapist (the view has one row per service).
  select ca.booking_location_id as clinic_id,ca.case_type_id as service_id,c.id as therapist_id,
         c.display_name,c.credentials,c.gender
  from clinician_assignments ca
  join clinics on clinics.id=ca.booking_location_id
  join services on services.id=ca.case_type_id
  join clinicians c on c.id=ca.clinician_id and c.is_active and c.practice_id=%(practice_id)s
  where ca.is_active
)
select
  (select coalesce(json_agg(row_to_json(clinics) order by clinics.sort_order,lower(clinics.name)),
                   '[]'::json) from clinics) as clinics,
  (select coalesce(json_agg(row_to_json(services) order by lower(services.name)),'[]'::json)
     from services) as services,
  (select coalesce(json_agg(row_to_json(pairs) order by lower(pairs.display_name),pairs.therapist_id),
                   '[]'::json) from pairs) as pairs
"""

__all__ = ["FEMALE_SQL_PATTERN", "MALE_SQL_PATTERN", "PELVIC_SQL_PATTERN"]  # re-exported
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
# One front desk clock value, "HH:MM" 24-hour (migration 060 checks the same pattern).
CLOCK_PATTERN = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")

log = logging.getLogger(__name__)

# A pelvic case is never general Physical Therapy (production simulation 4h, 2026-12-11: a Sheet case
# "Pelvic floor" matched no name or alias, fell back to the default service and Elliot offered an
# orthopedic therapist). Any case with a word starting "pelvic" ("pelvic floor", "pelvic PT") can only be
# a service whose name has one; a gender word in it picks the female or male evaluation. Not "pelvis"
# (reviewer 2026-12-11): "hip / pelvis fracture" is orthopedic, general PT as before.
# slot_booking.CONTEXT_SQL applies the same rule in SQL (PELVIC_SQL_PATTERN, GENDER_SQL_*): keep them
# together.
PELVIC_PATTERN = re.compile(r"\bpelvic", re.IGNORECASE)
FEMALE_PATTERN = re.compile(r"\b(female|woman|women|womens|lady|ladies)\b", re.IGNORECASE)
MALE_PATTERN = re.compile(r"\b(male|man|men|mens)\b", re.IGNORECASE)


def is_pelvic(text: str | None) -> bool:
    return bool(PELVIC_PATTERN.search(str(text or "")))


def gender_of(text: str | None) -> str | None:
    """'female' / 'male' when the words name one gender ("female pelvic floor", "Pelvic Health
    Evaluation - Male"); None for neither or both."""
    female = bool(FEMALE_PATTERN.search(str(text or "")))
    male = bool(MALE_PATTERN.search(str(text or "")))
    return "female" if female and not male else "male" if male and not female else None


def pelvic_fits(text: str | None, names: list[str]) -> list[str]:
    """The pelvic service names a pelvic case can mean ([] for a case that is not pelvic): every
    service named pelvic, less the other gender's when the case names one. One fit = that service;
    several = ask which (WHICH_SERVICE); none = not a service we book, never the default."""
    if not is_pelvic(text):
        return []
    wanted = gender_of(text)
    return [name for name in names if is_pelvic(name)
            and (wanted is None or gender_of(name) in (None, wanted))]


@dataclass(frozen=True)
class Service:
    id: int
    name: str
    stride_appointment_type_id: int | None = None
    duration_minutes: int | None = None
    is_default: bool = False
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Therapist:
    id: int
    name: str
    credentials: str | None
    services: tuple[str, ...]   # service names this therapist does at this clinic
    gender: str | None = None   # female / male (migration 061); None = not set

    @property
    def label(self) -> str:
        """"Priya Desai (PT, female)": the agents answer "a female therapist?" from it."""
        extras = [part for part in (self.credentials, self.gender) if part]
        return f"{self.name} ({', '.join(extras)})" if extras else self.name


@dataclass(frozen=True)
class Clinic:
    id: int
    name: str
    timezone: str
    address_1: str | None = None
    city: str | None = None
    state: str | None = None
    zip: str | None = None
    phone: str | None = None
    front_desk_hours: dict | None = None
    front_desk_last_call_minutes: int = 10
    is_default: bool = False
    services: tuple[Service, ...] = ()
    therapists: tuple[Therapist, ...] = ()

    @property
    def address(self) -> str:
        """"30100 Town Center Drive, Suite YZ, Laguna Niguel, CA 92677" ("" when none is set)."""
        region = " ".join(part for part in (self.state, self.zip) if part)
        return ", ".join(part for part in (self.address_1, self.city, region) if part)

    @property
    def service_names(self) -> tuple[str, ...]:
        return tuple(service.name for service in self.services)

    def offers(self, service: Service | None) -> bool:
        return service is not None and any(s.id == service.id for s in self.services)

    def therapists_for(self, service: Service | None) -> tuple[Therapist, ...]:
        if service is None:
            return self.therapists
        return tuple(t for t in self.therapists if service.name in t.services)


_SEPARATORS = re.compile(SEPARATORS_SQL_PATTERN.replace(r"\m", r"\b").replace(r"\M", r"\b"))


def _spaced(value: str | None) -> str:
    """Lower case, one plain space between words, none around them (staff_access._spaced)."""
    return re.sub(SPACES_PATTERN, " ", str(value or "").lower()).strip(" ")


def _letters(value: str | None) -> str:
    return " ".join(re.sub(r"[^a-z]", " ", str(value or "").lower()).split())


def _join(names: list[str] | tuple[str, ...]) -> str:
    """"A", "A and B", "A, B and C"."""
    names = list(names)
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _clock(value: str) -> str:
    """"07:00" -> "7:00 AM", "13:30" -> "1:30 PM"."""
    parsed = clock_time.fromisoformat(str(value)[:5])
    return f"{parsed:%I:%M %p}".lstrip("0")


def _valid_day(window: Any) -> bool:
    return (isinstance(window, dict) and CLOCK_PATTERN.match(str(window.get("open") or "")) is not None
            and CLOCK_PATTERN.match(str(window.get("close") or "")) is not None
            and str(window["open"]) < str(window["close"]))


def clean_hours(hours: Any, clinic: str = "") -> dict | None:
    """Front desk hours with every unreadable day closed. Staff edit booking_locations.front_desk_hours
    by hand, and one bad value ("7:00", "24:00", a day with no close) used to raise inside the
    worker's claim for every lead of the practice, so no call or text went out (breaker,
    2026-11-26). A bad day is logged and reads as closed: Elliot then offers no transfer that day,
    never a crash. Migration 060 refuses such values from now on."""
    if not isinstance(hours, dict) or not hours:
        if hours:
            log.warning("front_desk_hours_invalid", extra={
                "event": "front_desk_hours_invalid", "details": {"clinic": clinic, "day": "all"}})
        return None
    clean: dict[str, Any] = {}
    for day in range(1, 8):
        window = hours.get(str(day))
        if window is None or _valid_day(window):
            clean[str(day)] = window
            continue
        clean[str(day)] = None
        log.warning("front_desk_hours_invalid", extra={
            "event": "front_desk_hours_invalid", "details": {"clinic": clinic, "day": day}})
    return clean


def hours_text(hours: dict | None) -> str:
    """"Mon-Fri 7:00 AM-7:00 PM, Sat 7:00 AM-1:30 PM, Sun closed": consecutive days with the same
    window are grouped, so the agents read a short line. An unreadable day reads "closed"."""
    if not hours:
        return "hours not set"
    windows = []
    for day in range(1, 8):
        window = hours.get(str(day))
        windows.append(f"{_clock(window['open'])}-{_clock(window['close'])}"
                       if _valid_day(window) else "closed")
    parts, start = [], 0
    for index in range(1, 8):
        if index == 7 or windows[index] != windows[start]:
            days = DAY_NAMES[start] if index - 1 == start else f"{DAY_NAMES[start]}-{DAY_NAMES[index - 1]}"
            parts.append(f"{days} {windows[start]}")
            start = index
    return ", ".join(parts)


def not_offered_sentence(clinic: str, clinic_services: list[str] | tuple[str, ...], service: str,
                         elsewhere: list[str] | tuple[str, ...]) -> str:
    """The refusal sentence from plain names (the booking engine has them from its own query)."""
    first = (f"{clinic} only offers {_join(clinic_services)}." if clinic_services
             else f"{clinic} has no services set up for booking.")
    second = (f"{service} is offered at {_join(elsewhere)}." if elsewhere
              else f"No clinic offers {service} right now.")
    return f"{first} {second}"


@dataclass(frozen=True)
class Directory:
    practice_id: int | None
    clinics: tuple[Clinic, ...]
    services: tuple[Service, ...]   # every active service, offered anywhere or not

    # --- lookups -----------------------------------------------------------------------------

    @property
    def default(self) -> Clinic | None:
        return next((clinic for clinic in self.clinics if clinic.is_default), None)

    def clinic(self, name: str | None) -> Clinic | None:
        """The clinic a lead names: exact (any case), else the one clinic whose name is in the words
        ("dana point office"); None when unknown or empty."""
        wanted = _spaced(name)
        if not wanted:
            return None
        exact = next((c for c in self.clinics if _spaced(c.name) == wanted), None)
        if exact:
            return exact
        words = f" {_letters(wanted)} "
        found = [c for c in self.clinics if _letters(c.name) and f" {_letters(c.name)} " in words]
        return found[0] if len(found) == 1 else None

    def clinic_or_default(self, name: str | None) -> Clinic | None:
        return self.clinic(name) or self.default

    def front_desk_phone(self, name: str | None) -> str:
        """The lead's clinic's phone, else the default clinic's ("" when neither has one)."""
        clinic = self.clinic(name)
        return (clinic.phone if clinic and clinic.phone else None) or (
            self.default.phone if self.default and self.default.phone else "")

    def service(self, text: str | None, *, spoken: bool = False) -> Service | None:
        """The service a case names, by the booking engine's rule (slot_booking.CONTEXT_SQL): name or
        alias, else a unique partial match ("pelvic"), else the practice default unless the patient
        said it (a spoken service that matches nothing is not guessed)."""
        wanted = str(text or "").strip().lower()
        if wanted:
            for service in self.services:
                if service.name.lower() == wanted or wanted in (a.lower() for a in service.aliases):
                    return service
            partial = [s for s in self.services if wanted in s.name.lower()]
            if len(partial) == 1:
                return partial[0]
            if partial:
                # "pelvic" fits the male and the female evaluation (2026-11-27): never the default.
                return None
            if is_pelvic(wanted):
                # "Pelvic floor", "pelvic PT", "female pelvic" (2026-12-11): a pelvic service only.
                fits = pelvic_fits(wanted, [s.name for s in self.services])
                return next(s for s in self.services if s.name == fits[0]) if len(fits) == 1 else None
        if spoken:
            return None
        return next((s for s in self.services if s.is_default), None)

    def ambiguous(self, text: str | None) -> list[Service]:
        """The services a case could mean when it names none exactly but fits several ("pelvic",
        "pelvic floor")."""
        wanted = str(text or "").strip().lower()
        if not wanted or self.service(text, spoken=True):
            return []
        partial = [s for s in self.services if wanted in s.name.lower()]
        if not partial and is_pelvic(wanted):
            fits = pelvic_fits(wanted, [s.name for s in self.services])
            partial = [s for s in self.services if s.name in fits]
        partial.sort(key=lambda s: s.name.lower())
        return partial if len(partial) > 1 else []

    def access_services(self, text: str | None) -> list[int]:
        """The ids of the services a case really names, none when it is empty or unclear: who may see
        the lead (staff_access.py, whose SQL must say the same). Booking uses `service` instead."""
        wanted = _spaced(text)
        if not wanted:
            return []
        pelvic = [s.id for s in self.services if any(map(is_pelvic, (s.name, *s.aliases)))]
        gender = gender_of(wanted)
        exact = [s.id for s in self.services if wanted in map(_spaced, (s.name, *s.aliases))]
        if exact:
            return sorted(pelvic if is_pelvic(wanted) and gender is None else exact)
        found, rest = set(), wanted
        if is_pelvic(wanted):
            found = {s.id for s in self.services if s.id in pelvic
                     and (gender is None or gender_of(s.name) in (None, gender))}
            # "PT and pelvic floor" also names PT; "pelvic PT" does not.
            rest = " ".join(part for part in _SEPARATORS.split(str(text).lower()) if not is_pelvic(part))
        words = _letters(rest)
        contained = {s.id for s in self.services
                     if any(name and f" {name} " in f" {words} " for name in map(_letters, (s.name, *s.aliases)))}
        if contained:
            return sorted(found | contained)
        if any(len(word) >= 4 and not any(vague.startswith(word) for vague in VAGUE_WORDS)
               for word in words.split()):
            shortened = [s.id for s in self.services if f" {words}" in f" {_letters(s.name)}"]
            if len(shortened) == 1:
                found.update(shortened)
        return sorted(found)

    def service_by_id(self, service_id: int) -> Service | None:
        return next((s for s in self.services if s.id == service_id), None)

    # --- the rule ----------------------------------------------------------------------------

    def offered(self, location: str | None, case: str | None) -> bool:
        clinic = self.clinic(location)
        return bool(clinic and clinic.offers(self.service(case)))

    def offered_at(self, service: Service | None) -> list[Clinic]:
        return [clinic for clinic in self.clinics if clinic.offers(service)]

    def not_offered(self, location: str | None, case: str | None) -> str | None:
        """The sentence to refuse a known clinic + known service that clinic does not offer; None
        when it is offered or either side is unknown (other checks own those)."""
        clinic, service = self.clinic(location), self.service(case)
        if not clinic or not service or clinic.offers(service):
            return None
        return self.describe_not_offered(clinic, service)

    def describe_not_offered(self, clinic: Clinic, service: Service) -> str:
        """"Laguna Niguel only offers Physical Therapy - Pelvic. Physical Therapy is offered at Dana
        Point and Mission Viejo." Plain words staff (Sheet), the dashboard and both agents repeat."""
        return not_offered_sentence(
            clinic.name, clinic.service_names, service.name,
            [c.name for c in self.offered_at(service) if c.id != clinic.id])

    # --- what the agents read ----------------------------------------------------------------

    def clinic_line(self, clinic: Clinic) -> str:
        parts = [f"{clinic.name}: {clinic.address or 'address not set'}."]
        if clinic.phone:
            parts.append(f"Phone {clinic.phone}.")
        parts.append(f"Front desk {hours_text(clinic.front_desk_hours)}.")
        parts.append(f"Services: {', '.join(clinic.service_names) or 'none'}.")
        # Where a clinic offers several services, name each therapist's own ones: the agents only
        # know "Dr X only does pelvic" from this line (owner, 2026-11-26).
        several = len(clinic.service_names) > 1
        parts.append("Therapists: " + (", ".join(
            f"{t.label[:-1]}; {', '.join(t.services)})" if several and t.label != t.name
            else f"{t.name} ({', '.join(t.services)})" if several
            else t.label
            for t in clinic.therapists) or "none") + ".")
        return " ".join(parts)

    def directory_text(self) -> str:
        """One line per clinic (call variable `clinic_directory`, SMS agent Context)."""
        return "\n".join(self.clinic_line(clinic) for clinic in self.clinics)

    def services_text(self) -> str:
        """"Laguna Niguel: Physical Therapy - Pelvic. Dana Point: Physical Therapy." (`clinic_services`)."""
        return " ".join(f"{c.name}: {', '.join(c.service_names) or 'none'}." for c in self.clinics)

    def therapists_text(self, location: str | None, case: str | None) -> str:
        """Therapists for the lead's clinic and service, comma separated (`clinic_therapists`)."""
        clinic = self.clinic(location)
        if not clinic:
            return ""
        service = self.service(case)
        therapists = clinic.therapists_for(service)
        if several := {s.name for s in self.ambiguous(case)}:
            # "Pelvic floor" (2026-12-11): the pelvic therapists only, never the whole clinic.
            therapists = tuple(t for t in clinic.therapists if several & set(t.services))
        elif service is None and is_pelvic(case):
            # A pelvic case that fits no pelvic service here (breaker 2026-12-11): nobody, never
            # the general PT therapists.
            therapists = ()
        return ", ".join(f"{t.name} ({t.gender})" if t.gender else t.name for t in therapists)

    def call_variables(self, location: str | None, case: str | None) -> dict[str, str]:
        """The Vapi call variables (contract with the voice agent's prompt)."""
        return {
            "clinic_directory": self.directory_text(),
            "clinic_services": self.services_text(),
            "clinic_therapists": self.therapists_text(location, case),
        }


def clinics_payload(directory: Directory, *, scope: AccessScope) -> dict[str, Any]:
    """GET /api/v1/dashboard/clinics: the clinics and services the viewer may see."""
    mine = {s.name for s in directory.services if scope.has_service(s.id)}
    return {
        "clinics": [{
            "id": c.id, "name": c.name, "is_default": c.is_default, "address": c.address,
            "phone": c.phone, "timezone": c.timezone,
            "services": [{"id": s.id, "name": s.name} for s in c.services if s.name in mine],
            "therapists": [{"id": t.id, "name": t.name, "credentials": t.credentials,
                            "gender": t.gender, "services": [name for name in t.services if name in mine]}
                           for t in c.therapists if mine.intersection(t.services)],
        } for c in directory.clinics if scope.has_office(c.id)],
        "services": [{"id": s.id, "name": s.name} for s in directory.services if s.name in mine],
    }


def _service(row: dict[str, Any]) -> Service:
    return Service(id=int(row["id"]), name=row["name"],
                   stride_appointment_type_id=row.get("stride_appointment_type_id"),
                   duration_minutes=row.get("duration_minutes"),
                   is_default=bool(row.get("is_default")),
                   aliases=tuple(row.get("aliases") or ()))


def build_directory(practice_id: int | None, row: dict[str, Any] | None) -> Directory:
    """A Directory from DIRECTORY_SQL's row (split out so tests need no database)."""
    row = row or {}
    services = tuple(_service(s) for s in row.get("services") or [])
    by_id = {s.id: s for s in services}
    offered: dict[int, list[Service]] = {}
    people: dict[int, dict[int, dict[str, Any]]] = {}
    for pair in row.get("pairs") or []:
        service = by_id.get(int(pair["service_id"]))
        if service is None:
            continue
        clinic_id = int(pair["clinic_id"])
        if service not in offered.setdefault(clinic_id, []):
            offered[clinic_id].append(service)
        person = people.setdefault(clinic_id, {}).setdefault(int(pair["therapist_id"]), {
            "name": pair["display_name"], "credentials": pair.get("credentials"),
            "gender": pair.get("gender"), "services": []})
        if service.name not in person["services"]:
            person["services"].append(service.name)
    clinics = []
    for c in row.get("clinics") or []:
        clinic_id = int(c["id"])
        mine = sorted(offered.get(clinic_id, []), key=lambda s: s.name.lower())
        therapists = tuple(
            Therapist(id=tid, name=p["name"], credentials=p["credentials"],
                      services=tuple(sorted(p["services"], key=str.lower)), gender=p.get("gender"))
            for tid, p in people.get(clinic_id, {}).items())
        clinics.append(Clinic(
            id=clinic_id, name=c["name"], timezone=c["timezone"], address_1=c.get("address_1"),
            city=c.get("city"), state=c.get("state"), zip=c.get("zip"), phone=c.get("phone"),
            front_desk_hours=clean_hours(c.get("front_desk_hours"), c["name"]),
            front_desk_last_call_minutes=int(c.get("front_desk_last_call_minutes") or 0),
            is_default=bool(c.get("is_default")), services=tuple(mine), therapists=therapists))
    return Directory(practice_id=practice_id, clinics=tuple(clinics), services=services)


def load_directory(conn, practice_id: int) -> Directory:
    """Every active clinic of the practice with its services and therapists: one query."""
    row = conn.execute(DIRECTORY_SQL, {"practice_id": practice_id}).fetchone()
    return build_directory(practice_id, row)


# Module-level helpers with the shapes the architecture names (one query each; a caller that needs
# more than one answer loads the Directory once instead).

def offered(conn, practice_id: int, location_name: str | None, case_type_name: str | None) -> bool:
    return load_directory(conn, practice_id).offered(location_name, case_type_name)


def describe_not_offered(conn, practice_id: int, location_name: str | None,
                         case_type_name: str | None) -> str | None:
    return load_directory(conn, practice_id).not_offered(location_name, case_type_name)


def not_offered_refusal(conn, practice_id: int, location: Any, case: Any, *,
                        cache: dict[int, Directory] | None = None) -> str | None:
    """The refusal sentence for a lead's clinic + case, or None (offered, no clinic, or an unknown
    side: other checks own those). One rule for every path that starts or restarts outreach: Sheet
    Start / Restart, the board's move to New, a review's "use new location / case".

    `cache`: a dict the caller keeps for one tick or request (practice id -> Directory), so a Sheet
    poll that starts many rows reads the directory once, not once per row."""
    location, case = str(location or "").strip(), str(case or "").strip()
    if not location:
        return None
    directory = cache.get(practice_id) if cache is not None else None
    if directory is None:
        directory = load_directory(conn, practice_id)
        if cache is not None:
            cache[practice_id] = directory
    if several := directory.ambiguous(case):
        # A Sheet case like "pelvic" from before the male / female split: staff pick the service.
        return (f"Case {case} could be {' or '.join(s.name for s in several)}. Pick one from the "
                "Case drop-down.")
    if is_pelvic(case) and directory.service(case) is None:
        # A pelvic case no pelvic service fits (breaker 2026-12-11): the booking engine says
        # UNKNOWN_SERVICE, so outreach would call about a visit it cannot book.
        return f"Case {case} is not a pelvic service we book. Pick one from the Case drop-down."
    return directory.not_offered(location, case)


def directory_text(conn, practice_id: int) -> str:
    return load_directory(conn, practice_id).directory_text()


def clinic_address(conn, clinic_name: str | None, practice_id: int | None = None) -> str:
    """One clinic's address for a text ("" when unknown or none set). `practice_id` None = the first
    practice that has a clinic by that name (the SMS texts' callers may not know it)."""
    if conn is None or not str(clinic_name or "").strip():
        return ""
    row = conn.execute(
        "select address_1,city,state,zip from booking_locations where is_active "
        "and lower(name)=lower(%s) and (%s::bigint is null or practice_id=%s) "
        "order by practice_id limit 1",
        (str(clinic_name).strip(), practice_id, practice_id),
    ).fetchone()
    if not row:
        return ""
    return Clinic(id=0, name=str(clinic_name), timezone="UTC", address_1=row.get("address_1"),
                  city=row.get("city"), state=row.get("state"), zip=row.get("zip")).address


# The named clinic's phone, else the practice's default clinic's: one indexed lookup for a text that
# names the front desk number without a loaded Directory. `practice_id` None = the first practice.
FRONT_DESK_PHONE_SQL = """
select bl.phone from booking_locations bl
where bl.is_active and coalesce(bl.phone,'')<>''
  and (%(practice_id)s::bigint is null or bl.practice_id=%(practice_id)s)
  and (lower(bl.name)=lower(%(clinic)s) or bl.is_default)
order by (lower(bl.name)=lower(%(clinic)s)) desc, bl.practice_id
limit 1
"""


def front_desk_phone(conn, clinic_name: str | None, practice_id: int | None = None) -> str:
    """The front desk number for a text: the lead's clinic's phone, else the default clinic's; ""
    without a database or a phone on file (callers fall back to CLINIC_FRONT_DESK_PHONE)."""
    if conn is None:
        return ""
    row = conn.execute(FRONT_DESK_PHONE_SQL, {"practice_id": practice_id,
                                              "clinic": str(clinic_name or "").strip()}).fetchone()
    return (row or {}).get("phone") or ""


def utc_offsets(timezone: str, start: date, days: int = 400) -> str:
    """The zone's UTC offset now and after each daylight-saving change within `days`, for an agent
    that must write absolute times: "-05:00 until Mar 13 2027, -04:00 from Mar 14 2027 to Nov 6 2027,
    -05:00 from Nov 7 2027". `start` is a date in that zone."""
    zone = ZoneInfo(timezone)

    def offset(day: date) -> str:
        delta = datetime.combine(day, clock_time(12), zone).utcoffset() or timedelta(0)
        minutes = int(delta.total_seconds() // 60)
        sign = "-" if minutes < 0 else "+"
        return f"{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"

    def say(day: date) -> str:
        return f"{day:%b} {day.day} {day.year}"

    spans, first, current = [], start, offset(start)
    for step in range(1, days + 1):
        day = start + timedelta(days=step)
        value = offset(day)
        if value != current:
            spans.append((first, day - timedelta(days=1), current))
            first, current = day, value
    spans.append((first, None, current))
    if len(spans) == 1:
        return current
    parts = []
    for index, (begin, end, value) in enumerate(spans):
        if index == 0:
            parts.append(f"{value} until {say(end)}")
        elif end is None:
            parts.append(f"{value} from {say(begin)}")
        else:
            parts.append(f"{value} from {say(begin)} to {say(end)}")
    return ", ".join(parts)
