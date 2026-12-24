"""Hub feed end to end: real Postgres schema -> the real gspread client -> a local Sheets server.

Needs TEST_DATABASE_URL (a disposable local database, never production). Everything is made up; the
words in PRIVATE sit in every field the feed must never copy.
"""

import json
import logging
import os
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import psycopg
import pytest
from fake_hub_sheet import SHEET_ID, FakeHub
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from rpt_agent import sheet_sync_worker
from rpt_agent.config import get_settings
from rpt_agent.db import get_pool, transaction
from rpt_agent.observability import WorkflowTrace
from rpt_agent.services import hub_feed
from rpt_agent.services.analytics import load_analytics
from rpt_agent.services.hub_feed import (
    NO_ANSWER,
    NO_BOOKING,
    PIPELINE_HEADER,
    PIPELINE_TAB,
    RETRY_SECONDS,
    TASKS_HEADER,
    TASKS_TAB,
)
from rpt_agent.services.lead_review import resolve_review
from rpt_agent.services.lead_status import mark_booked
from rpt_agent.services.number_block import block_number
from rpt_agent.services.review import flag_lead_for_review, hand_over_number
from rpt_agent.services.staff_access import FULL_ACCESS
from rpt_agent.worker import run_safety_checks

pytestmark = pytest.mark.integration

OFFICES = ["Laguna Niguel", "Dana Point", "Mission Viejo"]
WEEKDAYS = {str(day): {"open": "08:00", "close": "17:00"} for day in range(1, 6)}
TZ = ZoneInfo("America/Los_Angeles")
PRIVATE = ["Zelda", "Quixote", "zelda@example.test", "1971-03-09", "Lumbar fusion", "secret-note"]
REFERRED_BY = ["Dr Lee knee pain", "Dr Lee, torn ACL", "low back pain", "wife Maria Rao", "Zelda Q",
               "born 3/9/71", "maria@example.test", "555-201-0001", "Dr Lee - Lumbar fusion"]


