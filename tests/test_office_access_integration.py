"""Offices must not see each other's patients: every dashboard route, on a real Postgres.

`tests/office_world.py` builds the same rows at Laguna Niguel (LN), Dana Point (DP), Mission Viejo (MV)
and at no office (NO), each with its own mark in every text. Needs TEST_DATABASE_URL (local).
"""

import json
import random
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from office_world import (  # noqa: F401 (fixtures)
    CASES,
    MARKS,
    OFFICES,
    _office_template,
    _service_template,
    marks_in,
    service_world,
    world,
)

from rpt_agent.access_rules import ACCESS_RULES, ADMIN, SERVICE
from rpt_agent.access_rules import OFFICES as OFFICE_RULE
from rpt_agent.agent import service as agent_service
from rpt_agent.routes import dashboard, dashboard_calendar, sms_agent_test
from rpt_agent.services.clinic_directory import load_directory
from rpt_agent.services.staff_access import (
    FULL_ACCESS,
    AccessScope,
    can_see_lead,
    clinic_named_sql,
    services_named_sql,
)

pytestmark = pytest.mark.integration

PEOPLE = {"one": (("DP",), {"DP"}), "two": (("DP", "LN"), {"DP", "LN"}), "all": (("ALL",), set(OFFICES))}
D = "/api/v1/dashboard/"
TODAY = datetime.now(UTC).date() - timedelta(days=1)  # a day of margin for the clinic's own zone
CALENDAR = {"start": TODAY.isoformat(), "end": (TODAY + timedelta(days=20)).isoformat()}


# --- lists: one request, only the person's offices in the answer --------------------------------

LISTS = {
    "snapshot": {}, "lead-list": {}, "lead-list?q=mark": {}, "lead-list?stage=booked": {},
    "lead-list?source=stride": {}, "lead-board": {}, "lead-board?stage=attention&limit=100": {},
    "appointment-calendar": CALENDAR, "appointment-approvals": {}, "sms-agent-test/live/leads": {},
}


@pytest.mark.parametrize("who", PEOPLE)
@pytest.mark.parametrize("path", LISTS)
def test_lists_show_exactly_the_persons_offices(world, path, who):  # noqa: F811
    offices, expected = PEOPLE[who]
    response = world.call(world.who(*offices), "GET", path, params=LISTS[path] or None)
    assert response.status_code == 200, response.text
    assert marks_in(response.text) == expected


@pytest.mark.parametrize("who", PEOPLE)
def test_totals_count_only_the_persons_offices(world, who):  # noqa: F811
    offices, expected = PEOPLE[who]
    headers, n = world.who(*offices), len(expected)
    page = world.call(headers, "GET", "lead-list").json()
    assert page["sources"] == {"all": 4 * n, "sheet": 3 * n, "stride": n} and page["overall"] == 4 * n
    assert world.call(headers, "GET", "lead-list?q=active").json()["overall"] == 4 * n
    columns = world.call(headers, "GET", "lead-board").json()["columns"]
    assert {name: column["total"] for name, column in columns.items()} == {
        "new": 0, "cadence": n, "attention": n, "booked": n, "closed": 0}
    snapshot = world.call(headers, "GET", "snapshot").json()
    metrics = snapshot["metrics"]
    assert (metrics["total_leads"], metrics["messages_sent"], metrics["calls_logged"],
            metrics["stride_appointments"], metrics["review_queue"]) == (3 * n, n, n, n, n)
    names = {OFFICES[key] or "somewhere else" for key in expected}
    assert set(snapshot["counts_by_location"]) == set(snapshot["metrics_by_location"]) == names
    assert sum(day["count"] for day in snapshot["created_by_day"]) == 3 * n
    assert len(snapshot["owners"]) == n and snapshot["system"]["unknown_events"] == n
    assert len(snapshot["appointments"]) == 2 * n
    # Queues over every office together are only for people who see every office.
    assert (snapshot["system"]["provider_queue"] is None) == (who != "all")
    calendar = world.call(headers, "GET", "appointment-calendar", params=CALENDAR).json()
    assert {slot["location"] for slot in calendar["open_slots"]} == names - {"somewhere else"}
    assert {p["location"] for p in calendar["practitioners"] if p["role"]} <= names
    assert world.call(headers, "GET", "appointment-approvals").json()["count"] == n


def test_a_text_whose_lead_is_gone_counts_only_for_all_offices(world):  # noqa: F811
    world.db.execute("insert into sms_messages(lead_id,direction,body,occurred_at) "
                     "values(null,'outbound','old',now())")
    sent = {who: world.call(world.who(*offices), "GET", "snapshot").json()["metrics"]["messages_sent"]
            for who, (offices, _) in PEOPLE.items()}
    assert sent == {"one": 1, "two": 2, "all": 5}


@pytest.mark.parametrize("who", PEOPLE)
def test_clinics_and_test_chat_options_list_only_their_offices(world, who):  # noqa: F811
    offices, expected = PEOPLE[who]
    names = {OFFICES[key] for key in expected} - {None}
    clinics = world.call(world.who(*offices), "GET", "clinics").json()["clinics"]
    assert {clinic["name"] for clinic in clinics} == names
    assert set(world.call(world.who(*offices), "GET", "sms-agent-test/options").json()["clinics"]) == names


def test_a_person_without_offices_sees_nothing(world):  # noqa: F811
    headers = world.who()
    for path, params in LISTS.items():
        response = world.call(headers, "GET", path, params=params or None)
        assert response.status_code == 200 and marks_in(response.text) == set(), path
    assert world.call(headers, "GET", f"leads/{world.ids['DP'].lead}").status_code == 404


# --- one record: refused exactly like a record that does not exist ------------------------------

