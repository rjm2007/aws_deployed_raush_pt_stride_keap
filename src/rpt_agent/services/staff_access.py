"""Which offices and services a signed-in person may see: the one place that turns it into SQL
(2026-12-24).

Every dashboard query about a lead, a visit or an open slot adds one of `AccessScope`'s conditions;
nobody writes the rule by hand. A row must pass both halves:

- Office: strict. What cannot be placed in an office (no location, free text that names no clinic, a
  Stride location we do not know) is for people with every office only.
- Service ("one front desk person only does physical therapy, one only pelvic health"): a case that
  names no service, or an empty one, is for everyone at the office, so a patient is never missed by
  all of them. A case that fits several ("pelvic": female or male) is for whoever has one of them.

- A lead's office is the clinic its location names, by the same rule as `clinic_directory.Directory
  .clinic` (exact in any case, else the one clinic whose name is in the words). Parity is tested in
  tests/test_office_access_integration.py: change both together.
- A lead's services are those its case names by the booking engine's matching (`Directory
  .case_services`, same parity test), without its last step, the practice default.
- A visit's office is the clinic the visit is at and its service the one it is booked as, not the
  lead's.

The conditions carry ids as plain integers and no parameters, so they fit into any query
whatever its placeholder style.
"""

from __future__ import annotations

from dataclasses import dataclass

# How a case names a pelvic service, in SQL. clinic_directory has the same patterns for Python;
# slot_booking.CONTEXT_SQL uses these too.
PELVIC_SQL_PATTERN = r"\mpelvic"
FEMALE_SQL_PATTERN = r"\m(female|woman|women|womens|lady|ladies)\M"
MALE_SQL_PATTERN = r"\m(male|man|men|mens)\M"

_SPACE = r"E' \t\n\r\f'"


def _letters(sql: str) -> str:
    return f"btrim(regexp_replace(lower({sql}),'[^a-z]+',' ','g'))"


def clinic_named_sql(practice: str, text: str) -> str:
    """The id of the active clinic `text` names, or null (Directory.clinic as SQL)."""
    wanted, name = f"lower(btrim({text},{_SPACE}))", f"lower(btrim(o.name,{_SPACE}))"
    return (
        "(select case when count(*) filter (where named.exact)>0 "
        "then min(named.id) filter (where named.exact) when count(*)=1 then min(named.id) end "
        f"from (select o.id,{name}={wanted} as exact from booking_locations o "
        f"where o.practice_id={practice} and o.is_active and {wanted}<>'' and ({name}={wanted} "
        f"or ({_letters('o.name')}<>'' "
        f"and strpos(' '||{_letters(text)}||' ',' '||{_letters('o.name')}||' ')>0))) named)"
    )


def _only_clinic_on(practice: str, stride_location: str) -> str:
    """The clinic with this Stride location id, when just one has it (the demo's three share one)."""
    return (
        "(select case when count(*)=1 then min(o.id) end from booking_locations o "
        f"where o.practice_id={practice} and o.is_active and o.stride_location_id={stride_location})"
    )


def lead_office_sql(lead: str = "l") -> str:
    return clinic_named_sql(f"{lead}.practice_id", f"{lead}.location")


def booking_office_sql(booking: str = "a", lead: str = "l") -> str:
    """The clinic of our own booking: the one it was booked at, else (bookings from before the
    booking engine) its Stride location or the lead's clinic."""
    return (
        f"(case when {booking}.booking_location_id is not null then (select o.id from "
        f"booking_locations o where o.id={booking}.booking_location_id and o.is_active) else "
        f"coalesce({_only_clinic_on(f'{booking}.practice_id', f'{booking}.location_id')},"
        f"{lead_office_sql(lead)}) end)"
    )


def stride_visit_office_sql(visit: str = "sa") -> str:
    """The clinic of a visit in Stride's export: its Stride location's, else the clinic our own
    booking of it was made at when several clinics share that Stride location, else the clinic
    Stride's location name names."""
    return (
        f"coalesce({_only_clinic_on(f'{visit}.practice_id', f'{visit}.location_id')},"
        "(select o.id from appointments ours join booking_locations o on o.id=ours.booking_location_id "
        f"where ours.practice_id={visit}.practice_id "
        f"and ours.stride_appointment_id={visit}.stride_id and o.is_active "
        f"and o.stride_location_id={visit}.location_id order by ours.id desc limit 1),"
        f"{clinic_named_sql(f'{visit}.practice_id', f'{visit}.location_name')})"
    )


