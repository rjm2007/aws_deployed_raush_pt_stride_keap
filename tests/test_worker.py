import logging
from contextlib import contextmanager
from datetime import UTC, date, datetime
from datetime import time as dtime
from zoneinfo import ZoneInfo

import pytest

from rpt_agent.config import Settings, get_settings
from rpt_agent.observability import WorkflowTrace
from rpt_agent.providers import ProviderError
from rpt_agent.worker import (
    CADENCE_WORKER_LOCK_ID,
    CLAIM_SQL,
    Job,
    cadence_day_time,
    cadence_worker_lock,
    dispatch_job,
    first_contact_time,
    format_phone,
    materialize_cadence,
    render_sms_template,
)


def test_phone_normalization():
    assert format_phone("(949) 555-1212") == "+19495551212"
    assert format_phone("+19495551212") == "+19495551212"
    assert format_phone("19495551212") == "+19495551212"
    assert format_phone("bad") is None
    assert format_phone("123") is None


CLINIC = ZoneInfo("America/Los_Angeles")
HOURS = {
    "timezone": "America/Los_Angeles", "holidays": [],
    "business_hours": {str(day): {"open": "09:00", "close": "17:00"} for day in range(1, 6)},
}


def _pt(day, hour, minute=0):
    return datetime(2026, 10, day, hour, minute, tzinfo=CLINIC)  # Oct 19 2026 is a Monday


@pytest.mark.parametrize(("added", "first"), [
    (_pt(19, 10, 0), _pt(19, 10, 0)),      # in hours: right away (owner, 2026-10-19)
    (_pt(19, 16, 44), _pt(19, 16, 44)),    # still in time before closing
    (_pt(19, 7, 30), _pt(19, 9, 0)),       # before opening: at opening
    (_pt(19, 16, 50), _pt(20, 9, 0)),      # too close to closing: next morning
    (_pt(19, 20, 0), _pt(20, 9, 0)),       # evening: next morning
    (_pt(23, 18, 0), _pt(26, 9, 0)),       # Friday evening: Monday
    (_pt(24, 11, 0), _pt(26, 9, 0)),       # Saturday: Monday
    (_pt(25, 23, 30), _pt(26, 9, 0)),      # Sunday night: Monday
])
def test_first_contact_is_immediate_in_hours_else_next_opening(added, first):
    assert first_contact_time(HOURS, added.astimezone(UTC)) == first.astimezone(UTC)


def test_first_contact_skips_a_holiday_and_respects_a_short_day():
    holiday = {**HOURS, "holidays": ["2026-10-20", {"date": "2026-10-21", "close": "12:00"}]}
    assert first_contact_time(holiday, _pt(20, 10).astimezone(UTC)) == _pt(21, 9).astimezone(UTC)
    assert first_contact_time(holiday, _pt(21, 11, 50).astimezone(UTC)) == _pt(22, 9).astimezone(UTC)


def test_later_days_keep_the_first_contact_time_inside_hours():
    assert cadence_day_time(HOURS, date(2026, 10, 24), _pt(19, 10, 7).timetz()) == _pt(26, 10, 7).astimezone(UTC)
    late = {**HOURS, "holidays": [{"date": "2026-10-22", "close": "12:00"}]}
    assert cadence_day_time(late, date(2026, 10, 22), _pt(19, 16, 40).timetz()) == _pt(22, 11, 45).astimezone(UTC)


def test_sms_template_renders_name_and_booking_link():
    job = Job(
        event_id=1,
        lead_id="lead-1",
        channel="sms",
        phone="+19495551212",
        name="Synthetic Patient",
        body="Hi {name}, book here: {link}",
        booking_link_url="https://example.test/book",
        day_offset=1,
        vapi_assistant_id=None,
        vapi_phone_number_id=None,
    )
    assert render_sms_template(job) == "Hi Synthetic, book here: https://example.test/book"


class _Result:
    def __init__(self, *, one=None, many=None):
        self.one = one
        self.many = many or []

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.many


