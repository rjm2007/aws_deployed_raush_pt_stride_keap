"""Small clinic worlds for the staff-login tests, each its own database, every text carrying the mark
of its row's group. `world`: the same people and rows at each of the three offices and at "none".
`service_world`: the same, all at Dana Point, one group per case (physical therapy, pelvic, unknown).

A page shows a patient it must not exactly when another group's mark is in the answer, so one
check works for every route. The database is copied from a template per test (about 0.1 s), so a test
may write what it likes. Local databases only: it creates and drops databases.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from dashboard_people import headers_for, person
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from rpt_agent import cli
from rpt_agent.api import app
from rpt_agent.config import get_settings
from rpt_agent.db import get_pool

OFFICES = {"LN": "Laguna Niguel", "DP": "Dana Point", "MV": "Mission Viejo", "NO": None}
# The case on the lead per group: each service, "pelvic" (either one), an unknown word, nothing.
CASES = {"PT": "Physical Therapy", "PF": "Pelvic Health Evaluation - Female",
         "PM": "Pelvic Health Evaluation - Male", "PX": "pelvic floor", "UN": "wrist thing", "EM": None}
MARKS = {key: f"Zq{key.lower()}mark" for key in (*OFFICES, *CASES)}
SETTINGS = {
    "DASHBOARD_API_TOKEN": "x" * 32, "DASHBOARD_LEAD_CREATE_ENABLED": "true",
    "SMS_AGENT_TEST_ENABLED": "true", "SMS_AGENT_ENABLED": "true", "ASSISTANT_ENABLED": "true",
    "SMS_AGENT_TEST_REQUESTS_PER_MINUTE": "60", "ASSISTANT_REQUESTS_PER_MINUTE": "60",
    "OPENAI_API_KEY": "test-only", "STRIDE_LIVE_BOOKING_ENABLED": "true", "APP_ENV": "test",
    "SHEET_SYNC_ENABLED": "false",
}


def _with_database(url: str, name: str) -> str:
    return urlunsplit(urlsplit(url)._replace(path=f"/{name}"))


def _use(patch, url: str) -> None:
    patch.setenv("SUPABASE_DB_URL", url)
    for key, value in SETTINGS.items():
        patch.setenv(key, value)
    get_settings.cache_clear()
    if get_pool.cache_info().currsize:
        get_pool().close()
    get_pool.cache_clear()


def _release() -> None:
    if get_pool.cache_info().currsize:
        get_pool().close()
    get_pool.cache_clear()
    get_settings.cache_clear()


def seed_offices(db) -> dict:
    return _seed(db, {key: (office, "Physical Therapy") for key, office in OFFICES.items()})


def seed_services(db) -> dict:
    """The demo's services: pelvic split in two, with their own therapists and Stride types."""
    db.execute("update case_types set name=%s,stride_appointment_type_id=1573 where name like '%%Pelvic'",
               (CASES["PM"],))
    db.execute("insert into case_types(practice_id,name,stride_appointment_type_id,duration_minutes) "
               "select practice_id,%s,1572,duration_minutes from case_types where name=%s",
               (CASES["PF"], CASES["PM"]))
    db.execute("delete from clinician_assignments")
    db.execute("insert into clinician_assignments(clinician_id,booking_location_id,case_type_id) "
               "select c.id,l.id,t.id from clinicians c,booking_locations l,case_types t "
               "where c.id=case when t.name=%s then 1 else 2 end", (CASES["PT"],))
    return _seed(db, {key: ("Dana Point", case) for key, case in CASES.items()})


