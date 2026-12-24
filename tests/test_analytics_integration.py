"""Snapshot analytics against a disposable, migrated local Postgres."""

import os
from contextlib import nullcontext
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from dashboard_people import person
from psycopg.rows import dict_row

from rpt_agent.routes import dashboard
from rpt_agent.services.analytics import load_analytics
from rpt_agent.services.lead_review import FRONT_DESK_REASON
from rpt_agent.services.review import REPLACED_REASON
from rpt_agent.services.staff_access import FULL_ACCESS

pytestmark = pytest.mark.integration


@pytest.fixture
def clinic(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    with psycopg.connect(url, row_factory=dict_row) as db, db.transaction(force_rollback=True):
        monkeypatch.setattr(dashboard, "transaction", lambda: nullcontext(db))
        practice = db.execute(
            "insert into practices(name,slug,timezone) values('Test',%s,'Pacific/Kiritimati') "
            "returning id, (now() at time zone timezone)::date as today, "
            "date_trunc('day', now(), timezone) as midnight", (str(uuid4()),)
        ).fetchone()
        yield db, practice


def _lead(db, practice, location, created, status="new", reason=None, review=False):
    return db.execute(
        "insert into leads(practice_id,full_name,location,created_at,status,status_reason,"
        "needs_review,is_test) values(%s,'',%s,%s,%s,%s,%s,true) returning id",
        (practice, location, created, status, reason, review),
    ).fetchone()["id"]


def test_snapshot_totals_and_timings_by_office(clinic):
    db, practice = clinic
    pid, midnight = practice["id"], practice["midnight"]
    actor = person("test", practice_id=pid)
    start = midnight - timedelta(days=15)
    a = _lead(db, pid, "Dana Point", start, "booked", review=True)
    b = _lead(db, pid, "Dana Point", start, "booked")
    c = _lead(db, pid, "Mission Viejo", start, "booked")
    _lead(db, pid, "Mission Viejo", midnight)
    _lead(db, pid, "Mission Viejo", midnight - timedelta(seconds=1))
    _lead(db, pid, None, midnight)
    _lead(db, pid, "  ", midnight)
    for lead, days in [(a, 1), (a, 12), (b, 3), (c, 8)]:
        db.execute(
            "insert into lead_status_history(lead_id,to_status,changed_at,source) "
            "values(%s,'booked',%s,'test')", (lead, start + timedelta(days=days)),
        )
    for lead, minutes, state in [
        (a, 1, "received"), (a, 2, "queued"), (a, 3, "failed"), (a, 5, "delivered"),
        (a, 7, "sent"), (b, 18, "delivered"), (c, 60, "sent"),
    ]:
        db.execute(
            "insert into sms_messages(lead_id,direction,body,occurred_at,delivery_status) "
            "values(%s,%s,'',%s,%s)",
            (lead, "inbound" if state == "received" else "outbound",
             start + timedelta(minutes=minutes), state),
        )
    for lead, minutes, state, outcome in [
        (a, 2, "failed", None), (a, 10, "delivered", "booked"), (a, 20, "delivered", "callback"),
        (b, 15, "attempted", None), (c, 30, "delivered", "no_answer"),
        (c, None, "planned", None), (c, None, "skipped", None),
    ]:
        db.execute(
            "insert into outreach_events(lead_id,channel,status,executed_at,outcome) "
            "values(%s,'call',%s,%s,%s)",
            (lead, state, start + timedelta(minutes=minutes) if minutes else None, outcome),
        )
    for lead, seconds in [(a, 40), (a, 50), (c, 120)]:
        db.execute(
            "insert into call_logs(lead_id,dialed_at,duration_seconds,cost) values(%s,now(),%s,0.5)",
            (lead, seconds),
        )
    visit = db.execute(
        "insert into appointments(lead_id,practice_id,state,start_utc) "
        "values(%s,%s,'scheduled',now()+interval '1 day') returning id",
        (a, pid),
    ).fetchone()["id"]
    db.execute(
        "insert into integration_outbox(event_id,event_type,aggregate_id,payload,status,destination) "
        "values(%s,'appointment.booked.v1',%s,'{}','delivered','keap')", (str(uuid4()), str(visit)),
    )

    snapshot = dashboard.dashboard_snapshot(actor)
    overall = snapshot["metrics"]
    offices = snapshot["metrics_by_location"]
    dana, mission, missing = offices["Dana Point"], offices["Mission Viejo"], offices["No location"]
    assert snapshot["clinic_today"] == practice["today"]
    assert dana["leads_created_today"] == 0
    assert mission["leads_created_today"] == 1
    assert missing["leads_created_today"] == 2
    assert snapshot["counts_by_location"]["No location"]["new"] == 2
    assert dana["total_leads"] == 2 and mission["total_leads"] == 3
    assert dana["booked_rate"] == 100 and mission["booked_rate"] == 33.3
    assert dana["review_rate"] == 50 and mission["review_rate"] == 0
    assert dana["messages_sent"] == 5 and mission["messages_sent"] == 1
    assert dana["messages_delivery_rate"] == 40 and mission["messages_delivery_rate"] == 0
    assert dana["messages_failed"] == 1 and dana["messages_pending"] == 2
    assert dana["calls_completed"] == 2 and mission["calls_completed"] == 1
    assert dana["calls_attempted"] == 4 and mission["calls_attempted"] == 1
    assert dana["calls_completion_rate"] == 50 and mission["calls_completion_rate"] == 100
    assert dana["calls_reached_rate"] == 50 and mission["calls_reached_rate"] == 0
    assert dana["voice_minutes"] == 1.5 and mission["voice_minutes"] == 2
    assert dana["voice_cost"] == 1 and mission["voice_cost"] == 0.5
    assert dana["stride_appointments"] == dana["keap_handoffs"] == 1
    assert mission["stride_appointments"] == mission["keap_handoffs"] == 0
    assert dana["median_minutes_to_first_contact"] == 10
    assert mission["median_minutes_to_first_contact"] == 30
    assert overall["median_minutes_to_first_contact"] == 15
    assert dana["median_days_to_booked"] == 2 and mission["median_days_to_booked"] == 8
    assert overall["median_days_to_booked"] == 3
    assert missing["median_days_to_booked"] is missing["median_minutes_to_first_contact"] is None
    assert missing["calls_completion_rate"] is missing["calls_reached_rate"] is None
    for key in (
        "total_leads", "leads_created_today", "messages_sent", "messages_delivered",
        "messages_failed", "messages_pending", "calls_attempted", "calls_completed",
        "calls_reached", "calls_logged", "voice_seconds", "review_queue",
        "stride_appointments", "keap_handoffs",
    ):
        assert overall[key] == sum(m[key] for m in offices.values()), key
        if key in snapshot["system"]:
            assert snapshot["system"][key] == overall[key]
    for stage, count in snapshot["counts"].items():
        assert count == sum(c[stage] for c in snapshot["counts_by_location"].values())


def test_closed_reasons_and_unlinked_messages(clinic):
    db, practice = clinic
    for status, reason in [
        ("closed_no_response", None), ("declined", None), ("declined", "Out-of-network insurance"),
        ("declined", "Went elsewhere"), ("closed_no_response", FRONT_DESK_REASON),
        ("closed_no_response", REPLACED_REASON), ("invalid_phone", None),
    ]:
        _lead(db, practice["id"], "Dana Point", practice["midnight"], status, reason)
    _lead(db, practice["id"], "Mission Viejo", practice["midnight"], "do_not_contact")
    _lead(db, practice["id"], "Dana Point", practice["midnight"], "declined", review=True)
    before = load_analytics(db, scope=FULL_ACCESS)
    db.execute(
        "insert into sms_messages(direction,body,occurred_at,delivery_status) "
        "values('outbound','',now(),'sent')"
    )
    report = load_analytics(db, scope=FULL_ACCESS)
    missing = report["metrics_by_location"]["No location"]
    assert missing["messages_sent"] == before["metrics_by_location"].get("No location", {}).get(
        "messages_sent", 0
    ) + 1
    assert missing["total_leads"] == 0
    assert missing["booked_rate"] is missing["review_rate"] is None
    assert report["metrics_by_location"]["Dana Point"]["closed_by_reason"] == {
        "no_response": 1, "declined": 1, "insurance": 1, "went_elsewhere": 1, "other": 3,
    }
    assert sum(report["metrics"]["closed_by_reason"].values()) == report["counts"]["closed"]
    for office, metrics in report["metrics_by_location"].items():
        assert sum(metrics["closed_by_reason"].values()) == report["counts_by_location"][office]["closed"]


def test_zero_delay_and_booking_without_history(clinic):
    db, practice = clinic
    start = practice["midnight"] - timedelta(days=5)
    lead = _lead(db, practice["id"], "Dana Point", start, "booked")
    db.execute("update leads set status_changed_at=%s where id=%s", (start + timedelta(hours=6), lead))
    db.execute(
        "insert into outreach_events(lead_id,channel,status,executed_at) values(%s,'call','attempted',%s)",
        (lead, start),
    )
    office = load_analytics(db, scope=FULL_ACCESS)["metrics_by_location"]["Dana Point"]
    assert office["median_minutes_to_first_contact"] == 0
    assert office["median_days_to_booked"] == 0.25
    assert office["messages_delivery_rate"] is None
    assert office["calls_completion_rate"] == 0
    assert office["calls_reached_rate"] == 0