@pytest.fixture
def providers(monkeypatch):
    """No provider is called; what would have been is kept."""
    calls = SimpleNamespace(texts=[], bookings=[], assistant=[], sandbox=[])

    class Twilio:
        def send_sms(self, trace, phone, body):
            calls.texts.append(phone)
            return f"SM{uuid4().hex}"

    def book(trace, **kwargs):
        calls.bookings.append(kwargs["lead_id"])
        return "BOOKED: done"

    async def model(settings, messages, contexts, current_path):
        calls.assistant.append(contexts)
        return json.dumps(contexts, default=str)[:3000]

    async def stream(settings, messages, contexts, current_path):
        yield await model(settings, messages, contexts, current_path)

    class Agent:
        SandboxSetup, Turn = (sms_agent_test._agent().SandboxSetup, sms_agent_test._agent().Turn)

        @staticmethod
        def reply_sandbox(**kwargs):
            calls.sandbox.append(kwargs["scope"])
            return SimpleNamespace(texts=["ok"], actions=[], no_reply=False, error=None)

    monkeypatch.setattr(dashboard, "TwilioService", Twilio)
    monkeypatch.setattr(dashboard_calendar.slot_booking, "book_slot", book)
    monkeypatch.setattr(agent_service, "_invoke_agent", model)
    monkeypatch.setattr(agent_service, "_stream_agent", stream)
    monkeypatch.setattr(sms_agent_test, "_agent", lambda: Agent)
    return calls


def _ask(o):
    return {"messages": [{"role": "user", "content": "Summarise this patient"}], "lead_ids": [str(o.lead)]}


def _later():
    return (datetime.now(UTC) + timedelta(days=9)).isoformat()


# (method, route) -> (path, request, statuses that mean "allowed", statuses that mean "no such record")
RECORDS = {
    ("GET", "leads/{lead_id}"): lambda o: (f"leads/{o.lead}", {}, {200}, {404}),
    ("GET", "stride-patients/{stride_id}"): lambda o: (f"stride-patients/{o.stride}", {}, {200}, {404}),
    ("GET", "review/{lead_id}"): lambda o: (f"review/{o.review}", {}, {200}, {404}),
    ("GET", "appointment-slots"): lambda o: (
        "appointment-slots", {"params": {"lead_id": str(o.lead), "start": CALENDAR["start"]}}, {200, 409}, {404}),
    ("GET", "sms-agent-test/live/leads/{lead_id}/chat"): lambda o: (
        f"sms-agent-test/live/leads/{o.lead}/chat", {}, {200}, {404}),
    ("POST", "assistant"): lambda o: ("assistant", {"json": _ask(o)}, {200}, {404}),
    ("POST", "assistant/stream"): lambda o: ("assistant/stream", {"json": _ask(o)}, {200}, {404}),
    ("POST", "leads/{lead_id}/cadence"): lambda o: (
        f"leads/{o.lead}/cadence", {"json": {"action": "pause"}}, {200}, {404}),
    ("POST", "leads/{lead_id}/contact-rules"): lambda o: (
        f"leads/{o.lead}/contact-rules", {"json": {"call_opt_out": True}}, {200}, {404}),
    ("POST", "leads/{lead_id}/stage"): lambda o: (
        f"leads/{o.lead}/stage", {"json": {"stage": "closed"}}, {200}, {404}),
    ("POST", "leads/{lead_id}/sms"): lambda o: (
        f"leads/{o.lead}/sms", {"json": {"body": "hello", "idempotency_key": f"key-{o.lead}"}}, {200}, {404}),
    ("PATCH", "leads/{lead_id}/outreach-events/{event_id}"): lambda o: (
        f"leads/{o.lead}/outreach-events/{o.event}", {"json": {"scheduled_for": _later()}}, {200}, {409}),
    ("POST", "review/{lead_id}/resolve"): lambda o: (
        f"review/{o.review}/resolve", {"json": {"choice": "front_desk"}}, {200}, {404}),
    ("POST", "appointments"): lambda o: (
        "appointments", {"json": {"lead_id": str(o.lead), "slot_id": getattr(o, "slot", 999_999)}}, {201}, {404}),
    ("POST", "sms-agent-test/live/leads/{lead_id}/texts"): lambda o: (
        f"sms-agent-test/live/leads/{o.lead}/texts", {"json": {"text": "hi there"}}, {200}, {404}),
}
WATCHED = ("leads", "outreach_events", "lead_reviews", "sms_messages", "dashboard_sms_requests",
           "suppressed_numbers", "appointments", "dashboard_audit_log", "lead_status_history",
           "sms_agent_jobs", "sheet_sync_outbox")


def _state(db) -> dict:
    tables = [t for t in WATCHED if db.execute("select to_regclass(%s) as t", (t,)).fetchone()["t"]]
    return {t: db.execute(f"select md5(coalesce(string_agg(x::text,'|' order by x::text),'')) as h "
                          f"from {t} x").fetchone()["h"] for t in tables}


def _check_records(world, providers, route, headers, groups, mine):  # noqa: F811
    missing = SimpleNamespace(lead=uuid4(), review=uuid4(), stride=999_999, event=999_999, slot=999_999)
    path, request, _, _ = RECORDS[route](missing)
    nothing_there = world.call(headers, route[0], path, **request)

    # Others first: nothing about them may change or be sent.
    before = _state(world.db)
    for key in sorted(set(groups) - mine):
        path, request, _, absent = RECORDS[route](world.ids[key])
        response = world.call(headers, route[0], path, **request)
        assert response.status_code in absent, (key, response.text)
        assert (response.status_code, response.json()) == (nothing_there.status_code, nothing_there.json())
    if not route[1].startswith("assistant"):  # its log line holds only the ids that were asked for
        assert _state(world.db) == before
    assert not providers.texts and not providers.bookings and not providers.assistant

    for key in sorted(mine):
        path, request, allowed, _ = RECORDS[route](world.ids[key])
        response = world.call(headers, route[0], path, **request)
        if route[1] == "appointments" and key in {"NO", "UN", "EM"}:
            allowed = {201, 409}  # no open time at "no office"; an unknown case books the default service
        assert response.status_code in allowed, (key, response.text)
        assert marks_in(response.text) <= {key}


@pytest.mark.parametrize("who", PEOPLE)
@pytest.mark.parametrize("route", RECORDS, ids=lambda route: " ".join(route))
def test_a_record_opens_only_for_its_office(world, providers, route, who):  # noqa: F811
    offices, mine = PEOPLE[who]
    _check_records(world, providers, route, world.who(*offices), OFFICES, mine)