class _LockConnection:
    def __init__(self, acquired=True):
        self.acquired = acquired
        self.queries = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=None):
        self.queries.append((query, params))
        return _Result(one=(self.acquired,))


def test_cadence_worker_lock_is_held_and_released(monkeypatch):
    conn = _LockConnection()
    monkeypatch.setattr("rpt_agent.worker.psycopg.connect", lambda *_args, **_kwargs: conn)

    with cadence_worker_lock("postgresql://example", 5) as held:
        assert held is conn

    assert conn.queries == [
        ("select pg_try_advisory_lock(%s)", (CADENCE_WORKER_LOCK_ID,)),
        ("select pg_advisory_unlock(%s)", (CADENCE_WORKER_LOCK_ID,)),
    ]


def test_cadence_worker_lock_rejects_second_worker(monkeypatch):
    conn = _LockConnection(acquired=False)
    monkeypatch.setattr("rpt_agent.worker.psycopg.connect", lambda *_args, **_kwargs: conn)

    with pytest.raises(RuntimeError, match="another cadence worker"), cadence_worker_lock("postgresql://example", 5):
        pass


class _CadenceConnection:
    def __init__(self, is_test: bool, steps=None):
        self.is_test = is_test
        self.inserted = []
        self.steps = steps or [
            {"id": 1, "step_order": 1, "day_offset": 0, "channel": "call"},
            {"id": 2, "step_order": 2, "day_offset": 1, "channel": "sms"},
        ]

    def execute(self, query, params):
        if "select ps.business_hours" in query:
            return _Result(one={
                "business_hours": {
                    str(day): {"open": "09:00", "close": "17:00"} for day in range(1, 6)
                },
                "holidays": [],
                "timezone": "America/Los_Angeles",
            })
        if "select is_test" in query:
            return _Result(one={"is_test": self.is_test, "cadence_state": "active"})
        if "select id from cadence_versions" in query:
            assert "lead_id is null" in query
            assert "lead_id=%s" not in query
            return _Result(one={"id": 3})
        if "select id,step_order" in query:
            return _Result(many=self.steps)
        if "insert into outreach_events" in query:
            self.inserted.append(params[5])
        return _Result()


def test_test_mode_compresses_only_synthetic_leads(monkeypatch):
    monkeypatch.setattr(
        "rpt_agent.worker.get_settings",
        lambda: Settings(test_mode=True, test_cadence_day_minutes=5),
    )
    synthetic = _CadenceConnection(is_test=True)
    materialize_cadence(synthetic, "test-lead", 1, date(2026, 8, 24))
    assert isinstance(synthetic.inserted[0], datetime)
    delta = synthetic.inserted[1] - synthetic.inserted[0]
    assert 300 <= delta.total_seconds() <= 302

    production = _CadenceConnection(is_test=False)
    materialize_cadence(production, "prod-lead", 1, date(2026, 8, 24))
    assert (production.inserted[1] - production.inserted[0]).total_seconds() > 5 * 60


def test_compressed_cadence_uses_exact_day_offsets(monkeypatch):
    monkeypatch.setattr(
        "rpt_agent.worker.get_settings",
        lambda: Settings(test_mode=True, test_cadence_day_minutes=1),
    )
    connection = _CadenceConnection(is_test=True, steps=[
        {"id": 1, "step_order": 0, "day_offset": 0, "channel": "call"},
        {"id": 2, "step_order": 1, "day_offset": 0, "channel": "sms"},
        {"id": 3, "step_order": 2, "day_offset": 1, "channel": "sms"},
    ])
    materialize_cadence(connection, "test-lead", 1, date(2026, 8, 24))
    assert connection.inserted == sorted(connection.inserted)
    assert connection.inserted[1] == connection.inserted[0]
    assert (connection.inserted[2] - connection.inserted[0]).total_seconds() == 60


PROD_STEPS = [
    {"id": i, "step_order": i, "day_offset": day, "channel": channel}
    for i, (day, channel) in enumerate([(0, "call"), (0, "sms"), (1, "sms"), (3, "call"), (5, "call"),
                                        (5, "sms"), (9, "sms"), (13, "sms"), (14, "call")])
]


