"""SMS "anything else?" (owner, 2026-11-29; round-3 check c12 / c13): the search starts after the last
time already offered on that day, so the rest of the day (Fri Dec 4 10:00 AM, Sat Dec 5 afternoon)
comes before later days. find_times after_time -> slot_booking `after` -> BookingContext.offered_until.
The voice agent never passes it: without it every search is as before. No database."""

from datetime import UTC, date, datetime, timedelta
from datetime import time as clock_time
from zoneinfo import ZoneInfo

import pytest
from test_therapist_elsewhere import context

from rpt_agent.config import get_settings
from rpt_agent.observability import WorkflowTrace
from rpt_agent.services import slot_booking, sms_agent_tools

LA = ZoneInfo("America/Los_Angeles")


class SlotsConn:
    """Answers search_slots' query with the rows the SQL would keep for its earliest start."""

    def __init__(self, rows):
        self.rows, self.earliest = rows, []

    def execute(self, sql, params=None):
        conn = self

        class Rows:
            def fetchall(self):
                if "from availability_slots s" not in sql:
                    return []
                earliest, start, end = params[3], params[4], params[5]
                conn.earliest.append(earliest)
                return [r for r in conn.rows
                        if r["start_utc"] >= earliest and start <= r["local_date"] <= end]

            def fetchone(self):
                return None

        return Rows()


def slot(day, hour, minute=0, who="Thao Nguyen"):
    local = datetime(2026, 12, day, hour, minute, tzinfo=LA)
    return {"id": day * 10000 + hour * 100 + minute, "clinician_id": 14, "local_date": local.date(),
            "local_time": local.time(), "start_utc": local.astimezone(UTC),
            "end_utc": (local + timedelta(hours=1)).astimezone(UTC), "timezone": "America/Los_Angeles",
            "display_name": who, "stride_user_id": 1}


FRIDAY = [slot(4, 9), slot(4, 9, 30), slot(4, 10), slot(4, 11), slot(5, 8)]


def offer(after=None, when="specific_date", day=date(2026, 12, 4)):
    ctx = context()
    conn = SlotsConn(FRIDAY)
    reply = slot_booking.find_slots_readonly(
        WorkflowTrace("t", "test"), conn, ctx, when=when, specific_date=day, after=after)
    return reply, ctx, conn


def test_anything_else_offers_the_rest_of_that_day_first():
    reply, ctx, _ = offer(after=clock_time(9, 30))
    assert ctx.offered_until == datetime(2026, 12, 4, 9, 30, tzinfo=LA)
    assert reply.startswith("OPENINGS")
    assert "10:00 AM" in reply and "11:00 AM" in reply
    assert "9:00 AM" not in reply and "9:30 AM" not in reply


def test_without_after_the_search_is_as_before():
    """What voice (and every other SMS search) sends: no cut-off, the first times of the day."""
    reply, ctx, conn = offer()
    assert ctx.offered_until is None
    assert "9:00 AM" in reply and "9:30 AM" in reply
    assert all(earliest <= datetime(2026, 12, 4, 0, 0, tzinfo=UTC) for earliest in conn.earliest)


def test_after_the_last_time_of_the_day_gives_the_next_days():
    reply, _, _ = offer(after=clock_time(11, 0))
    assert "Saturday, December 5" in reply and "Friday, December 4" not in reply


def test_after_time_needs_a_specific_date():
    with pytest.raises(ValueError, match="BAD_AFTER_TIME"):
        offer(after=clock_time(9, 30), when="earliest", day=None)


def test_sms_find_times_reads_after_time():
    assert sms_agent_tools._parse_after("9:30 AM") == clock_time(9, 30)
    assert sms_agent_tools._parse_after(None) is None and sms_agent_tools._parse_after(" ") is None
    with pytest.raises(ValueError, match="BAD_AFTER_TIME"):
        sms_agent_tools._parse_after("half nine")


def test_live_and_test_chat_pass_after_to_the_engine(monkeypatch):
    seen = {}

    def find_slots(trace, **kwargs):
        seen.update(kwargs)
        return "OPENINGS: ..."

    monkeypatch.setattr(slot_booking, "find_slots", find_slots)
    tools = sms_agent_tools.LiveTools.__new__(sms_agent_tools.LiveTools)
    tools.trace, tools.lead_id, tools.conversation = WorkflowTrace("t", "test"), "lead-1", "sms:x"
    tools.settings, tools.providers, tools.history = get_settings(), None, []
    tools._find_times(when="specific_date", specific_date="2026-12-04", after=clock_time(9, 30))
    assert seen["after"] == clock_time(9, 30)
    tools._find_times(when="earliest")
    assert seen["after"] is None