# --- services: two people at one office ------------------------------------------------------------

EVERYONE = {"UN", "EM"}  # an unknown or empty case: a patient nobody may miss
SPECIALISTS = {"therapy": (["PT"], {"PT"} | EVERYONE),
               "pelvic": (["PF", "PM"], {"PF", "PM", "PX"} | EVERYONE),
               "female": (["PF"], {"PF", "PX"} | EVERYONE),
               "every service": (None, set(CASES))}


@pytest.mark.parametrize("who", SPECIALISTS)
@pytest.mark.parametrize("path", LISTS)
def test_lists_show_exactly_the_persons_services(service_world, path, who):  # noqa: F811
    services, expected = SPECIALISTS[who]
    response = service_world.call(service_world.who("DP", services=services), "GET", path,
                                  params=LISTS[path] or None)
    assert response.status_code == 200 and marks_in(response.text) == expected, response.text


@pytest.mark.parametrize("who", SPECIALISTS)
@pytest.mark.parametrize("route", RECORDS, ids=lambda route: " ".join(route))
def test_a_record_opens_only_for_its_service(service_world, providers, route, who):  # noqa: F811
    services, mine = SPECIALISTS[who]
    _check_records(service_world, providers, route, service_world.who("DP", services=services), CASES, mine)


@pytest.mark.parametrize("who", SPECIALISTS)
def test_totals_count_only_the_persons_services(service_world, who):  # noqa: F811
    services, expected = SPECIALISTS[who]
    headers, n = service_world.who("DP", services=services), len(expected)
    assert service_world.call(headers, "GET", "lead-list").json()["sources"] == {
        "all": 4 * n, "sheet": 3 * n, "stride": n}
    snapshot = service_world.call(headers, "GET", "snapshot").json()
    assert (snapshot["metrics"]["total_leads"], snapshot["metrics"]["messages_sent"]) == (3 * n, n)
    assert sum(day["count"] for day in snapshot["created_by_day"]) == 3 * n
    names = {CASES[key] for key in services or CASES} & set(service_world.ids["services"])
    options = service_world.call(headers, "GET", "sms-agent-test/options").json()
    clinics = service_world.call(headers, "GET", "clinics").json()
    assert set(options["services"]) == {s["name"] for s in clinics["services"]} == names
    assert {s["name"] for c in clinics["clinics"] for s in c["services"]} == names


def test_open_times_are_those_of_therapists_who_do_the_service(service_world):  # noqa: F811
    def therapists(services):
        body = service_world.call(service_world.who("DP", services=services), "GET", "appointment-calendar",
                                  params=CALENDAR).json()
        return {slot["practitioner_name"] for slot in body["open_slots"]}

    assert therapists(["PT"]) == {"Joe Smith"} and therapists(["PF"]) == {"Thao Nguyen"}
    assert therapists(None) == {"Joe Smith", "Thao Nguyen"}


def test_every_office_but_one_service_still_misses_no_unplaced_patient(service_world):  # noqa: F811
    """All offices, one service: a Stride patient without a visit has no service, so they are shown;
    the feeds that mix everyone are not."""
    service_world.db.execute("insert into stride_patients(practice_id,stride_id,first_name,last_name) "
                             "values(%s,790,'No','Visits')", (service_world.ids["practice"],))
    headers = service_world.who("ALL", services=["PT"])
    page = service_world.call(headers, "GET", "lead-list")
    assert "Visits" in page.text and marks_in(page.text) == {"PT"} | EVERYONE
    assert service_world.call(headers, "GET", "stride-patients/790").status_code == 200
    assert service_world.call(headers, "GET", "stride-sync").status_code == 403
    assert service_world.call(service_world.who("DP"), "GET", "stride-patients/790").status_code == 404


def test_nobody_adds_or_moves_a_lead_into_a_service_they_do_not_have(service_world):  # noqa: F811
    headers = service_world.who("DP", services=["PT"])
    for n, (case, status) in enumerate([(CASES["PF"], 422), ("Pelvic", 422), (CASES["PT"], 201), ("knee", 201)]):
        lead = {**_new_lead("Dana Point", key=f"service-lead-{n}", phone=f"555-777-010{n}"), "lead_type": case}
        assert service_world.call(headers, "POST", "leads", json=lead).status_code == status, case
    review = service_world.ids["PT"].review
    for case, status in ((CASES["PF"], 403), ("pelvic floor", 403), ("knee", 200)):
        service_world.db.execute(
            "update lead_reviews set code='case_changed',details=%s where lead_id=%s",
            (json.dumps({"old_value": "x", "new_value": case, "new_raw": case}), review))
        response = service_world.call(headers, "POST", f"review/{review}/resolve",
                                      json={"choice": "use_new_value"})
        assert response.status_code == status, response.text


def test_a_lead_without_a_case_is_not_booked_into_another_service(service_world, providers):  # noqa: F811
    """Its booking would be the practice's default service, physical therapy."""
    lead = {"lead_id": str(service_world.ids["EM"].lead)}
    slots = {**lead, "start": CALENDAR["start"]}
    pelvic, therapy = (service_world.who("DP", services=s) for s in (["PF", "PM"], ["PT"]))
    assert "not one of your services" in service_world.call(
        pelvic, "GET", "appointment-slots", params=slots).json()["detail"]
    slot = {"slot_id": service_world.ids["PF"].slot}
    assert service_world.call(pelvic, "POST", "appointments", json={**lead, **slot}).status_code == 409
    # A pelvic therapist's open time is not a physical therapy person's to give.
    assert service_world.call(therapy, "POST", "appointments", json={**lead, **slot}).status_code == 409
    assert providers.bookings == []
    slot = {"slot_id": service_world.ids["PT"].slot}
    assert service_world.call(therapy, "POST", "appointments", json={**lead, **slot}).status_code == 201