START_TIMES = [_pt(day, hour, minute) for day in range(19, 26)
               for hour, minute in [(6, 0), (9, 0), (10, 0), (13, 37), (16, 44), (16, 50), (20, 0)]]


@pytest.mark.parametrize("added", START_TIMES, ids=lambda t: t.strftime("%a-%H%M"))
def test_real_cadence_order_hours_and_first_contact(monkeypatch, added):
    """Every weekday and time a lead can be added: steps in cadence order, each cadence day on its
    own business day inside calling hours, and Day 0 right away when added in calling hours.
    2026-10-19: a Sunday lead got the Day 1 reminder before the Day 0 call, and a 10 AM lead
    waited until the afternoon for its first call."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return added.astimezone(tz or UTC)

    monkeypatch.setattr("rpt_agent.worker.datetime", Clock)
    monkeypatch.setattr("rpt_agent.worker.get_settings", lambda: Settings(test_mode=False))
    connection = _CadenceConnection(is_test=False, steps=PROD_STEPS)
    materialize_cadence(connection, "lead", 1, added.date())
    times = connection.inserted
    assert times == sorted(times)
    local = [t.astimezone(CLINIC) for t in times]
    assert all(t.weekday() < 5 and dtime(9) <= t.time() < dtime(17) for t in local)
    in_hours = added.weekday() < 5 and dtime(9) <= added.time() < dtime(16, 45)
    assert (times[0] == added.astimezone(UTC)) is in_hours
    day_dates = {}
    for step, t in zip(PROD_STEPS, local, strict=True):
        day_dates.setdefault(step["day_offset"], set()).add(t.date())
    assert all(len(dates) == 1 for dates in day_dates.values())
    ordered = [next(iter(day_dates[d])) for d in sorted(day_dates)]
    assert ordered == sorted(set(ordered))
    # Weekends only push days later: never sooner than the cadence says.
    assert all((day_dates[d].pop() - local[0].date()).days >= d for d in sorted(day_dates))


def test_worker_claims_only_one_due_event_per_lead():
    assert "row_number() over(partition by oe.lead_id" in CLAIM_SQL
    assert "e.lead_order=1" in CLAIM_SQL
    assert "active_event.status in ('in_flight','attempted')" in CLAIM_SQL
    assert "not l.needs_review" in CLAIM_SQL


def test_dispatch_classifies_safe_retry_and_ambiguous_exception():
    job = Job(1, "lead", "sms", "+15555550123", "Test", "hello", None, 0, None, None)

    class RetryableProvider:
        def send_sms(self, trace, phone, body):
            raise ProviderError("twilio", "429", "rate limited", retryable=True)

    class UnexpectedProvider:
        def send_sms(self, trace, phone, body):
            raise ValueError("malformed successful response")

    trace = WorkflowTrace("worker", "test")
    assert dispatch_job(trace, job, RetryableProvider()).state == "retry"
    assert dispatch_job(trace, job, UnexpectedProvider()).state == "unknown"


def test_outbound_kill_switch_blocks_every_send_path(monkeypatch):
    """The switch must bite inside the provider, not at the call sites.

    The dashboard builds its own TwilioService for manual SMS, so a guard
    placed on the worker alone would leave that path able to send while
    outbound was supposed to be suspended.
    """
    from rpt_agent.services.provider_http import ProviderError
    from rpt_agent.services.twilio_service import TwilioService
    from rpt_agent.services.vapi_service import VapiService

    monkeypatch.setenv("OUTBOUND_ENABLED", "false")
    get_settings.cache_clear()
    trace = WorkflowTrace("test", "test")

    for service, call in (
        (TwilioService(), lambda s: s.send_sms(trace, "+15550000001", "hi")),
        (VapiService(), lambda s: s.create_call(trace, {})),
    ):
        with pytest.raises(ProviderError) as caught:
            call(service)
        assert caught.value.code == "outbound_disabled"

    monkeypatch.setenv("OUTBOUND_ENABLED", "true")
    get_settings.cache_clear()


def test_version_lookup_types_its_optional_parameter():
    """Guard the cast that keeps lead creation working.

    The optional cadence_version_id is None for the two commonest callers --
    creating a lead and restarting one from the board. Without ::bigint,
    Postgres cannot type the bare NULL and raises IndeterminateDatatype, so
    both paths return 500.

    Asserted against the SQL text rather than a live query because every other
    test here mocks the connection: a fake cursor accepts an untyped NULL
    happily, which is exactly how this reached production.
    """
    import inspect

    from rpt_agent import worker

    source = inspect.getsource(worker.materialize_cadence)
    version_query = source[source.index("select id from cadence_versions") :]
    version_query = version_query[: version_query.index("order by")]
    assert "%s::bigint is null" in version_query
    assert "id=%s::bigint" in version_query


def test_cadence_completion_does_not_depend_on_the_calendar():
    """The same rule must close a 13-minute run and a 13-day one.

    The previous condition required cadence_started_on + 14 days, which
    described the standard cadence rather than the one the lead is on. A
    compressed test run stayed 'active' with an empty schedule, and a real
    lead finishing on day 13 waited an extra day.

    That mattered beyond tidiness: activating a cadence version replans every
    active or paused lead, so a finished one would be dialled again from day 0.

    Asserted on the statement because the sweep is a single UPDATE against the
    database, and the point is precisely that it carries no time term.
    """
    import inspect

    from rpt_agent import worker

    source = inspect.getsource(worker.run_safety_checks)
    start = source.index("update leads l set status='closed_no_response'")
    statement = source[start : source.index("returning l.id", start)]

    # No calendar arithmetic of any kind: no day count, no now(), no current_date.
    assert "cadence_started_on" not in statement
    assert "current_date" not in statement
    assert "interval" not in statement

    # Complete exactly when the lead has events and none are outstanding.
    assert "exists(select 1 from outreach_events oe where oe.lead_id=l.id)" in statement
    assert "and oe.status in ('planned','in_flight','attempted')" in statement
    assert "l.cadence_state='active'" in statement


def test_call_sends_clinic_and_case_for_the_booking_agent():
    job = Job(7, "lead-7", "call", "+15555550123", "Test Patient", None, None, 0,
              "assistant", "phone", clinic="Laguna Niguel", case_name="knee",
              case_type="Physical Therapy", case_types_offered="Physical Therapy, Pelvic Health")
    sent = {}

    class Provider:
        def create_vapi_call(self, trace, payload):
            sent.update(payload)
            return "vapi-call-7"

    assert dispatch_job(WorkflowTrace("worker", "test"), job, Provider()).state == "accepted"
    values = sent["assistantOverrides"]["variableValues"]
    assert values["clinic_location"] == "Laguna Niguel" and values["case_name"] == "knee"
    assert values["lead_id"] == "lead-7" and values["outreach_event_id"] == "7"
    assert values["case_type"] == "Physical Therapy"
    assert values["case_types_offered"] == "Physical Therapy, Pelvic Health"
    # Elliot offers a live transfer only when the front desk is open (2026-10-29); default "no".
    assert values["front_desk_open"] == "no"


def test_call_sends_whether_the_front_desk_is_open():
    job = Job(8, "lead-8", "call", "+15555550123", "Test Patient", None, None, 0,
              "assistant", "phone", clinic="Dana Point", front_desk_open="yes")
    sent = {}

    class Provider:
        def create_vapi_call(self, trace, payload):
            sent.update(payload)
            return "vapi-call-8"

    dispatch_job(WorkflowTrace("worker", "test"), job, Provider())
    assert sent["assistantOverrides"]["variableValues"]["front_desk_open"] == "yes"


@pytest.mark.parametrize("on_file", ["yes", "no"])
def test_call_sends_whether_an_email_is_on_file(on_file):
    """Client, 2026-12-14: with "no" Elliot asks for the email before booking."""
    job = Job(9, "lead-9", "call", "+15555550123", "Test Patient", None, None, 0,
              "assistant", "phone", email_on_file=on_file)
    sent = {}

    class Provider:
        def create_vapi_call(self, trace, payload):
            sent.update(payload)
            return "vapi-call-9"

    dispatch_job(WorkflowTrace("worker", "test"), job, Provider())
    assert sent["assistantOverrides"]["variableValues"]["email_on_file"] == on_file


def test_claim_reads_the_lead_email_for_email_on_file():
    import inspect

    from rpt_agent import worker

    source = inspect.getsource(worker.claim_jobs)
    assert "l.email" in source and 'email_on_file="yes" if (context["email"] or "").strip()' in source
    # A job built anywhere else keeps today's behaviour: never ask.
    assert Job(1, "l", "call", "+1", "n", None, None, 0, "a", "p").email_on_file == "yes"


def test_claim_reads_the_clinic_holidays_for_the_front_desk():
    import inspect

    from rpt_agent import worker

    source = inspect.getsource(worker.claim_jobs)
    assert "ps.holidays" in source and "front_desk_open=front_desk_open_word(" in source


def test_claim_never_texts_a_calls_only_lead():
    """Staff chose "Continue with calls only" (a landline, 2026-10-21): no text may be claimed."""
    assert "not l.sms_disabled" in " ".join(CLAIM_SQL.split())


def test_a_refused_text_becomes_a_text_review_with_twilios_code():
    from rpt_agent.worker import Job, _dispatch_review

    job = Job(9, "lead-1", "sms", "+15550000000", "Asha", "Hi", None, 0, None, None)
    review = _dispatch_review(job, "failed", "twilio returned HTTP 400 (Twilio error 21614)")
    assert review["code"] == "sms_failed" and review["details"]["error_code"] == "21614"
    assert review["outreach_event_id"] == 9
    call = Job(10, "lead-1", "call", "+15550000000", "Asha", None, None, 3, None, None)
    assert _dispatch_review(call, "failed", "vapi returned HTTP 400")["code"] == "call_failed"
    assert _dispatch_review(call, "unknown", "timed out")["code"] == "dispatch_unconfirmed"


class _HoldConn:
    def __init__(self):
        self.calls = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))
        conn = self

        class _Rows:
            def fetchall(self):
                return [{"id": 1}] if "set status='skipped'" in conn.calls[-1][0] else []

            def fetchone(self):
                return None

        return _Rows()


def _hold_settings(**overrides):
    base = {"sms_agent_enabled": True, "sms_agent_test_leads_only": True, "test_mode": True,
            "cadence_hold_after_text_hours": 24, "cadence_hold_after_text_test_minutes": 10}
    return get_settings().model_copy(update={**base, **overrides})


def test_texting_hold_skips_due_steps_with_its_own_reason():
    """Emma's test (2026-11-13): no cadence call or text while the patient texts with Elliot."""
    from datetime import timedelta

    from rpt_agent.worker import TEXTING_HOLD_REASON, TEXTING_HOLD_SQL, skip_steps_held_by_texting

    conn = _HoldConn()
    assert skip_steps_held_by_texting(conn, _hold_settings()) == [{"id": 1}]
    (sql, params), = conn.calls
    assert sql == TEXTING_HOLD_SQL
    assert params == {"reason": TEXTING_HOLD_REASON, "all_leads": False, "test_mode": True,
                      "hold": timedelta(hours=24), "test_hold": timedelta(minutes=10)}
    flat = " ".join(TEXTING_HOLD_SQL.split())
    # Skipped (never sent later), only due planned steps, any lead on the phone, the patient's texts.
    assert "set status='skipped'" in flat and "oe.status='planned' and oe.scheduled_for<=now()" in flat
    assert "peer.phone_e164=l.phone_e164 and sm.direction='inbound'" in flat
    # Pause, review, opt-outs, calls only and suppression keep their own rule and reason.
    for rule in ("l.cadence_state='active'", "not l.needs_review", "not l.call_opt_out",
                 "not l.sms_opt_out", "not l.sms_disabled", "suppressed_numbers"):
        assert rule in flat