_NONE = "'{}'::bigint[]"


def _gender(sql: str) -> str:
    return (f"case when {sql} ~ '{FEMALE_SQL_PATTERN}' and {sql} !~ '{MALE_SQL_PATTERN}' then 'female' "
            f"when {sql} ~ '{MALE_SQL_PATTERN}' and {sql} !~ '{FEMALE_SQL_PATTERN}' then 'male' end")


def services_named_sql(practice: str, text: str, *, partial: bool = True) -> str:
    """The ids (bigint[]) of the active services `text` can mean, {} when it names none: its name or
    an alias, else every name it is part of ("pelvic"), else for a pelvic case the pelvic services
    that fit (Directory.case_services as SQL). `partial` off for Stride's own words: an appointment
    type "Evaluation" is not our "Pelvic Health Evaluation"."""
    wanted, name = f"lower(btrim({text},{_SPACE}))", "lower(ct.name)"
    part = f"when strpos({name},{wanted})>0 then 1 " if partial else ""
    return (
        "array(select fit.id from (select ranked.id,ranked.rank,min(ranked.rank) over () as best "
        f"from (select ct.id,case when {name}={wanted} or {wanted}=any(select lower(alias) "
        f"from unnest(ct.aliases) alias) then 0 {part}"
        f"when {wanted} ~ '{PELVIC_SQL_PATTERN}' and {name} ~ '{PELVIC_SQL_PATTERN}' "
        f"and coalesce({_gender(wanted)}={_gender(name)},true) then 2 end as rank "
        f"from case_types ct where ct.practice_id={practice} and ct.is_active and {wanted}<>''"
        ") ranked where ranked.rank is not null) fit where fit.rank=fit.best)"
    )


def _first_named(*service_sets: str) -> str:
    return f"coalesce({','.join(f'nullif({ids},{_NONE})' for ids in service_sets)},{_NONE})"


def _service(condition: str) -> str:
    return f"array(select ct.id from case_types ct where ct.is_active and {condition})"


def lead_services_sql(lead: str = "l") -> str:
    return services_named_sql(f"{lead}.practice_id", f"{lead}.lead_type")


def booking_services_sql(booking: str = "a", lead: str = "l") -> str:
    """Our own booking: the service it was booked as, else (older ones) the lead's case."""
    return (f"case when {booking}.case_type_id is not null "
            f"then {_service(f'ct.id={booking}.case_type_id')} else {lead_services_sql(lead)} end")


def stride_visit_services_sql(visit: str = "sa") -> str:
    """A visit in Stride's export: the service of its appointment type, else the service of our own
    booking of it, else what the type's name or Stride's case title says, else its lead's case. A
    type several of our services share (the demo's do) decides only when nothing else does."""
    of_type = _service(f"ct.practice_id={visit}.practice_id "
                       f"and ct.stride_appointment_type_id={visit}.appointment_type_id")
    case_title = (f"(select sc.title from stride_cases sc where sc.practice_id={visit}.practice_id "
                  f"and sc.stride_id={visit}.case_stride_id and sc.deleted_at is null)")
    return _first_named(
        f"(case when cardinality({of_type})=1 then {of_type} end)",
        _service(f"ct.id=(select ours.case_type_id from appointments ours "
                 f"where ours.practice_id={visit}.practice_id "
                 f"and ours.stride_appointment_id={visit}.stride_id order by ours.id desc limit 1)"),
        services_named_sql(f"{visit}.practice_id", f"{visit}.appointment_type", partial=False),
        services_named_sql(f"{visit}.practice_id", case_title, partial=False),
        f"(select {lead_services_sql('linked')} from stride_patients sl join leads linked "
        f"on linked.id=sl.lead_id where sl.practice_id={visit}.practice_id "
        f"and sl.stride_id={visit}.patient_stride_id and sl.deleted_at is null limit 1)",
        of_type,
    )