def test_a_visits_service_is_its_own_then_its_patients(service_world):  # noqa: F811
    db, ids = service_world.db, service_world.ids

    def seen(services, **visit):
        db.execute("update stride_appointments set appointment_type_id=%s,appointment_type=%s,"
                   "case_stride_id=%s where stride_id=800",
                   (visit.get("type_id"), visit.get("name"), visit.get("case")))
        body = service_world.call(service_world.who("DP", services=services), "GET",
                                  "appointment-calendar", params=CALENDAR)
        return "stride:800" in body.text

    db.execute("insert into stride_cases(practice_id,stride_id,title) values(%s,50,'Pelvic pain'),"
               "(%s,51,'Physical Therapy / pelvic floor'),(%s,52,'Physical Therapy - left knee')", (ids["practice"],) * 3)
    for visit, therapy, pelvic in [
        ({"type_id": 1572, "name": "whatever"}, False, True),
        ({"type_id": 1452, "name": CASES["PF"]}, True, False),        # Stride's type id decides
        ({"name": "Pelvic follow-up"}, False, True),
        ({"name": "Follow-up", "case": 50}, False, True),
        ({"name": "Evaluation"}, True, True),                         # not our "Pelvic Health Evaluation"
        ({"name": "Physical"}, True, True),                           # a type counts by its whole name only
        ({"name": "Physical Therapy Follow-up", "case": 50}, False, True),
        ({"name": "Follow-up", "case": 51}, True, True),              # a case naming two services
        ({"name": "Follow-up", "case": 52}, True, False),
        ({}, True, True),
    ]:
        assert (seen(["PT"], **visit), seen(["PF", "PM"], **visit)) == (therapy, pelvic), visit
    # A follow-up of a pelvic lead stays with pelvic although its own words say nothing.
    db.execute("update stride_patients set lead_id=%s where stride_id=700", (ids["PF"].lead,))
    assert (seen(["PT"], name="Follow-up"), seen(["PF"], name="Follow-up")) == (False, True)


def test_a_switched_off_service_does_not_open_the_others(service_world):  # noqa: F811
    headers = service_world.who("DP", services=["PF"])
    service_world.db.execute("update case_types set name='Pelvic, renamed',is_active=false where name=%s",
                             (CASES["PF"],))
    seen = marks_in(service_world.call(headers, "GET", "lead-list").text)
    assert "PT" not in seen and "PM" not in seen and EVERYONE <= seen


CASES_WITH_A_SERVICE = ("PT", "PF", "PM")
DEMO_ALIASES = {  # as in supabase/dev/demo_rausch_services_2026-11-27.sql: "general" pelvic words on one service
    "PT": ["physical therapy", "initial evaluation", "pt evaluation", "ortho", "pt", "general pt"],
    "PM": ["physical therapy - pelvic", "pelvic", "pelvic floor", "pelvic health", "male pelvic",
           "men's pelvic health", "pelvic health male"],
    "PF": ["female pelvic", "women's pelvic health", "womens health", "pelvic health female"],
}


@pytest.fixture
def named(service_world):  # noqa: F811
    """The services under the demo's real names and aliases."""
    for key, aliases in DEMO_ALIASES.items():
        name = "Physical Therapy Evaluation" if key == "PT" else CASES[key]
        service_world.db.execute("update case_types set name=%s,aliases=%s where name=%s",
                                 (name, aliases, CASES[key]))
    return service_world


@pytest.mark.parametrize("case,sees", [
    # Pelvic without a gender: whoever has either pelvic service, wherever the alias sits.
    *[(case, {"PF", "PM"}) for case in ("Physical Therapy - Pelvic", "pelvic", "Pelvic Floor", "pelvic health",
                                        "Pelvic PT", "pelvic evaluation", "Pelvic health evaluation")],
    *[(case, {"PF"}) for case in ("female pelvic", "Women's pelvic health", "womens health", "pelvic for women")],
    *[(case, {"PM"}) for case in ("male pelvic", "Pelvic Health Male", "mens pelvic floor")],
    *[(case, {"PT"}) for case in ("PT", "ortho", "Physical Therapy", "physical therapy eval", "Physical")],
    # A whole name or alias among other words, and pasted spaces.
    *[(case, {"PT"}) for case in ("Physical Therapy - left knee", "Physical Therapy evaluation", "PT eval",
                                  "aquatic PT", "Physical\u00a0Therapy", "\u3000Physical\vTherapy ")],
    ("womens health referral", {"PF"}),
    # Two services: whoever has either. One pelvic service written with PT words stays pelvic.
    *[(case, {"PT", "PF", "PM"}) for case in ("Physical Therapy / Pelvic Health", "PT and pelvic floor", "pelvic, PT",
                                              "PT & pelvic", "pelvic floor + ortho", "PT\npelvic floor")],
    ("PT and female pelvic", {"PT", "PF"}), ("womens health and PT", {"PT", "PF"}),
    *[(case, {"PF", "PM"}) for case in ("physical therapy  - pelvic", "Pelvic floor physical therapy",
                                        "Physical Therapy - Pelvic / left hip")],
    # No service really named: everybody at the office, or nobody would look after the patient.
    *[(case, {"PT", "PF", "PM"}) for case in ("-", ".", "health", "Evaluation", "eval", "therapy", "e", "n/a", "tbd",
                                              "male", "female", "knee", "new patient", "hip / pelvis")],
])
def test_who_sees_which_case(named, case, sees):
    lead = named.ids["PT"].lead
    named.db.execute("update leads set lead_type=%s where id=%s", (case, lead))
    for key in CASES_WITH_A_SERVICE:
        status = named.call(named.who("DP", services=[key]), "GET", f"leads/{lead}").status_code
        assert status == (200 if key in sees else 404), key


CASE_TEXTS = ["-", ".", "health", "eval", "PT", "Physical Therapy - Pelvic", "pelvic pt", "physical therapy eval",
              "physical", "massage", "women's pelvic health", "womens health", "mens", "-- /", "therapy evaluation",
              None, "", " ", "Physical Therapy", " physical therapy ", "Therapy", "Ortho", "ORTHO", "knee", "pelvic",
              "Pelvic floor", "pelvis", "female pelvic", "male pelvic floor", "pelvic for women", "Pelvic male female",
              "Pelvic Health Evaluation", "pelvic health evaluation - female", "evaluation", "Male", "50%", "a_b", "e",
              "PT and pelvic floor", "Physical Therapy / Pelvic Health", "PT\npelvic", "PT eval", "sand/pelvic",
              "Physical\u00a0Therapy", "\u3000pelvic\vfloor\u3000", "physical  therapy  -  pelvic", "womens\u2003health"]