@pytest.mark.parametrize("overrides", [
    {"sms_agent_enabled": False},
    {"cadence_hold_after_text_hours": 0, "cadence_hold_after_text_test_minutes": 0},
])
def test_no_texting_hold_without_elliot_or_when_set_to_zero(overrides):
    from rpt_agent.worker import skip_steps_held_by_texting

    conn = _HoldConn()
    assert skip_steps_held_by_texting(conn, _hold_settings(**overrides)) == []
    assert conn.calls == []


def test_texting_hold_runs_before_the_claim_in_the_same_transaction(monkeypatch):
    from contextlib import contextmanager

    from rpt_agent import worker

    conn = _HoldConn()

    @contextmanager
    def fake_transaction():
        yield conn

    monkeypatch.setattr(worker, "transaction", fake_transaction)
    monkeypatch.setattr(worker, "get_settings", lambda: _hold_settings())
    assert worker.claim_jobs(WorkflowTrace("worker", "test")) == []
    sqls = [sql for sql, _ in conn.calls]
    assert sqls.index(worker.TEXTING_HOLD_SQL) < sqls.index(worker.CLAIM_SQL)


def test_settings_hold_defaults():
    settings = Settings(_env_file=None)
    assert settings.cadence_hold_after_text_hours == 24
    assert settings.cadence_hold_after_text_test_minutes == 10