@pytest.fixture
def env(monkeypatch, tmp_path):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not configured")
    slug = f"test-hub-{uuid4().hex[:10]}"
    hub = FakeHub()
    for key, value in {
        "SUPABASE_DB_URL": url, "STRIDE_PRACTICE_SLUG": slug, "SHEET_SYNC_ENABLED": "false",
        "HUB_FEED_ENABLED": "true", "HUB_SHEET_ID": SHEET_ID,
        "DASHBOARD_PUBLIC_URL": "https://dash.example.test/login",
        "GOOGLE_SHEET_CREDENTIALS_FILE": hub.install(monkeypatch, tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    get_pool.cache_clear()
    monkeypatch.setattr(hub_feed, "_state", {"next": 0.0, "errors": []})
    conn = psycopg.connect(url, row_factory=dict_row, autocommit=True)
    practice = conn.execute(
        "insert into practices(name,slug,timezone) values('Synthetic',%s,'America/Los_Angeles') "
        "returning id", (slug,)).fetchone()["id"]
    conn.execute("insert into practice_settings(practice_id,business_hours,holidays) values(%s,%s,%s)",
                 (practice, Jsonb({**WEEKDAYS, "6": WEEKDAYS["1"], "7": WEEKDAYS["1"]}), Jsonb([])))
    for order, name in enumerate(OFFICES):
        conn.execute(
            "insert into booking_locations(practice_id,name,stride_location_id,timezone,"
            "front_desk_hours,sort_order) values(%s,%s,%s,'America/Los_Angeles',%s,%s)",
            (practice, name, order + 1, Jsonb({**WEEKDAYS, "6": None, "7": None}), order))
    version = conn.execute(
        "insert into cadence_versions(practice_id,version_number,name,status,activated_at) "
        "values(%s,1,'Synthetic v1','active',now()) returning id", (practice,)).fetchone()["id"]

    class Env:
        db = conn
        sheet = hub
        practice_id = practice

        def lead(self, office="Dana Point", *, status="in_progress", cadence="active", calls=(),
                 texts=(), phone=None, **columns):
            """A lead with PRIVATE words everywhere; calls / texts are (when, state or outcome)."""
            values = {
                "practice_id": practice, "full_name": "Zelda Quixote", "first_name": "Zelda",
                "last_name": "Quixote", "phone_e164": phone or f"+1555{uuid4().int % 10**7:07d}",
                "email": "zelda@example.test", "date_of_birth": date(1971, 3, 9),
                "lead_type": "Lumbar fusion", "location": office, "status": status,
                "cadence_state": cadence, "callback_notes": "secret-note Lumbar fusion",
                "is_test": True, **columns}
            lead_id = str(conn.execute(
                f"insert into leads({','.join(values)}) values({','.join(['%s'] * len(values))}) "
                "returning id", list(values.values())).fetchone()["id"])
            for number, (when, outcome) in enumerate(calls, 1):
                placed = outcome != "refused"
                event = conn.execute(
                    "insert into outreach_events(lead_id,attempt_no,channel,status,executed_at,"
                    "settled_at,outcome,vapi_call_id,cadence_version_id) "
                    "values(%s,%s,'call',%s,%s,%s,%s,%s,%s) returning id",
                    (lead_id, number, "delivered" if placed else "failed", when, when,
                     outcome if placed else None, uuid4().hex if placed else None, version),
                ).fetchone()["id"]
                conn.execute(
                    "insert into call_logs(lead_id,outreach_event_id,dialed_at,summary_text,"
                    "transcript_text) values(%s,%s,%s,'secret-note Zelda','secret-note')",
                    (lead_id, event, when))
            for when, state in texts:
                conn.execute(
                    "insert into sms_messages(lead_id,direction,body,occurred_at,delivery_status) "
                    "values(%s,%s,'secret-note Zelda',%s,%s)",
                    (lead_id, "inbound" if state == "received" else "outbound", when, state))
            return lead_id

        def flag(self, lead_id, code, flagged=None):
            with conn.transaction():
                assert flag_lead_for_review(
                    conn, lead_id, "secret-note about Zelda Quixote", code=code,
                    details={"asked": "secret-note", "old_name": "Zelda", "notes": "secret-note"})
            if flagged:
                conn.execute("update lead_reviews set flagged_at=%s where lead_id=%s",
                             (flagged, lead_id))

        def run(self):
            return hub_feed.run(get_settings())

        def pipeline(self):
            """{(day serial, office): cells} of our offices."""
            rows = hub.rows(PIPELINE_TAB)
            assert rows[0] == list(PIPELINE_HEADER)
            return {(r[0], r[1]): r + [""] * (20 - len(r)) for r in rows[1:]}

        def tasks(self):
            """{lead id: {column: value}} from the deep link."""
            rows = hub.rows(TASKS_TAB)
            assert rows[0] == list(TASKS_HEADER)
            assert len({r[9] for r in rows[1:]}) == len(rows) - 1  # one row per lead
            return {r[9].rsplit("/", 1)[1]: dict(zip(TASKS_HEADER, r, strict=True)) for r in rows[1:]}

    yield Env()

    leads = conn.execute("select id::text as id,phone_e164 from leads where practice_id=%s",
                         (practice,)).fetchall()
    ids = [r["id"] for r in leads]
    conn.execute("delete from suppressed_numbers where phone_e164=any(%s)",
                 ([r["phone_e164"] for r in leads],))
    conn.execute("delete from integration_outbox where aggregate_id=any(%s)", (ids,))
    conn.execute("delete from sms_messages where lead_id=any(%s::uuid[])", (ids,))
    conn.execute("delete from leads where practice_id=%s", (practice,))
    for table in ("stride_cases", "booking_locations", "cadence_versions"):
        conn.execute(f"delete from {table} where practice_id=%s", (practice,))
    conn.execute("delete from practices where id=%s", (practice,))
    conn.close()
    hub.close()
    get_pool.cache_clear()
    get_settings.cache_clear()


def serial(day: date) -> int:
    return (day - date(1899, 12, 30)).days


def local(days_ago: int, hour: int, minute: int = 0) -> datetime:
    day = datetime.now(TZ).date() - timedelta(days=days_ago)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def no_answer_lead(env, **kwargs):
    """Every step ran, then the real worker sweep closes it."""
    calls = kwargs.pop("calls", [(local(3, 10), "no_answer"), (local(2, 15), "voicemail")])
    return env.lead(calls=calls, texts=[(local(2, 16), "delivered")], **kwargs)


def sweep():
    run_safety_checks(WorkflowTrace("test", "worker"))


def test_pipeline_equals_analytics_and_keeps_one_row_per_day_and_office(env):
    env.lead("Laguna Niguel", status="new", cadence="pending")
    env.lead("Dana Point", calls=[(local(1, 10), "callback")], texts=[(local(1, 11), "delivered")],
             created_at=local(1, 9))
    env.lead("Dana Point", status="declined", cadence="terminated", status_reason="insurance")
    env.lead(None, status="new", cadence="pending")
    assert env.run() == {PIPELINE_TAB: "written", TASKS_TAB: "written"}

    today = serial(datetime.now(TZ).date())
    with transaction() as conn:
        analytics = load_analytics(conn, scope=FULL_ACCESS)
    first = env.pipeline()
    assert {office for _, office in first} >= {*OFFICES, "No location"}
    for (day, office), row in first.items():
        assert day == today
        if office == "Other office":
            continue  # leads other suites left behind; test_office_is_a_clinic_or_a_fixed_label
        if office not in analytics["counts_by_location"]:
            assert office == "Mission Viejo"  # an active clinic with no leads: zeros, blank medians
            assert row[2:19] == [0] * 10 + ["", ""] + [0] * 5
            continue
        counts, m = analytics["counts_by_location"][office], analytics["metrics_by_location"][office]
        closed = m["closed_by_reason"]
        expected = [
            counts["new"], counts["cadence"], counts["attention"], counts["booked"], counts["closed"],
            m["leads_created_today"], m["messages_sent"], m["messages_delivered"],
            m["calls_attempted"], m["calls_reached"], m["median_minutes_to_first_contact"],
            m["median_days_to_booked"], closed["no_response"], closed["declined"],
            closed["insurance"], closed["went_elsewhere"], closed["other"]]
        assert row[2:19] == ["" if value is None else value for value in expected], office
    assert first[today, "Dana Point"][12] == 60 and first[today, "Dana Point"][16] == 1
    updated = hub_feed.SERIAL_EPOCH + timedelta(days=first[today, "Dana Point"][19])
    assert abs(updated - datetime.now(TZ).replace(tzinfo=None)) < timedelta(minutes=1)

    # The same day again: the same rows, new numbers.
    env.lead("Mission Viejo", status="new", cadence="pending")
    env.db.execute("update leads set location='Laguna Niguel' where location is null and practice_id=%s",
                   (env.practice_id,))
    env.run()
    second = env.pipeline()
    assert list(second) == list(first)
    assert second[today, "Mission Viejo"][2] == 1 and second[today, "Laguna Niguel"][2] == 2
    # Its only lead moved to a real office: zero, not counted twice.
    if "No location" not in load_offices():
        assert second[today, "No location"][2:12] == [0] * 10


def test_a_new_day_adds_rows_and_corrects_only_yesterdays_leads_created(env, monkeypatch):
    real = hub_feed.load_feed

    def days_ago(days):
        monkeypatch.setattr(hub_feed, "load_feed", lambda conn, settings: replace(
            feed := real(conn, settings), now=feed.now - timedelta(days=days), created_yesterday={}))
        env.run()

    days_ago(2)
    days_ago(1)  # yesterday's last run
    before = env.pipeline()
    env.lead("Dana Point", created_at=local(1, 23, 50))
    env.lead("dana point ", created_at=local(1, 0, 5))
    env.lead("Dana Point", created_at=local(2, 23, 50))
    env.lead("Mission Viejo", created_at=local(0, 0, 1))
    monkeypatch.setattr(hub_feed, "load_feed", real)
    env.run()
    after = env.pipeline()
    today, created = serial(local(0, 0).date()), PIPELINE_HEADER.index("Leads Created Today")
    assert {day for day, _ in after} == {today - 2, today - 1, today}
    assert after[today, "Mission Viejo"][created] == 1
    assert after[today - 1, "Dana Point"][created] == 2
    assert after[today - 1, "Mission Viejo"][created] == 0
    for key, row in before.items():
        same = [i for i in range(20) if key[0] == today - 2 or i != created]
        assert [after[key][i] for i in same] == [row[i] for i in same], key


def test_office_is_a_clinic_or_a_fixed_label(env):
    env.run()  # what other suites left behind
    left = next(row for (_, office), row in env.pipeline().items() if office == "Dana Point")
    calls = [(local(1, 10), "callback")]
    leads = {where: env.lead(where, calls=calls) for where in (
        "Dana Point", " dana point", "Dana Point office", "Zelda, call 5552010001", "No location", None)}
    for lead in leads.values():
        env.flag(lead, "other")
    env.run()
    assert [env.tasks()[lead]["Office"] for lead in leads.values()] == [
        "Dana Point", "Dana Point", "Dana Point", "Other office", "No location", "No location"]
    rows = {office: row for (_, office), row in env.pipeline().items()}
    assert set(rows) == {*OFFICES, "Other office", "No location"}
    assert rows["Dana Point"][4] == left[4] + 3 and rows["Dana Point"][10] == left[10] + 3
    assert rows["Dana Point"][12:14] == ["", ""]  # three spellings merged: no median of medians
    # Nothing is lost: every count still adds up to the dashboard's All.
    with transaction() as conn:
        analytics = load_analytics(conn, scope=FULL_ACCESS)
    counts, m = analytics["counts"], analytics["metrics"]
    closed = m["closed_by_reason"]
    assert [sum(row[i] for row in rows.values()) for i in [*range(2, 12), *range(14, 19)]] == [
        counts["new"], counts["cadence"], counts["attention"], counts["booked"], counts["closed"],
        m["leads_created_today"], m["messages_sent"], m["messages_delivered"], m["calls_attempted"],
        m["calls_reached"], closed["no_response"], closed["declined"], closed["insurance"],
        closed["went_elsewhere"], closed["other"]]


def load_offices():
    with transaction() as conn:
        return load_analytics(conn, scope=FULL_ACCESS)["counts_by_location"]


def test_tasks_hold_every_lead_that_needs_a_person_and_nobody_else(env):
    base = [(local(3, 10), "no_answer"), (local(2, 14, 20), "callback"), (local(1, 9), "refused")]
    flagged = env.lead("Laguna Niguel", calls=base, stride_case_id=78,
                       texts=[(local(2, 9), "delivered"), (local(1, 9), "failed")])
    env.db.execute("insert into stride_cases(practice_id,stride_id,referring_provider_id,"
                   "referring_provider_name) values(%s,78,5,'Dr Lee')", (env.practice_id,))
    friday = datetime(2026, 12, 18, 16, tzinfo=TZ)
    env.flag(flagged, "case_change_asked", flagged=friday)
    silent = no_answer_lead(env)
    quiet = {
        "front desk": no_answer_lead(env), "blocked": no_answer_lead(env),
        "opted out": no_answer_lead(env, call_opt_out=True), "newer row": no_answer_lead(env),
        "old": no_answer_lead(env), "invalid": env.lead(status="invalid_phone", cadence="terminated"),
        "declined": env.lead(status="declined", cadence="terminated"),
        "running": env.lead(status="new", cadence="pending"), "replaced": env.lead(),
        "booked": env.lead(),
    }
    sweep()
    assert env.db.execute("select status,cadence_state from leads where id=%s",
                          (silent,)).fetchone() == {"status": "closed_no_response",
                                                    "cadence_state": "completed"}
    env.db.execute("update leads set status_changed_at=now()-interval '31 days' where id=%s",
                   (quiet["old"],))
    desk = quiet["front desk"]
    env.db.execute("update leads set cadence_state='active',status='in_progress' where id=%s", (desk,))
    env.flag(desk, "other")
    with env.db.transaction():
        resolve_review(env.db, desk, "front_desk", note=None, actor_id="s", actor_name="Staff")
        row = env.db.execute("select * from leads where id=%s", (quiet["blocked"],)).fetchone()
        block_number(env.db, row, "Staff")
        # A newer row on the phone: `replaced` was live (closed by the handover), `newer row` had
        # already ended by itself, which the handover leaves alone.
        for name in ("replaced", "newer row"):
            phone = env.db.execute("select phone_e164 from leads where id=%s",
                                   (quiet[name],)).fetchone()["phone_e164"]
            newer = env.lead(phone=phone, status="new", cadence="pending",
                             created_at=datetime.now(UTC) + timedelta(seconds=1))
            hand_over_number(env.db, practice_id=env.practice_id, phone=phone, lead_id=newer)
        mark_booked(env.db, quiet["booked"], "test")

    env.run()
    tasks = env.tasks()
    ours = {lead for lead in tasks if env.db.execute(
        "select 1 from leads where id=%s and practice_id=%s", (lead, env.practice_id)).fetchone()}
    assert ours == {flagged, silent}
    row = tasks[flagged]
    assert row["Lead ID"] == f"RPT-{flagged[:8].upper()}" and row["Office"] == "Laguna Niguel"
    assert row["Stage"] == "Needs Attention" and row["Reason"] == "Patient wants a different case"
    assert row["Due"] == serial(date(2026, 12, 21))  # flagged on a Friday, front desk opens Monday
    assert row["Referring Provider"] == "Dr Lee"
    assert row["Attempts"] == 3  # two placed calls and one text; the refused call and text are not
    assert row["Last Attempt"] == pytest.approx(
        serial(local(2, 0).date()) + (14 * 60 + 20) / 1440)
    assert row["Best Time to Reach"] == "2 PM - 3 PM"
    assert row["Deep Link"] == f"https://dash.example.test/leads/{flagged}"
    row = tasks[silent]
    assert (row["Stage"], row["Reason"], row["Attempts"]) == ("Closed", NO_ANSWER, 3)
    assert row["Office"] == "Dana Point" and row["Best Time to Reach"] == ""

    # Resolved and booked: gone on the next run, nothing left below.
    with env.db.transaction():
        resolve_review(env.db, flagged, "front_desk", note=None, actor_id="s", actor_name="Staff")
        mark_booked(env.db, silent, "test")
    env.run()
    assert not {flagged, silent} & set(env.tasks())


def test_a_spent_cadence_is_listed_before_the_worker_closes_it(env):
    lead = no_answer_lead(env)
    env.run()
    assert env.tasks()[lead]["Reason"] == NO_ANSWER


def test_the_same_phone_later_declined_or_booked_is_not_chased_on_the_old_row(env):
    phones = [f"+1555{uuid4().int % 10**7:07d}" for _ in range(3)]
    declined, booked, earlier = [no_answer_lead(env, phone=phone) for phone in phones]
    sweep()
    env.lead(phone=phones[0], status="declined", cadence="terminated")  # a newer row, finished
    long_ago = datetime.now(UTC) - timedelta(days=200)
    env.lead(phone=phones[1], status="booked", cadence="completed", created_at=long_ago,
             status_changed_at=datetime.now(UTC) + timedelta(seconds=1))
    env.lead(phone=phones[2], status="booked", cadence="completed", created_at=long_ago,
             status_changed_at=long_ago)  # last year's visit says nothing about this referral
    env.run()
    assert {declined, booked, earlier} & set(env.tasks()) == {earlier}


def test_do_not_contact_on_any_lead_of_the_phone_counts(env):
    phones = [f"+1555{uuid4().int % 10**7:07d}" for _ in range(3)]
    silent = [no_answer_lead(env, phone=phone) for phone in phones]
    sweep()
    long_ago = datetime.now(UTC) - timedelta(days=200)
    env.lead(phone=phones[0], status="do_not_contact", cadence="terminated", created_at=long_ago)
    env.lead(phone=phones[1], status="declined", cadence="terminated", created_at=long_ago,
             call_opt_out=True)
    env.lead(phone=phones[2], status="declined", cadence="terminated", created_at=long_ago)
    env.run()
    assert set(silent) & set(env.tasks()) == {silent[2]}


def test_a_patient_who_was_reached_is_not_called_no_answer(env):
    linked, callback, passed = [no_answer_lead(env, calls=[(local(3, 10), outcome)])
                                for outcome in ("booking_link", "callback", "transferred")]
    silent, texted = no_answer_lead(env), no_answer_lead(env)
    env.db.execute("insert into sms_messages(lead_id,direction,body,occurred_at,delivery_status) "
                   "values(%s,'inbound','secret-note',now(),'received')", (texted,))
    sweep()
    env.run()
    tasks = env.tasks()
    assert {tasks[lead]["Reason"] for lead in (linked, callback, passed, texted)} == {NO_BOOKING}
    assert tasks[silent]["Reason"] == NO_ANSWER


def test_a_malformed_review_gets_the_plain_title(env):
    odd, fine = env.lead(), env.lead()
    env.flag(odd, "other")
    env.flag(fine, "sms_failed")
    env.db.execute("update lead_reviews set code='from-the-future',details='[\"not an object\"]' "
                   "where lead_id=%s", (odd,))
    assert env.run() == {PIPELINE_TAB: "written", TASKS_TAB: "written"}
    assert env.tasks()[odd]["Reason"] == "Needs review"
    assert env.tasks()[fine]["Reason"] == "Text not delivered"


def test_a_flagged_lead_who_asked_not_to_be_called_says_so(env):
    lead = env.lead(calls=[(local(1, 10), "callback")], call_opt_out=True)
    env.flag(lead, "sms_failed")
    env.run()
    row = env.tasks()[lead]
    assert row["Reason"] == "Text not delivered (do not call)" and row["Best Time to Reach"] == ""


def test_provider_text_is_never_a_formula(env):
    evil = '=IMPORTXML("http://x.test","//a")'
    lead = env.lead(referred_by="Dr Typed", stride_case_id=77)
    env.db.execute("insert into stride_cases(practice_id,stride_id,referring_provider_id,"
                   "referring_provider_name) values(%s,77,5,%s)", (env.practice_id, evil))
    env.flag(lead, "other")
    env.run()
    assert env.tasks()[lead]["Referring Provider"] == evil
    assert "formulaValue" not in "".join(env.sheet.bodies)


def test_a_provider_name_not_picked_from_strides_list_is_left_out(env):
    lead = env.lead(stride_case_id=79)
    env.db.execute("insert into stride_cases(practice_id,stride_id,referring_provider_name) "
                   "values(%s,79,'typed words')", (env.practice_id,))
    env.flag(lead, "other")
    env.run()
    assert env.tasks()[lead]["Referring Provider"] == ""


def test_nothing_private_is_ever_sent(env, caplog):
    codes = ["name_changed", "dob_changed", "sms_front_desk"] * 3
    leads = [env.lead("Lumbar fusion Zelda", calls=[(local(1, 10), "callback")],
                      status_reason="secret-note", referred_by=typed, last_call_outcome="callback")
             for typed in REFERRED_BY]
    for lead, code in zip(leads, codes, strict=True):
        env.flag(lead, code)
    no_answer_lead(env, status_reason="secret-note")
    sweep()
    with caplog.at_level(logging.DEBUG):
        env.run()
    sent = "".join(env.sheet.bodies)
    phones = [r["phone_e164"] for r in env.db.execute(
        "select phone_e164 from leads where practice_id=%s", (env.practice_id,))]
    logged = json.dumps([[r.getMessage(), str(getattr(r, "details", ""))] for r in caplog.records])
    for word in [*PRIVATE, *REFERRED_BY, "Dr Lee", str(serial(date(1971, 3, 9))), *phones,
                 *(p[2:] for p in phones)]:
        assert word not in sent and word not in logged, word
    assert set(leads) <= set(env.tasks())
    assert {row["Referring Provider"] for lead, row in env.tasks().items() if lead in leads} == {""}


# --- somebody else's spreadsheet ---


def test_only_our_columns_of_our_two_tabs_change(env):
    lead = env.lead(calls=[(local(1, 10), "no_answer")])
    env.flag(lead, "other")
    env.sheet.add_tab("Stride", [["Patient", "Balance"], ["x", 1]])
    env.sheet.add_tab(PIPELINE_TAB, size=(1, 5))  # made by hand: empty, and too small
    old = [["old"] * 10 + ["theirs"]] * 6
    env.sheet.add_tab(TASKS_TAB, [[*TASKS_HEADER, "Owner"], *old], size=(7, 11))
    env.run()
    assert env.sheet.rows("Stride") == [["Patient", "Balance"], ["x", 1]]
    assert len(env.pipeline()) >= 3
    rows = env.sheet.rows(TASKS_TAB)
    # (Other suites may leave flagged leads in the database, so the list can be longer than 6.)
    assert [r[10] for r in rows[:7]] == ["Owner"] + ["theirs"] * 6
    assert "old" not in {cell for r in rows for cell in r}


@pytest.mark.parametrize(("bad", "good"), [(PIPELINE_TAB, TASKS_TAB), (TASKS_TAB, PIPELINE_TAB)])
def test_a_tab_with_another_header_is_left_alone(env, caplog, bad, good):
    theirs = [["Zelda", "Office"], ["keep", "me"]]
    env.sheet.add_tab(bad, theirs)
    assert env.run() == {bad: "refused", good: "written"}
    assert env.sheet.rows(bad) == theirs
    refused = next(r for r in caplog.records if r.getMessage() == "hub_feed_refused")
    assert refused.details["tab"] == bad and "header cell A1" in refused.details["reason"]
    assert "Zelda" not in str(refused.details)


@pytest.mark.parametrize("fail", [{"/token": 503}, {":batchUpdate": 500}, {"batchGet": 429},
                                  {f"/spreadsheets/{SHEET_ID}?": 403}])
def test_a_google_error_keeps_the_rows_and_is_retried(env, caplog, fail):
    lead = env.lead(calls=[(local(1, 10), "no_answer")])
    env.flag(lead, "other")
    env.run()
    before = env.sheet.rows(PIPELINE_TAB), env.sheet.rows(TASKS_TAB)
    env.sheet.fail = fail
    settings, now = get_settings(), 1000.0
    hub_feed.tick(settings, clock=lambda: now)  # never raises
    assert (env.sheet.rows(PIPELINE_TAB), env.sheet.rows(TASKS_TAB)) == before
    assert any(r.getMessage() == "hub_feed_failed" for r in caplog.records)
    env.sheet.fail = {}
    calls = len(env.sheet.requests)
    hub_feed.tick(settings, clock=lambda: now + RETRY_SECONDS - 1)
    assert len(env.sheet.requests) == calls
    hub_feed.tick(settings, clock=lambda: now + RETRY_SECONDS)
    assert len(env.sheet.requests) > calls
    calls = len(env.sheet.requests)
    hub_feed.tick(settings, clock=lambda: now + RETRY_SECONDS + 60)  # it worked: back to normal
    assert len(env.sheet.requests) == calls


def test_a_database_error_makes_no_google_call(env, monkeypatch):
    env.run()
    before, calls = env.sheet.rows(PIPELINE_TAB), len(env.sheet.requests)
    monkeypatch.setattr(hub_feed, "TASKS_SQL", "select * from no_such_table")
    hub_feed.tick(get_settings(), clock=lambda: 1000.0)
    assert len(env.sheet.requests) == calls and env.sheet.rows(PIPELINE_TAB) == before
    assert hub_feed._state["next"] == 1000.0 + RETRY_SECONDS


def test_a_stuck_database_read_is_cut_off(env, monkeypatch, caplog):
    monkeypatch.setattr(hub_feed, "DB_TIMEOUT", "100ms")
    monkeypatch.setattr(hub_feed, "TASKS_SQL", "select pg_sleep(5)")
    hub_feed.tick(get_settings(), clock=lambda: 1000.0)
    assert "QueryCanceled" in str(caplog.records[-1].details) and env.sheet.requests == []
    with transaction() as conn:  # only for that read, not for the pooled connection
        assert conn.execute("show statement_timeout").fetchone()["statement_timeout"] == "0"


def test_our_tabs_are_found_in_any_case(env):
    env.sheet.add_tab("crm_pipeline")
    env.sheet.add_tab("Crm_Tasks", [list(TASKS_HEADER)])
    assert env.run() == {PIPELINE_TAB: "written", TASKS_TAB: "written"}
    assert set(env.sheet.tabs) == {"crm_pipeline", "Crm_Tasks"}
    assert len(env.sheet.rows("crm_pipeline")) > len(OFFICES)


def test_a_second_worker_does_not_write(env):
    env.db.execute("select pg_advisory_lock(hashtext(%s))", (hub_feed.LOCK,))
    try:
        assert env.run() == {"lock": "failed"} and env.sheet.requests == []
        with get_pool().connection() as conn:
            assert conn.autocommit is False  # handed back as we found it
    finally:
        env.db.execute("select pg_advisory_unlock(hashtext(%s))", (hub_feed.LOCK,))


# --- the worker's loop ---


class _Stop(BaseException):
    pass


def _loop(monkeypatch, mode, lead_sheet):
    """One pass of the real main loop, with the lead Sheet's own tick replaced."""
    settings = get_settings().model_copy(update={"sheet_sync_mode": mode})
    monkeypatch.setattr(sheet_sync_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(sheet_sync_worker, "configure_logging", lambda service: None)
    monkeypatch.setattr("rpt_agent.services.google_sheet.GoogleSheetBackend", lambda s: object())
    monkeypatch.setattr(sheet_sync_worker, "run_direct_tick", lambda backend: lead_sheet())
    monkeypatch.setattr(sheet_sync_worker, "run_sheet_sync_tick", lead_sheet)

    def stop(seconds):
        raise _Stop

    monkeypatch.setattr(sheet_sync_worker, "time",
                        SimpleNamespace(monotonic=lambda: 0.0, sleep=stop))
    with pytest.raises(_Stop):
        sheet_sync_worker.main()


@pytest.mark.parametrize("mode", ["n8n", "direct"])
def test_each_sheet_mode_runs_the_feed_and_neither_failure_stops_the_other(env, monkeypatch, mode):
    synced = []

    def broken():
        raise RuntimeError("lead Sheet down")

    _loop(monkeypatch, mode, broken)
    assert PIPELINE_TAB in env.sheet.tabs
    hub_feed._state["next"] = 0.0
    env.sheet.fail = {"/v4/": 500}
    _loop(monkeypatch, mode, lambda: synced.append(1))
    assert synced == [1]
    # Set up wrong: the worker starts and syncs the lead Sheet, the feed stays off.
    monkeypatch.setenv("HUB_SHEET_ID", "")
    monkeypatch.setenv("HUB_FEED_MINUTES", "soon")
    get_settings.cache_clear()
    hub_feed._state["next"] = 0.0
    calls = len(env.sheet.requests)
    _loop(monkeypatch, mode, lambda: synced.append(1))
    assert synced == [1, 1] and len(env.sheet.requests) == calls
    # Off (the default): no Google call.
    monkeypatch.setenv("HUB_FEED_ENABLED", "false")
    get_settings.cache_clear()
    hub_feed._state["next"] = 0.0
    calls = len(env.sheet.requests)
    _loop(monkeypatch, mode, lambda: synced.append(1))
    assert synced == [1, 1, 1] and len(env.sheet.requests) == calls