def _case_seen_by(world, case):  # noqa: F811
    lead = world.ids["PT"].lead
    world.db.execute("update leads set lead_type=%s where id=%s", (case, lead))
    return {key for key in CASES_WITH_A_SERVICE
            if world.call(world.who("DP", services=[key]), "GET", f"leads/{lead}").status_code == 200}


def test_a_shortened_name_counts_only_when_it_fits_one_service(service_world):  # noqa: F811
    db, everyone = service_world.db, set(CASES_WITH_A_SERVICE)
    db.execute("update case_types set name='Sports Rehab Knee',aliases='{}' where name=%s", (CASES["PT"],))
    assert _case_seen_by(service_world, "sports rehab") == {"PT"}
    db.execute("update case_types set name='Sports Rehab Hip',aliases='{}' where name=%s", (CASES["PM"],))
    assert _case_seen_by(service_world, "sports rehab") == everyone
    _same_services(service_world)


def test_a_service_is_pelvic_by_an_alias_alone(service_world):  # noqa: F811
    service_world.db.execute("update case_types set name='Specialist Care',aliases=array['pelvic floor'] where name=%s",
                             (CASES["PM"],))
    assert _case_seen_by(service_world, "pelvic pain") == {"PF", "PM"}
    assert _case_seen_by(service_world, "male pelvic pain") == {"PM"}
    assert _case_seen_by(service_world, "Specialist Care") == {"PM"}
    _same_services(service_world)


def test_the_sql_services_of_a_case_are_the_directorys_with_the_demos_names(named):
    _same_services(named)


@pytest.mark.parametrize("pelvic_active", [True, False])
def test_the_sql_services_of_a_case_are_the_directorys(service_world, pelvic_active):  # noqa: F811
    db = service_world.db
    db.execute("update case_types set aliases=array['Ortho','Sports Rehab'] where name='Physical Therapy'")
    db.execute("update case_types set is_active=%s where name=%s", (pelvic_active, CASES["PM"]))
    _same_services(service_world)


SPACES = " \t\n\v\f\r\x1c\x1f\x85\u00a0\u1680\u2003\u2028\u202f\u3000"
WORDS = ["PT", "pt", "Physical", "Therapy", "Physical Therapy", "physical therapy - pelvic", "Pelvic", "pelvic floor",
         "pelvis", "Health", "evaluation", "Initial Evaluation", "ortho", "female", "Male", "women's", "womens health",
         "mens", "knee", "Dana Point", "Mission", "Viejo", "Laguna Niguel", "office", "massage", "e", "50%", "a_b"]
JOINS = ["/", " / ", "\\", "|", ", ", ";", " & ", "+", " and ", " OR ", " plus ", " with ", " - ", " \u2013 ", "-", "(", ")",
         "and", "\n", *SPACES, *(space * 2 for space in SPACES)]


def _generated(count):
    pick = random.Random(20261224)  # the same texts on every run
    for _ in range(count):
        words = [pick.choice(WORDS) for _ in range(pick.randint(1, 4))]
        text = "".join(pick.choice([" ", *JOINS]) + word for word in words) + pick.choice(["", *JOINS])
        yield text if pick.random() < 0.5 else text.strip()


def _same_services(world):  # noqa: F811
    db, practice = world.db, world.ids["practice"]
    directory = load_directory(db, practice)
    rows = db.execute("select x.t," + services_named_sql("x.p", "x.t") + " as ids "
                      "from (select %s::bigint as p,unnest(%s::text[]) as t) x",
                      (practice, [*CASE_TEXTS, *_generated(4000)])).fetchall()
    assert len(rows) > 4000
    for row in rows:
        assert sorted(row["ids"]) == directory.access_services(row["t"]), repr(row["t"])


def _case_for_the_rest(world):  # noqa: F811
    """The OFFICES routes that are neither a list nor a record: tested by name below."""
    return {("GET", "clinics"), ("POST", "leads"), ("GET", "sms-agent-test/options"),
            ("POST", "sms-agent-test/reply")}


def test_every_office_route_is_tested_here():
    lists = {("GET", path.split("?")[0]) for path in LISTS}
    tested = lists | set(RECORDS) | _case_for_the_rest(None)
    declared = {(method, path.removeprefix(D)) for (method, path), rule in ACCESS_RULES.items()
                if rule == OFFICE_RULE}
    assert tested == declared


@pytest.mark.parametrize("key", sorted(k for k, rule in ACCESS_RULES.items() if rule == ADMIN))
def test_admin_routes_change_nothing_for_staff(world, key):  # noqa: F811
    before = _state(world.db)
    path = key[1].replace("{lead_id}", str(world.ids["DP"].lead))
    for name in ("staff_id", "version_id", "step_id", "template_id"):
        path = path.replace("{" + name + "}", "1")
    response = world.client.request(key[0], path, headers=world.who("DP"), json={})
    assert response.status_code == 403 and _state(world.db) == before


# --- moving and booking into another office ------------------------------------------------------

def _new_lead(location, key="new-lead-0001", phone="555-777-0001"):
    return {"idempotency_key": key, "first_name": "New", "last_name": "Person", "phone": phone,
            "date_of_birth": "1990-01-01", "lead_type": "Physical Therapy", "location": location,
            "contact_consent": True}


def test_staff_add_leads_only_at_their_offices(world):  # noqa: F811
    headers = world.who("DP")
    count = "select count(*) as n from leads"
    before = world.db.execute(count).fetchone()["n"]
    for location in ("Mission Viejo", "mission viejo office", "Nowhere"):
        assert world.call(headers, "POST", "leads", json=_new_lead(location)).status_code == 422
    assert world.db.execute(count).fetchone()["n"] == before
    created = world.call(headers, "POST", "leads", json=_new_lead("dana point"))
    assert created.status_code == 201 and created.json()["location"] == "Dana Point"
    # The same request ID from another office does not read the lead back.
    other = world.call(world.who("MV"), "POST", "leads", json=_new_lead("Mission Viejo"))
    assert other.status_code == 409 and "Person" not in other.text