def _seed(db, groups: dict) -> dict:
    """The rows of each group (office, case). Returns their ids per group."""
    practice = db.execute("select id from practices where slug='rausch-pt'").fetchone()["id"]
    db.execute("update practice_settings set stride_booking_enabled=true where practice_id=%s", (practice,))
    offices = {row["name"]: row["id"] for row in db.execute("select id,name from booking_locations")}
    version = db.execute("select id from cadence_versions where status='active' limit 1").fetchone()["id"]
    services = {row["name"]: row for row in db.execute("select * from case_types")}
    clinicians = db.execute("select id,stride_user_id from clinicians order by id").fetchall()
    now = datetime.now(UTC)
    ids: dict = {"practice": practice, "offices": offices,
                 "services": {name: row["id"] for name, row in services.items()}}

    def lead(key, kind, number, **extra):
        mark, (office, case) = MARKS[key], groups[key]
        row = {
            "practice_id": practice, "source_system": "google_sheets", "is_test": True,
            "full_name": f"{kind} {mark}", "first_name": kind, "last_name": mark,
            "phone_e164": f"+1555{number:07d}", "email": f"{kind}{mark}@example.test".lower(),
            "date_of_birth": "1990-01-01", "location": office or "somewhere else",
            "lead_type": case, "owner": f"Owner {mark}", "status": "in_progress",
            "cadence_state": "active", "timezone": "America/Los_Angeles", **extra,
        }
        return db.execute(
            f"insert into leads({','.join(row)}) values({','.join(['%s'] * len(row))}) returning id",
            list(row.values())).fetchone()["id"]

    for n, (key, (office, case)) in enumerate(groups.items()):
        mark, office_id = MARKS[key], offices.get(office)
        o = ids[key] = SimpleNamespace(office_id=office_id)
        service = services.get(case)  # None for a case that names no single service
        clinician = clinicians[1 if case and "pelvic" in case.lower() else 0]
        o.lead = lead(key, "Active", n * 100 + 1)
        o.event = db.execute(
            "insert into outreach_events(lead_id,channel,status,scheduled_for,cadence_version_id) "
            "values(%s,'call','planned',now()+interval '2 days',%s) returning id", (o.lead, version),
        ).fetchone()["id"]
        db.execute("insert into outreach_events(lead_id,attempt_no,channel,status,scheduled_for) "
                   "values(%s,2,'call','unknown',now())", (o.lead,))
        db.execute("insert into sms_messages(lead_id,direction,body,occurred_at,delivery_status) "
                   "values(%s,'outbound',%s,now(),'delivered')", (o.lead, f"text {mark}"))
        db.execute("insert into call_logs(lead_id,vapi_call_id,dialed_at,duration_seconds,transcript_text,"
                   "summary_text) values(%s,%s,now(),60,%s,%s)",
                   (o.lead, f"call-{key}", f"User: {mark}", f"summary {mark}"))
        o.review = lead(key, "Review", n * 100 + 2, needs_review=True, cadence_state="paused",
                        review_reason=f"check {mark}")
        # One review only: a trigger may already have opened one for the flagged lead.
        db.execute("delete from lead_reviews where lead_id=%s", (o.review,))
        db.execute("insert into lead_reviews(lead_id,code,message,details) values(%s,'other',%s,'{}')",
                   (o.review, f"check {mark}"))
        # Booked by Elliot at the office, waiting for approval in Stride. With no office: a lead
        # and a booking nobody can place.
        o.booked = lead(key, "Booked", n * 100 + 3, status="booked", cadence_state="completed")
        o.booking = db.execute(
            "insert into appointments(lead_id,practice_id,booking_source,state,start_utc,end_utc,"
            "clinician_id,location_id,case_type_id,booking_location_id) "
            "values(%s,%s,'voice_agent','scheduled',%s,%s,%s,3170,%s,%s) returning id",
            (o.booked, practice, now + timedelta(days=3, hours=n), now + timedelta(days=3, hours=n + 1),
             clinician["stride_user_id"], service and service["id"], office_id)).fetchone()["id"]
        # A Stride patient who never was a lead, with a visit at the office.
        o.stride = 700 + n
        db.execute("insert into stride_patients(practice_id,stride_id,first_name,last_name,mobile_phone) "
                   "values(%s,%s,'Walkin',%s,%s)", (practice, o.stride, mark, f"+1555{n * 100 + 4:07d}"))
        db.execute(
            "insert into stride_appointments(practice_id,stride_id,patient_stride_id,start_utc,end_utc,"
            "status,location_id,location_name,clinician_name,appointment_type) "
            "values(%s,%s,%s,%s,%s,'Unmarked',%s,%s,%s,%s)",
            (practice, 800 + n, o.stride, now + timedelta(days=4), now + timedelta(days=4, hours=1),
             3170 if office else 999, f"Rausch PT - {office}" if office else "Another place",
             f"Therapist {mark}", case))
        if office_id:
            start = (now + timedelta(days=5)).replace(hour=14, minute=0, second=0, microsecond=0)
            start += timedelta(hours=n)
            o.slot = db.execute(
                "insert into availability_slots(practice_id,clinician_id,booking_location_id,"
                "duration_minutes,start_utc,end_utc,local_date,local_time,timezone) "
                "values(%s,%s,%s,60,%s,%s,%s,%s,'America/Los_Angeles') returning id",
                (practice, clinician["id"], office_id, start, start + timedelta(hours=1), start.date(),
                 start.astimezone(ZoneInfo("America/Los_Angeles")).time()),
            ).fetchone()["id"]
    return ids