def _ids(values: tuple[int, ...]) -> str:
    return ",".join(str(int(value)) for value in values)


@dataclass(frozen=True)
class AccessScope:
    """The offices and services one request may touch. No arguments = none: forgetting to fill it in
    shows nothing rather than everything."""

    all_offices: bool = False
    office_ids: tuple[int, ...] = ()
    all_services: bool = False
    service_ids: tuple[int, ...] = ()

    @property
    def limited(self) -> bool:
        return not (self.all_offices and self.all_services)

    def has_office(self, office_id: int | None) -> bool:
        return self.all_offices or (office_id is not None and office_id in self.office_ids)

    def has_service(self, service_id: int | None) -> bool:
        return self.all_services or (service_id is not None and service_id in self.service_ids)

    def has_case(self, service_ids: list[int]) -> bool:
        """May they work on a case that names these services (Directory.case_services)?"""
        return not service_ids or any(self.has_service(service_id) for service_id in service_ids)

    # --- as SQL conditions ---------------------------------------------------------------------

    def office(self, office_sql: str) -> str:
        """The clinic id `office_sql` gives is one of these offices. True for everything (no office
        included) when the person has every office."""
        if self.all_offices:
            return "true"
        return f"coalesce({office_sql} in ({_ids(self.office_ids)}),false)" if self.office_ids else "false"

    def service(self, service_sql: str) -> str:
        """The one service id `service_sql` gives is one of these services."""
        if self.all_services:
            return "true"
        return (f"coalesce({service_sql} in ({_ids(self.service_ids)}),false)"
                if self.service_ids else "false")

    def _case(self, services_sql: str) -> str:
        if self.all_services:
            return "true"
        # offset 0: work the list out once per row, not once per use.
        return ("(select cardinality(named.ids)=0 or named.ids && "
                f"'{{{_ids(self.service_ids)}}}'::bigint[] "
                f"from (select {services_sql} as ids offset 0) named)")

    def _both(self, office_sql: str, services_sql: str) -> str:
        return f"({self.office(office_sql)} and {self._case(services_sql)})"

    def leads(self, lead: str = "l") -> str:
        """Condition on a `leads` row."""
        return self._both(lead_office_sql(lead), lead_services_sql(lead))

    def bookings(self, booking: str = "a", lead: str = "l") -> str:
        """Condition on one of our `appointments`, joined to its lead."""
        return self._both(booking_office_sql(booking, lead), booking_services_sql(booking, lead))

    def stride_visits(self, visit: str = "sa") -> str:
        """Condition on a `stride_appointments` row."""
        return self._both(stride_visit_office_sql(visit), stride_visit_services_sql(visit))

    def slots(self, slot: str = "s") -> str:
        """Condition on an `availability_slots` row: at one of the offices, and its therapist does one
        of the services there in a visit of that length."""
        if self.all_services:
            return self.office(f"{slot}.booking_location_id")
        return (f"({self.office(f'{slot}.booking_location_id')} and exists(select 1 "
                "from clinician_assignments ca join case_types ct on ct.id=ca.case_type_id "
                f"where ca.is_active and ct.is_active and ca.clinician_id={slot}.clinician_id "
                f"and ca.booking_location_id={slot}.booking_location_id "
                f"and ct.duration_minutes={slot}.duration_minutes and {self.service('ct.id')}))")


FULL_ACCESS = AccessScope(all_offices=True, all_services=True)


def can_see_lead(conn, scope: AccessScope, lead_id, *, lock: bool = False) -> bool:
    """False for a lead outside their offices or services and for no such lead alike: the caller answers both with
    the same 404, so an id says nothing about other offices' patients. `lock` keeps the lead's row
    until the end of the transaction, so its office cannot change under a write."""
    if not scope.limited:
        return True  # the caller's own query decides whether the lead exists
    return conn.execute(
        "select 1 from leads l where l.id::text=%s and " + scope.leads("l")
        + (" for update" if lock else ""), (str(lead_id),)
    ).fetchone() is not None