def test_a_shared_phone_number_does_not_name_another_offices_patient(world):  # noqa: F811
    phone = world.db.execute("select phone_e164 from leads where id=%s", (world.ids["MV"].lead,)
                             ).fetchone()["phone_e164"]
    limited = world.call(world.who("DP"), "POST", "leads", json=_new_lead("Dana Point", phone=phone))
    assert limited.status_code == 201 and "warning" not in limited.json()
    assert marks_in(limited.text) == set()
    # The number is still taken over: one patient is never called for two leads.
    assert world.db.execute("select cadence_state from leads where id=%s", (world.ids["MV"].lead,)
                            ).fetchone()["cadence_state"] == "terminated"
    everyone = world.call(world.who("ALL"), "POST", "leads",
                          json=_new_lead("Dana Point", key="new-lead-0002", phone=phone))
    assert MARKS["MV"] in everyone.json()["warning"]


@pytest.mark.parametrize("choice", ["use_new_value", "use_new_value_restart"])
def test_a_review_cannot_move_a_lead_to_an_office_they_cannot_see(world, choice):  # noqa: F811
    lead = world.ids["DP"].review

    def ask(new):
        world.db.execute("update lead_reviews set code='location_changed',details=%s where lead_id=%s",
                         (json.dumps({"old_value": "Dana Point", "new_value": new, "new_raw": new}), lead))

    before = "select location,needs_review from leads where id=%s"
    for new in ("Mission Viejo", "nowhere at all"):
        ask(new)
        response = world.call(world.who("DP", "LN"), "POST", f"review/{lead}/resolve", json={"choice": choice})
        assert response.status_code == 403, response.text
        assert world.db.execute(before, (lead,)).fetchone() == {"location": "Dana Point", "needs_review": True}
    ask("Laguna Niguel")
    response = world.call(world.who("DP", "LN"), "POST", f"review/{lead}/resolve", json={"choice": choice})
    assert response.status_code == 200, response.text
    assert world.db.execute(before, (lead,)).fetchone()["location"] == "Laguna Niguel"
    # Moved out of Dana Point: a Dana Point person cannot open it any more, at once.
    assert world.call(world.who("DP"), "GET", f"leads/{lead}").status_code == 404


def test_staff_cannot_book_an_open_time_of_another_office(world, providers):  # noqa: F811
    dp, mv = world.ids["DP"], world.ids["MV"]
    body = {"lead_id": str(dp.lead), "slot_id": mv.slot}
    refused = world.call(world.who("DP"), "POST", "appointments", json=body)
    unknown = world.call(world.who("DP"), "POST", "appointments", json={**body, "slot_id": 999_999})
    assert refused.status_code == 409 and refused.json() == unknown.json()
    assert providers.bookings == []
    assert world.call(world.who("ALL"), "POST", "appointments", json=body).status_code == 201


def test_a_text_request_id_never_reads_another_leads_result(world, providers):  # noqa: F811
    body = {"body": "hello", "idempotency_key": "shared-key-1"}
    assert world.call(world.who("MV"), "POST", f"leads/{world.ids['MV'].lead}/sms", json=body).status_code == 200
    response = world.call(world.who("DP"), "POST", f"leads/{world.ids['DP'].lead}/sms", json=body)
    assert response.status_code == 409 and "SM" not in response.text
    assert len(providers.texts) == 1


# --- visits: the visit's office, not the lead's ---------------------------------------------------

def test_a_visit_belongs_to_the_clinic_it_is_at(world):  # noqa: F811
    """A Laguna Niguel lead booked at Dana Point: Dana Point sees the visit on its calendar but has no
    way into the lead; Laguna Niguel still sees the booking on its own lead."""
    ln, dp = world.ids["LN"], world.ids["DP"]
    world.db.execute("update appointments set booking_location_id=%s where id=%s",
                     (dp.office_id, ln.booking))
    seen = world.call(world.who("DP"), "GET", "appointment-calendar", params=CALENDAR).json()["appointments"]
    (visit,) = [v for v in seen if MARKS["LN"] in v["full_name"]]
    assert (visit["location"], visit["lead_id"], visit["call_log_id"], visit["lead_source"]) == (
        "Dana Point", None, None, None)
    assert world.call(world.who("DP"), "GET", f"leads/{ln.booked}").status_code == 404
    theirs = world.call(world.who("LN"), "GET", "appointment-calendar", params=CALENDAR)
    assert all(v["id"] != visit["id"] for v in theirs.json()["appointments"])
    assert world.call(world.who("LN"), "GET", f"leads/{ln.booked}").json()["booking"]["location"] == "Dana Point"
    tab = world.call(world.who("LN"), "GET", "appointment-calendar", params={**CALENDAR, "lead_id": str(ln.booked)}).json()
    assert [(v["id"], v["location"]) for v in tab["appointments"]] == [(visit["id"], "Dana Point")]
    assert {slot["location"] for slot in tab["open_slots"]} == {"Laguna Niguel"}


def test_a_lead_you_may_open_shows_all_its_visits_the_calendar_only_yours(service_world):  # noqa: F811
    """Owner, 2026-12-24: the front desk must not book a patient twice, so an open lead's page also
    shows its visit for a service the person does not have. The calendar still hides it."""
    lead, services = service_world.ids["PT"], service_world.ids["services"]
    service_world.db.execute("update appointments set case_type_id=%s where id=%s",
                             (services[CASES["PF"]], lead.booking))

    def on_calendar(headers):
        body = service_world.call(headers, "GET", "appointment-calendar", params=CALENDAR).json()
        return any(MARKS["PT"] in v["full_name"] and v["id"] == f"booking:{lead.booking}" for v in body["appointments"])

    therapy, pelvic = (service_world.who("DP", services=[key]) for key in ("PT", "PF"))
    page = service_world.call(therapy, "GET", f"leads/{lead.booked}")
    assert page.status_code == 200 and page.json()["booking"]["case_title"] == CASES["PF"], page.text
    assert [visit["id"] for visit in page.json()["appointments"]] == [lead.booking]
    assert not on_calendar(therapy) and on_calendar(pelvic)
    # The lead's Appointments tab is the calendar asked for one lead: all its visits, still only their open times.
    asked = {**CALENDAR, "lead_id": str(lead.booked)}
    tab = service_world.call(therapy, "GET", "appointment-calendar", params=asked).json()
    assert [v["id"] for v in tab["appointments"]] == [f"booking:{lead.booking}"]
    assert {slot["practitioner_name"] for slot in tab["open_slots"]} == {"Joe Smith"}
    assert service_world.call(pelvic, "GET", "appointment-calendar", params=asked).json()["appointments"] == []
    assert service_world.call(pelvic, "GET", f"leads/{lead.booked}").status_code == 404