def _template(seed):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    if urlsplit(url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("these tests create databases: local Postgres only")
    name = f"offices_{uuid4().hex[:12]}"
    patch = pytest.MonkeyPatch()
    with psycopg.connect(url, autocommit=True) as server:
        server.execute(f'create database "{name}"')
        try:
            target = _with_database(url, name)
            _use(patch, target)
            cli.migrate()
            cli.seed()
            with psycopg.connect(target, autocommit=True, row_factory=dict_row) as db:
                db.execute((cli.ROOT / "supabase/dev/booking_demo_seed.sql").read_text(encoding="utf-8"))
                ids = seed(db)
            _release()
            yield SimpleNamespace(url=url, name=name, ids=ids, server=server)
        finally:
            _release()
            patch.undo()
            server.execute(f'drop database if exists "{name}" with (force)')


@pytest.fixture(scope="module")
def _office_template():
    yield from _template(seed_offices)


@pytest.fixture(scope="module")
def _service_template():
    yield from _template(seed_services)


@pytest.fixture
def world(_office_template, monkeypatch):
    yield from _world(_office_template, monkeypatch)


@pytest.fixture
def service_world(_service_template, monkeypatch):
    yield from _world(_service_template, monkeypatch)


def _world(template, monkeypatch):
    name = f"office_{uuid4().hex[:12]}"
    template.server.execute(f'create database "{name}" template "{template.name}"')
    url = _with_database(template.url, name)
    _use(monkeypatch, url)
    db = psycopg.connect(url, autocommit=True, row_factory=dict_row)
    ids = template.ids
    # No raise: a route that breaks on a refused id must fail the test as a 500, not stop it.
    client = TestClient(app, raise_server_exceptions=False)

    def who(*offices, role="employee", services=None):
        """Headers of a person: who("DP"), who("DP", "LN"), who("ALL"), who(role="super_admin");
        services: the case groups they do, None = all."""
        everything = role == "super_admin" or offices == ("ALL",)
        return headers_for(person(
            "-".join(("p", *offices)).lower(), role, name="Test Person", practice_id=ids["practice"],
            all_offices=everything,
            office_ids=() if everything else [ids["offices"][OFFICES[key]] for key in offices],
            all_services=services is None,
            service_ids=[ids["services"][CASES[key]] for key in services or ()]))

    def call(headers, method, path, **kwargs):
        return client.request(method, f"/api/v1/dashboard/{path}", headers=headers, **kwargs)

    yield SimpleNamespace(db=db, ids=ids, client=client, who=who, call=call, url=url)
    db.close()
    _release()
    template.server.execute(f'drop database if exists "{name}" with (force)')


def marks_in(text: str) -> set[str]:
    lowered = text.lower()
    return {key for key, mark in MARKS.items() if mark.lower() in lowered}