# --- Database outage: wait and re-take the lock in-process (no crash loop, 2026-12-01) ---


class _Stop(BaseException):
    """Ends the worker's endless loop from a fake sleep."""


class _OutageLockConnection:
    """Lock connection that can lose the server: every query then raises OperationalError."""

    def __init__(self, acquired=True):
        self.acquired = acquired
        self.dead = False
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.closed = True
        return False

    def execute(self, query, params=None):
        import psycopg

        if self.dead:
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return _Result(one=(self.acquired,))


def _run_worker_main(monkeypatch, connects, *, on_tick=None, ticks_before_stop=3, pool_checks=None):
    """Run worker.main() with scripted psycopg.connect results; returns (ticks, sleeps).

    Each tick records whether the newest lock connection was alive and holding the lock.
    """
    import psycopg

    from rpt_agent import locked_loop, worker

    script = list(connects)
    opened: list[_OutageLockConnection] = []
    ticks: list[bool] = []
    sleeps: list[float] = []
    pool_checks = pool_checks if pool_checks is not None else []

    def connect(*_args, **_kwargs):
        item = script.pop(0)
        if item == "down":
            raise psycopg.OperationalError("connection refused")
        if item == "busy":
            item = _OutageLockConnection(acquired=False)
        opened.append(item)
        return item

    def tick():
        held = bool(opened) and opened[-1].acquired and not opened[-1].dead and not opened[-1].closed
        ticks.append(held)
        if on_tick:
            on_tick(len(ticks), opened)

    def sleep(seconds):
        sleeps.append(seconds)
        if len(ticks) >= ticks_before_stop:
            raise _Stop

    settings = get_settings().model_copy(update={"worker_poll_seconds": 1})
    monkeypatch.setattr(worker, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(type(settings), "runtime_errors", lambda *_a, **_k: [])
    monkeypatch.setattr(worker.psycopg, "connect", connect)
    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.setattr(locked_loop.time, "sleep", sleep)
    monkeypatch.setattr(locked_loop, "_check_pool", lambda _logger: pool_checks.append(len(ticks)))
    with pytest.raises(_Stop):
        worker.main()
    return ticks, sleeps


def test_worker_waits_for_database_at_start_instead_of_crashing(monkeypatch, caplog):
    """Demo outage 2026-12-01: the worker crash-looped 11 times while the database was down."""
    from rpt_agent.locked_loop import DB_WAIT_FIRST_SECONDS

    with caplog.at_level("WARNING"):
        ticks, sleeps = _run_worker_main(
            monkeypatch, ["down", "down", _OutageLockConnection()], ticks_before_stop=1
        )
    assert ticks == [True]  # no tick before the lock was held
    assert sleeps[:2] == [DB_WAIT_FIRST_SECONDS, DB_WAIT_FIRST_SECONDS * 2]
    waits = [r for r in caplog.records if getattr(r, "event", None) == "worker_waiting_for_database"]
    assert len(waits) == 1  # one warning per outage, not per retry
    assert "connection refused" not in waits[0].getMessage()


def test_worker_lost_lock_connection_stops_ticks_until_relocked(monkeypatch):
    first, second = _OutageLockConnection(), _OutageLockConnection()

    def lose_database(n, opened):
        if n == 1:
            opened[-1].dead = True  # the database goes away after the first tick

    ticks, sleeps = _run_worker_main(
        monkeypatch, [first, "down", second], on_tick=lose_database, ticks_before_stop=3
    )
    # Every tick ran while the newest lock connection was alive and held the lock.
    assert ticks == [True, True, True]
    assert first.closed
    # After the loss: wait 5 s, still down, wait 10 s, then re-locked on the second connection.
    assert 5.0 in sleeps and 10.0 in sleeps
    assert sleeps.index(5.0) < sleeps.index(10.0)


def test_worker_backoff_is_capped(monkeypatch):
    from rpt_agent.locked_loop import DB_WAIT_MAX_SECONDS

    ticks, sleeps = _run_worker_main(
        monkeypatch, ["down"] * 7 + [_OutageLockConnection()], ticks_before_stop=1
    )
    assert sleeps[:7] == [5.0, 10.0, 20.0, 40.0, 60.0, 60.0, 60.0]
    assert max(sleeps) == DB_WAIT_MAX_SECONDS
    assert ticks == [True]


def test_worker_still_exits_when_another_worker_holds_the_lock(monkeypatch):
    from rpt_agent import locked_loop, worker

    ran, slept = [], []
    settings = get_settings()
    monkeypatch.setattr(worker, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(type(settings), "runtime_errors", lambda *_a, **_k: [])
    monkeypatch.setattr(worker.psycopg, "connect", lambda *_a, **_k: _OutageLockConnection(acquired=False))
    monkeypatch.setattr(worker, "run_tick", lambda: ran.append(1))
    monkeypatch.setattr(locked_loop.time, "sleep", slept.append)
    with pytest.raises(RuntimeError, match="another cadence worker"):
        worker.main()
    assert ran == [] and slept == []


def test_worker_stop_signal_exits_while_waiting_for_database(monkeypatch):
    import psycopg

    from rpt_agent import locked_loop, worker

    def interrupted(_seconds):
        raise KeyboardInterrupt

    def down(*_a, **_k):
        raise psycopg.OperationalError("connection refused")

    settings = get_settings()
    monkeypatch.setattr(worker, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    monkeypatch.setattr(type(settings), "runtime_errors", lambda *_a, **_k: [])
    monkeypatch.setattr(worker.psycopg, "connect", down)
    monkeypatch.setattr(locked_loop.time, "sleep", interrupted)
    with pytest.raises(KeyboardInterrupt):
        worker.main()


@pytest.mark.parametrize("module_name,tick_name,enabled_flag", [
    ("keap_sync_worker", "run_keap_sync_tick", "keap_sync_enabled"),
    ("sms_agent_worker", "run_tick", "sms_agent_enabled"),
])
def test_other_singleton_workers_wait_for_database_at_start(monkeypatch, module_name, tick_name,
                                                             enabled_flag):
    """keap-worker and sms-agent-worker had the same crash loop: they now share the waiting loop."""
    import importlib

    import psycopg

    from rpt_agent import locked_loop

    module = importlib.import_module(f"rpt_agent.{module_name}")
    script = ["down", _OutageLockConnection()]
    ticks: list[int] = []
    sleeps: list[float] = []

    def connect(*_a, **_k):
        item = script.pop(0)
        if item == "down":
            raise psycopg.OperationalError("connection refused")
        return item

    def sleep(seconds):
        sleeps.append(seconds)
        if ticks:
            raise _Stop

    settings = get_settings().model_copy(update={
        enabled_flag: True, "supabase_db_url": "postgresql://example"})
    monkeypatch.setattr(module, "configure_logging", lambda *_a, **_k: None)
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(type(settings), "runtime_errors", lambda *_a, **_k: [])
    monkeypatch.setattr(module.psycopg, "connect", connect)
    monkeypatch.setattr(module, tick_name, lambda *_a, **_k: ticks.append(1) or {"processed": 0, "stuck": 0})
    monkeypatch.setattr(module, "write_heartbeat", lambda **_k: None)
    if hasattr(module, "ProviderClients"):
        monkeypatch.setattr(module, "ProviderClients", lambda *_a, **_k: object())
    monkeypatch.setattr(locked_loop.time, "sleep", sleep)
    monkeypatch.setattr(locked_loop, "_check_pool", lambda _logger: None)
    with pytest.raises(_Stop):
        module.main()
    assert sleeps[0] == 5.0  # waited instead of crashing
    assert script == [] and ticks == [1]  # then took the lock and ticked


def test_worker_waits_out_its_own_stale_lock_after_an_outage(monkeypatch):
    """Review 2026-12-01: after a network drop the server may still hold our dead session's lock.
    While already waiting, a busy lock is another wait (pg_try_advisory_lock is atomic), not an exit."""
    first = _OutageLockConnection()
    pool_checks: list[int] = []

    def lose_database(n, opened):
        if n == 1:
            opened[-1].dead = True

    ticks, sleeps = _run_worker_main(
        monkeypatch, [first, "busy", "busy", _OutageLockConnection()], on_tick=lose_database,
        ticks_before_stop=2, pool_checks=pool_checks,
    )
    assert ticks == [True, True]  # no tick while the lock was busy
    assert [x for x in sleeps if x >= 5.0][:3] == [5.0, 10.0, 20.0]
    assert pool_checks == [1]  # pooled connections checked once the lock is back, before tick 2


def test_lock_busy_at_first_start_still_stops_the_process():
    from rpt_agent.locked_loop import LockBusy, run_locked_loop

    @contextmanager
    def busy():
        raise LockBusy("another cadence worker already owns the worker lock")
        yield  # pragma: no cover

    ticks, sleeps = [], []
    with pytest.raises(LockBusy):
        run_locked_loop(busy, lambda: ticks.append(1), 1, service="worker",
                        logger=logging.getLogger("t"), sleep=sleeps.append)
    assert ticks == [] and sleeps == []


def test_lock_connections_use_tcp_keepalives(monkeypatch):
    from rpt_agent import keap_sync_worker, sms_agent_worker
    from rpt_agent.locked_loop import LOCK_KEEPALIVES

    for module, helper in [(keap_sync_worker, keap_sync_worker.keap_worker_lock),
                           (sms_agent_worker, sms_agent_worker.sms_agent_worker_lock),
                           (None, cadence_worker_lock)]:
        seen = {}

        def connect(*_a, seen=seen, **kwargs):
            seen.update(kwargs)
            return _LockConnection()

        monkeypatch.setattr("psycopg.connect", connect)
        with helper("postgresql://example", 5):
            pass
        assert LOCK_KEEPALIVES.items() <= seen.items()


def test_pool_checks_connections_on_checkout(monkeypatch):
    """Connections pooled before an outage are dead after it; the pool tests each on checkout."""
    from psycopg_pool import ConnectionPool

    from rpt_agent import db

    captured = {}
    monkeypatch.setattr(db, "ConnectionPool", type("P", (), {
        "check_connection": ConnectionPool.check_connection,
        "__init__": lambda self, **kw: captured.update(kw)}))
    settings = get_settings().model_copy(update={"supabase_db_url": "postgresql://example"})
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    db.get_pool.cache_clear()
    try:
        db.get_pool()
    finally:
        db.get_pool.cache_clear()
    assert captured["check"] is ConnectionPool.check_connection