# --- nothing in the range asked: on or after the day asked first (SMS only, owner 2026-11-29) ------

def far_slot(month, day, hour):
    local = datetime(2026 if month == 12 else 2027, month, day, hour, tzinfo=LA)
    return {**slot(1, 8), "id": month * 10000 + day * 100 + hour, "local_date": local.date(),
            "local_time": local.time(), "start_utc": local.astimezone(UTC),
            "end_utc": (local + timedelta(hours=1)).astimezone(UTC)}


# Round-3 check c11: the week of Dec 21 had nothing; Dec 1 (before) and Jan 12 (after the default
# window, inside the booking range) are open.
BEFORE_AND_AFTER = [far_slot(12, 1, 9), far_slot(1, 12, 9)]


def nothing_on_dec_21(**options):
    ctx = context()
    return slot_booking.find_slots_readonly(
        WorkflowTrace("t", "test"), SlotsConn(BEFORE_AND_AFTER), ctx, when="specific_date",
        specific_date=date(2026, 12, 21), **options)


def test_default_fallback_is_unchanged_nearest_from_today():
    """What voice gets (no option): exactly the reply from before, the nearest times from today."""
    reply = nothing_on_dec_21()
    assert reply.startswith("NOTHING_IN_RANGE: no Physical Therapy Evaluation at Dana Point "
                            "openings for that time or later. Nearest openings: (1) Tuesday, "
                            "December 1 (2026-12-01) at 9:00 AM with Thao Nguyen. ")
    assert "January" not in reply and "on or after the day asked" not in reply
    assert reply == nothing_on_dec_21(forward_first=False)


def test_sms_fallback_looks_on_or_after_the_day_asked_first():
    reply = nothing_on_dec_21(forward_first=True)
    assert reply.startswith("NOTHING_IN_RANGE: no Physical Therapy Evaluation at Dana Point "
                            "openings for that time. Next openings: (1) Tuesday, January 12 "
                            "(2027-01-12)")
    assert "December 1 " not in reply


def test_sms_fallback_says_so_when_only_earlier_times_are_open():
    ctx = context()
    reply = slot_booking.find_slots_readonly(
        WorkflowTrace("t", "test"), SlotsConn([far_slot(12, 1, 9)]), ctx, when="specific_date",
        specific_date=date(2026, 12, 21), forward_first=True)
    assert reply.startswith("NOTHING_IN_RANGE: no Physical Therapy Evaluation at Dana Point "
                            "openings on or after the day asked. Say there is nothing that day "
                            "or later; the nearest openings are before it: (1) Tuesday, December 1")


def test_sms_tools_turn_it_on(monkeypatch):
    seen = {}
    monkeypatch.setattr(slot_booking, "find_slots",
                        lambda trace, **kwargs: seen.update(kwargs) or "OPENINGS: ...")
    tools = sms_agent_tools.LiveTools.__new__(sms_agent_tools.LiveTools)
    tools.trace, tools.lead_id, tools.conversation = WorkflowTrace("t", "test"), "lead-1", "sms:x"
    tools.settings, tools.providers, tools.history = get_settings(), None, []
    tools._find_times(when="earliest")
    assert seen["forward_first"] is True


def test_booking_given_up_again_still_gives_the_front_desk_phone():
    """A second failed booking after the front desk already has it: the reply carries the front desk
    phone, like every ALREADY_HANDED_OFF reply (round 5 check, 2026-11-29)."""
    from types import SimpleNamespace

    from rpt_agent.services.sms_agent_tools import ToolResult, _BaseTools

    fake = SimpleNamespace(
        failures_here={"NOT_CONFIRMED": 1}, _earlier_failures=lambda code: 0,
        trace=SimpleNamespace(log=lambda *a, **k: None),
        hand_off=lambda **k: SimpleNamespace(code="ALREADY_HANDED_OFF"),
        _front_desk_phone=lambda: "(949) 276-5401")
    result = _BaseTools._stop_repeated_failure(
        fake, ToolResult("NOT_CONFIRMED: the patient has not said yes.", "book", "x"))
    assert result.output.startswith("ALREADY_HANDED_OFF: booking by text failed again")
    assert "(949) 276-5401" in result.output
