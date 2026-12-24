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
- A lead's services are those its case really names (`Directory.access_services`, same parity test):
  a service's name or alias alone or among other words ("PT eval"), a shortened name that can mean one
  service only, or every pelvic service for a pelvic case that does not say female or male. A case
  naming two ("PT / pelvic") is for whoever has either, but an exact name or alias means only what
  it says ("Physical Therapy - Pelvic" is not also Physical Therapy). Not the booking engine's matching: that one has
  to pick a service, this one must not hide a patient on a guess.
- A visit's office is the clinic the visit is at and its service the one it is booked as, not the
  lead's.
- A lead a person may open shows all its visits, whatever their office or service, so the front desk
  never books the patient twice (owner). Calendars and visit lists show only the person's own.

The conditions carry ids as plain integers and no parameters, so they fit into any query
whatever its placeholder style.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

# How a case names a pelvic service, in SQL. clinic_directory has the same patterns for Python;
# slot_booking.CONTEXT_SQL uses these too.
PELVIC_SQL_PATTERN = r"\mpelvic"
FEMALE_SQL_PATTERN = r"\m(female|woman|women|womens|lady|ladies)\M"
MALE_SQL_PATTERN = r"\m(male|man|men|mens)\M"

# Words that say nothing about which service a shortened case means ("health", "evaluation"): a lead
# with only these is unrecognised, so everyone at the office sees it.
VAGUE_WORDS = ("evaluation", "health", "initial", "visit", "appointment", "session", "treatment",
               "therapy", "general", "follow", "patient", "consultation", "service", "female", "women",
               "womens", "woman", "ladies", "male", "mens")

# Every kind of space pasted text brings along (no-break, ideographic, vertical tab ...). Written out so
# that Postgres and Python (clinic_directory) agree; their own ideas of a space differ.
SPACES_PATTERN = (r"[\u0009-\u000d\u001c-\u0020\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+")

# What stands between two services in one case ("PT / pelvic", "PT and pelvic floor"). Not a dash:
# "Physical Therapy - Pelvic" is one service.
SEPARATORS_SQL_PATTERN = (r"[/\\|,;&+\u000a-\u000d\u0085\u2028\u2029]|\m(?:and|or|plus|with)\M")


def _spaced(sql: str) -> str:
    """Lower case, one plain space between words, none around them (clinic_directory._spaced as SQL)."""
    return f"btrim(regexp_replace(lower({sql}),'{SPACES_PATTERN}',' ','g'),' ')"


def _letters(sql: str) -> str:
    return f"btrim(regexp_replace(lower({sql}),'[^a-z]+',' ','g'))"


def _named(practice: str, text: str, which: str) -> str:
    return (
        # The clinics once per query, not once per lead: nothing in here may depend on the lead.
        f"(with o as materialized (select id,practice_id,is_active,{_spaced('name')} as name,"
        f"{_letters('name')} as letters from booking_locations) "
        "select case when count(*) filter (where named.exact)>0 "
        "then min(named.id) filter (where named.exact) when count(*)=1 then min(named.id) end "
        f"from (select o.id,o.name=w.wanted as exact from (select {_spaced(text)} as wanted,"
        f"' '||{_letters(text)}||' ' as words offset 0) w "
        f"join o on o.practice_id={practice}{which} and w.wanted<>'' and (o.name=w.wanted "
        "or (o.letters<>'' and strpos(w.words,' '||o.letters||' ')>0))) named)"
    )


def clinic_named_sql(practice: str, text: str) -> str:
    """The id of the active clinic `text` names, or null (Directory.clinic as SQL)."""
    return _named(practice, text, " and o.is_active")


def _only_clinic_on(practice: str, stride_location: str) -> str:
    """The clinic with this Stride location id, when just one has it (the demo's three share one).
    Closed clinics count: closing two of the three must not hand their visits to the third."""
    return (
        "(select case when count(*)=1 then min(o.id) end from booking_locations o "
        f"where o.practice_id={practice} and o.stride_location_id={stride_location})"
    )


def _open(office_sql: str) -> str:
    """The office found, unless it is closed: then nobody's but the all-offices people's."""
    return f"(select o.id from booking_locations o where o.id={office_sql} and o.is_active)"


def lead_office_sql(lead: str = "l") -> str:
    return clinic_named_sql(f"{lead}.practice_id", f"{lead}.location")


def booking_office_sql(booking: str = "a", lead: str = "l") -> str:
    """The clinic of our own booking: the one it was booked at, else (bookings from before the
    booking engine) its Stride location or the lead's clinic."""
    return _open(
        f"coalesce({booking}.booking_location_id,"
        f"{_only_clinic_on(f'{booking}.practice_id', f'{booking}.location_id')},"
        f"{lead_office_sql(lead)})"
    )