def test_a_calendar_asked_for_another_offices_lead_is_empty(world):  # noqa: F811
    params = {**CALENDAR, "lead_id": str(world.ids["MV"].booked)}
    body = world.call(world.who("DP"), "GET", "appointment-calendar", params=params).json()
    assert body["appointments"] == []
    assert len(world.call(world.who("ALL"), "GET", "appointment-calendar", params=params).json()["appointments"]) == 1


def test_a_stride_visit_is_where_its_location_name_says_then_its_id(world):  # noqa: F811
    """Production's clinics have a Stride location each, so a name we do not know is no problem."""
    for key, stride_location in (("LN", 41), ("DP", 42), ("MV", 43)):
        world.db.execute("update booking_locations set stride_location_id=%s where id=%s",
                         (stride_location, world.ids[key].office_id))
    world.db.execute("update stride_appointments set location_id=43,location_name='Somewhere new' "
                     "where stride_id=801")
    body = world.call(world.who("DP"), "GET", "appointment-calendar", params=CALENDAR).text
    assert "stride:801" not in body
    assert "stride:801" in world.call(world.who("MV"), "GET", "appointment-calendar", params=CALENDAR).text
    assert world.call(world.who("DP"), "GET", "stride-patients/701").status_code == 404
    assert world.call(world.who("MV"), "GET", "stride-patients/701").status_code == 200
    world.db.execute("update stride_appointments set location_name='Rausch PT - Dana Point' where stride_id=801")
    assert world.call(world.who("DP"), "GET", "stride-patients/701").status_code == 200
    assert world.call(world.who("MV"), "GET", "stride-patients/701").status_code == 404


def test_closing_offices_does_not_hand_their_visits_to_the_last_one(world):  # noqa: F811
    """The demo's three clinics share one Stride location id."""
    db, no_office = world.db, world.ids["NO"]
    db.execute("update booking_locations set is_active=false where id=any(%s)",
               ([world.ids["LN"].office_id, world.ids["MV"].office_id],))
    # Stride's own name for the shared place says nothing about which clinic.
    db.execute("insert into stride_appointments(practice_id,stride_id,patient_stride_id,start_utc,status,"
               "location_id,location_name) select practice_id,890,stride_id,now()+interval '2 days','Unmarked',"
               "3170,'Fulton PT' from stride_patients where stride_id=703")
    db.execute("update appointments set location_id=3170,booking_location_id=null where id=%s", (no_office.booking,))
    who = world.who("DP")
    for path, params in LISTS.items():
        assert marks_in(world.call(who, "GET", path, params=params or None).text) <= {"DP"}, path
    for stride_id in (700, 702, 703):
        assert world.call(who, "GET", f"stride-patients/{stride_id}").status_code == 404
    everyone = world.call(world.who("ALL"), "GET", "appointment-calendar", params=CALENDAR).json()["appointments"]
    by_id = {visit["id"]: visit["location"] for visit in everyone}
    assert by_id["stride:890"] == "Fulton PT"  # not labelled as the last clinic either
    assert set(marks_in(json.dumps(everyone))) == set(OFFICES)


def test_a_stride_visit_at_a_closed_clinic_is_not_its_neighbours(world):  # noqa: F811
    """Its location name says the closed clinic; the Stride id now fits the open one alone."""
    db, ids = world.db, world.ids
    db.execute("update booking_locations set stride_location_id=case id when %s then 41 when %s then 42 else 43 end",
               (ids["DP"].office_id, ids["LN"].office_id))
    db.execute("update booking_locations set is_active=false where id=%s", (ids["MV"].office_id,))
    db.execute("update stride_appointments set location_id=41,location_name='Rausch PT - Mission Viejo' where stride_id=801")
    for who, sees in (("DP", False), ("MV", False), ("ALL", True)):
        body = world.call(world.who(who), "GET", "appointment-calendar", params=CALENDAR).text
        assert ("stride:801" in body) is sees, who


def test_the_location_filter_does_not_tell_of_visits_elsewhere(world):  # noqa: F811
    world.db.execute(
        "insert into stride_appointments(practice_id,stride_id,patient_stride_id,start_utc,status,"
        "location_id,location_name) values(%s,899,701,now(),'Unmarked',3170,'Rausch PT - Mission Viejo')",
        (world.ids["practice"],))
    asked = "lead-list?source=stride&location=Mission Viejo"
    assert "stride-701" in world.call(world.who("ALL"), "GET", asked).text
    assert world.call(world.who("DP"), "GET", asked).json()["rows"] == []


def test_a_visits_label_never_tells_a_hidden_leads_case(world):  # noqa: F811
    ln, dp = world.ids["LN"], world.ids["DP"]
    world.db.execute("update leads set lead_type='Secret case' where id=any(%s)", ([ln.booked, ln.lead],))
    world.db.execute("update appointments set booking_location_id=%s,case_type_id=null where id=%s",
                     (dp.office_id, ln.booking))
    world.db.execute("update stride_patients set lead_id=%s where stride_id=701", (ln.lead,))
    seen = world.call(world.who("DP"), "GET", "appointment-calendar", params=CALENDAR)
    assert MARKS["LN"] in seen.text and "stride:801" in seen.text and "Secret" not in seen.text
    assert "Secret" in world.call(world.who("ALL"), "GET", "appointment-calendar", params=CALENDAR).text