def stride_visit_office_sql(visit: str = "sa") -> str:
    """The clinic of a visit in Stride's export: the one Stride's location name names, else the clinic
    our own booking of it was made at, else the only clinic with its Stride location id. Closed
    clinics are looked at too, so a visit at one is never taken for its neighbour's."""
    practice = f"{visit}.practice_id"
    return _open(
        f"coalesce({_named(practice, f'{visit}.location_name', '')},"
        "(select ours.booking_location_id from appointments ours join booking_locations o "
        f"on o.id=ours.booking_location_id where ours.practice_id={practice} "
        f"and ours.stride_appointment_id={visit}.stride_id "
        f"and o.stride_location_id={visit}.location_id order by ours.id desc limit 1),"
        f"{_only_clinic_on(practice, f'{visit}.location_id')})"
    )


_NONE = "'{}'::bigint[]"


def _gender(sql: str) -> str:
    return (f"case when {sql} ~ '{FEMALE_SQL_PATTERN}' and {sql} !~ '{MALE_SQL_PATTERN}' then 'female' "
            f"when {sql} ~ '{MALE_SQL_PATTERN}' and {sql} !~ '{FEMALE_SQL_PATTERN}' then 'male' end")


def services_named_sql(practice: str, text: str, *, partial: bool = True) -> str:
    """The ids (bigint[]) of the active services `text` names, {} when it names none
    (Directory.access_services as SQL). `partial` off for a Stride appointment type: only its whole
    name counts, because one general type ("Physical Therapy Initial Evaluation") may cover several
    of our services."""
    wanted = "w.wanted"
    # What is left to look for other services in, when a part of the case is pelvic.
    rest = (f"case when v.wanted ~ '{PELVIC_SQL_PATTERN}' then (select string_agg(part,' ') "
            f"from regexp_split_to_table(lower({text}),'{SEPARATORS_SQL_PATTERN}') part "
            f"where part !~ '{PELVIC_SQL_PATTERN}') else v.wanted end")
    vague = ",".join(f"'{word}'" for word in VAGUE_WORDS)
    contained = ("exists(select 1 from unnest(s.phrases) phrase where phrase<>'' "
                 "and strpos(' '||w.rest||' ',' '||phrase||' ')>0)") if partial else "false"
    shortened = "w.meaningful and strpos(' '||s.letters,' '||w.rest)>0" if partial else "false"
    return (
        # The services once per query, not once per lead: nothing in here may depend on the lead.
        "array(with s as materialized (select ct.id,ct.practice_id,"
        f"{_spaced('ct.name')} as name,{_letters('ct.name')} as letters,"
        f"array(select {_spaced('called')} from unnest(ct.aliases||ct.name) called) as names,"
        f"array(select {_letters('called')} from unnest(ct.aliases||ct.name) called) as phrases,"
        # A service is pelvic by its name or by any of its aliases.
        "exists(select 1 from unnest(ct.aliases||ct.name) called "
        f"where called ~* '{PELVIC_SQL_PATTERN}') as pelvic,{_gender('lower(ct.name)')} as gender "
        "from case_types ct where ct.is_active) "
        "select fit.id from (select s.id,s.pelvic,w.pelvic as asks_pelvic,w.gender,m.*,"
        "bool_or(m.exact) over () as any_exact,bool_or(m.contained) over () as any_contained,"
        "count(*) filter (where m.shortened) over () as n_shortened "
        "from (select r.*,exists(select 1 from unnest(string_to_array(r.rest,' ')) word where length(word)>=4 "
        f"and not exists(select 1 from unnest(array[{vague}]) vague where starts_with(vague,word))) as meaningful "
        f"from (select v.wanted,v.wanted ~ '{PELVIC_SQL_PATTERN}' as pelvic,{_gender('v.wanted')} as gender,"
        f"coalesce({_letters(rest)},'') as rest "
        f"from (select {_spaced(text)} as wanted offset 0) v offset 0) r offset 0) w "
        f"join s on s.practice_id={practice} and {wanted}<>'' cross join lateral (select "
        f"{wanted}=any(s.names) as exact,"
        "w.pelvic and s.pelvic and coalesce(w.gender=s.gender,true) as pelvic_fit,"
        f"{contained} as contained,{shortened} as shortened offset 0) m) fit "
        "where case when fit.any_exact then "
        "case when fit.asks_pelvic and fit.gender is null then fit.pelvic else fit.exact end "
        # A shortened name counts only when it can mean one service.
        "else fit.pelvic_fit or fit.contained "
        "or (fit.shortened and not fit.any_contained and fit.n_shortened=1) end)"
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
        services_named_sql(f"{visit}.practice_id", case_title),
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
        """May they work on a case that names these services (Directory.access_services)?"""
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
    try:
        lead_id = UUID(str(lead_id))
    except ValueError:
        return False
    return conn.execute(
        "select 1 from leads l where l.id=%s and " + scope.leads("l")
        + (" for update" if lock else ""), (lead_id,)
    ).fetchone() is not None