def test_can_see_lead_finds_the_row_by_its_key(world):  # noqa: F811
    asked = []

    class Conn:
        def execute(self, sql, params):
            asked.append((sql, params))
            return world.db.execute(sql, params)

    scope = AccessScope(office_ids=(world.ids["DP"].office_id,), all_services=True)
    assert can_see_lead(Conn(), scope, world.ids["DP"].lead)
    assert can_see_lead(Conn(), scope, str(world.ids["DP"].lead))
    assert not can_see_lead(Conn(), scope, world.ids["MV"].lead)
    assert not can_see_lead(Conn(), scope, "not-a-lead")
    with world.db.transaction():
        world.db.execute("set local enable_seqscan=off")
        plan = str(world.db.execute("explain " + asked[0][0], asked[0][1]).fetchall())
    assert "using leads_pkey" in plan


def test_a_stride_patient_of_two_offices_shows_each_only_its_own_visits(world):  # noqa: F811
    world.db.execute(
        "insert into stride_appointments(practice_id,stride_id,patient_stride_id,start_utc,status,"
        "location_id,location_name,clinician_name) values(%s,899,701,now()+interval '1 day','Unmarked',"
        "3170,'Rausch PT - Mission Viejo','Second Therapist')", (world.ids["practice"],))
    dp = world.call(world.who("DP"), "GET", "stride-patients/701").json()
    assert [v["location"] for v in dp["visits"]] == ["Rausch PT - Dana Point"]
    assert len(world.call(world.who("ALL"), "GET", "stride-patients/701").json()["visits"]) == 2


# --- the SMS test chat and the assistant ----------------------------------------------------------

def test_the_sandbox_gets_the_persons_offices(world, providers):  # noqa: F811
    body = {"setup": {"clinic": "Mission Viejo"}, "message": "hi"}
    assert world.call(world.who("DP"), "POST", "sms-agent-test/reply", json=body).status_code == 200
    assert providers.sandbox == [AccessScope(office_ids=(world.ids["DP"].office_id,), all_services=True)]


def test_the_sandbox_never_searches_another_offices_times(world):  # noqa: F811
    from rpt_agent.observability import WorkflowTrace
    from rpt_agent.services.sms_agent import SandboxSetup, sandbox_lead
    from rpt_agent.services.sms_agent_tools import SandboxTools

    def search(scope, clinic):
        tools = SandboxTools(
            WorkflowTrace("test", "test"), history=[], practice_id=world.ids["practice"], now_local=None,
            lead=sandbox_lead(SandboxSetup(clinic="Mission Viejo", service="Physical Therapy")), scope=scope)
        try:
            return tools.find_times(when="any", clinic=clinic).output
        except ValueError as error:
            return str(error)

    dp = AccessScope(office_ids=(world.ids["DP"].office_id,), all_services=True)
    for clinic in (None, "Mission Viejo", "mission viejo office"):
        assert search(dp, clinic).startswith("UNKNOWN_LOCATION")
    assert not search(dp, "Dana Point").startswith("UNKNOWN_LOCATION")
    assert not search(FULL_ACCESS, None).startswith("UNKNOWN_LOCATION")


def test_the_assistant_refuses_a_mix_with_another_offices_lead(world, providers):  # noqa: F811
    body = {**_ask(world.ids["DP"]),
            "lead_ids": [str(world.ids["DP"].lead), str(world.ids["MV"].lead)]}
    assert world.call(world.who("DP"), "POST", "assistant", json=body).status_code == 404
    assert providers.assistant == []


# --- one rule for a lead's office ------------------------------------------------------------------

LOCATIONS = [
    None, "", "   ", "Dana Point", "dana point", "  DANA POINT \t", "Dana Point office", "Rausch PT - Dana Point",
    "dana  point", "Dana-Point", "Danapoint", "Dana", "Point", "Dana Point / Mission Viejo", "Mission Viejo\n",
    "Laguna Niguel (new)", "laguna", "Closed Clinic", "Closed Clinic Dana Point", "Niguel Laguna", "123", "ß Dana Point",
    "Dana Point2", "xDana Point", "Dana%Point", "Dana_Point", "Dana Point North", "dana point north side",
    "Dana\u00a0Point", "\u00a0Dana Point\u00a0", "Dana Point\u2003", "\u3000Dana\vPoint", "\v123\u3000", "1\u00a0 2",
]


def test_the_sql_office_of_a_lead_is_the_directorys(world):  # noqa: F811
    db, practice = world.db, world.ids["practice"]
    db.execute("insert into booking_locations(practice_id,name,stride_location_id,timezone,is_active) values"
               "(%s,'Closed Clinic',9,'America/Los_Angeles',false),"
               "(%s,'Dana Point North',9,'America/Los_Angeles',true),"
               "(%s,' Spaced Name ',9,'America/Los_Angeles',true),"
               "(%s,'123',9,'America/Los_Angeles',true),(%s,'1 2',9,'America/Los_Angeles',true)", (practice,) * 5)
    directory = load_directory(db, practice)
    for text in ("\v123\u3000", "1\u00a0 2"):  # no letters: only the whole name can match
        assert directory.clinic(text), repr(text)
    rows = db.execute("select x.t," + clinic_named_sql("x.p", "x.t") + " as id "
                      "from (select %s::bigint as p,unnest(%s::text[]) as t) x",
                      (practice, [*LOCATIONS, "spaced name", "Spaced Name", "at spaced name", *_generated(4000)])).fetchall()
    assert len(rows) > 4000
    for row in rows:
        clinic = directory.clinic(row["t"])
        assert row["id"] == (clinic.id if clinic else None), repr(row["t"])


def test_a_closed_office_gives_access_to_nothing(world):  # noqa: F811
    world.db.execute("update booking_locations set is_active=false where id=%s", (world.ids["DP"].office_id,))
    headers = world.who("DP")
    for path, params in LISTS.items():
        assert marks_in(world.call(headers, "GET", path, params=params or None).text) == set(), path
    assert world.call(headers, "GET", "clinics").json()["clinics"] == []


def test_service_routes_are_not_a_way_around(world):  # noqa: F811
    for (method, path), rule in ACCESS_RULES.items():
        if rule == SERVICE:
            response = world.client.request(method, path, headers=world.who("ALL"), json={})
            assert response.status_code == 422  # a sign-in request, nothing about patients
