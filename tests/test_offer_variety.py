"""Offers spread over therapists (owner's test call, 2026-12-10): with no therapist asked for, the
three times offered were two of Prajna's and one other, while other therapists were free. Now the
earliest time of each different therapist comes first (up to three therapists); a second time from
the same therapist only makes up the count. A named therapist gets their own nearest times, and a
gender gets different therapists of that gender. Voice only (`spread`): the SMS agent keeps the
earliest times in order, as its "anything else?" search starts after the last time it listed
(breaker 2026-12-10). No database."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from rpt_agent.config import get_settings
from rpt_agent.observability import WorkflowTrace
from rpt_agent.services import slot_booking

LA = ZoneInfo("America/Los_Angeles")
PRAJNA, CHRISTINA, BYRON, DANIEL, JOSEPH = 21, 22, 23, 24, 25
PEOPLE = {PRAJNA: ("Prajna Acharya", "female"), CHRISTINA: ("Christina Lee", "female"),
          BYRON: ("Byron Cole", "male"), DANIEL: ("Daniel Park", "male"),
          JOSEPH: ("Joseph Hart", "male")}


def context(people=tuple(PEOPLE)):
    return slot_booking.BookingContext(
        lead={"id": "lead-1", "practice_id": 1, "location": "Dana Point"},
        location={"id": 2, "name": "Dana Point", "timezone": "America/Los_Angeles"},
        case_type={"id": 1, "name": "Physical Therapy Evaluation", "duration_minutes": 60},
        clinicians=[{"id": tid, "display_name": PEOPLE[tid][0], "credentials": "PT",
                     "gender": PEOPLE[tid][1]} for tid in people],
        now_local=datetime(2026, 11, 29, 9, 0, tzinfo=LA),
        settings=get_settings(),
    )


def slot(tid, day, hour, minute=0):
    local = datetime(2026, 12, day, hour, minute, tzinfo=LA)
    return {"id": tid * 100000 + day * 10000 + hour * 100 + minute, "clinician_id": tid,
            "local_date": local.date(), "local_time": local.time(),
            "start_utc": local.astimezone(UTC), "end_utc": (local + timedelta(hours=1)).astimezone(UTC),
            "timezone": "America/Los_Angeles", "display_name": PEOPLE[tid][0], "stride_user_id": tid}


class SlotsConn:
    """Answers search_slots' query the way the SQL would: the pool, the earliest start, the days,
    each therapist's first `per_therapist` rows, by time then name, at most 60."""

    def __init__(self, rows):
        self.rows, self.caps = rows, []

    def execute(self, sql, params=None):
        conn = self

        class Rows:
            def fetchall(self):
                if "from availability_slots s" not in sql:
                    return []
                ids, earliest, start, end, cap = params[2], params[3], params[4], params[5], params[-1]
                conn.caps.append(cap)
                found = sorted((r for r in conn.rows if r["clinician_id"] in ids
                                and r["start_utc"] >= earliest and start <= r["local_date"] <= end),
                               key=lambda r: (r["start_utc"], r["display_name"]))
                kept, count = [], {}
                for r in found:
                    count[r["clinician_id"]] = count.get(r["clinician_id"], 0) + 1
                    if count[r["clinician_id"]] <= cap:
                        kept.append(r)
                return kept[:60]

            def fetchone(self):
                return None

        return Rows()


# The owner's call: Prajna has the two earliest times, then Christina, Byron, Daniel.
CALL = [slot(PRAJNA, 7, 15), slot(PRAJNA, 7, 15, 30), slot(PRAJNA, 8, 9),
        slot(CHRISTINA, 8, 16), slot(BYRON, 9, 12), slot(DANIEL, 10, 10), slot(JOSEPH, 11, 8)]


def offer(rows, clinician_name=None, spread=True):
    """The search a voice call makes (find_slots with spread, as the find-slots route sends it)."""
    conn = SlotsConn(rows)
    reply = slot_booking.find_slots_readonly(WorkflowTrace("t", "test"), conn, context(),
                                             when="earliest", clinician_name=clinician_name,
                                             spread=spread)
    return reply, conn


def test_no_preference_offers_the_earliest_time_of_three_different_therapists():
    reply, conn = offer(CALL)
    assert reply.startswith("OPENINGS")
    assert "3:00 PM with Prajna Acharya" in reply
    assert "4:00 PM with Christina Lee" in reply and "12:00 PM with Byron Cole" in reply
    assert "3:30 PM" not in reply and reply.count("Prajna") == 1
    # Earliest first.
    assert reply.index("Prajna") < reply.index("Christina") < reply.index("Byron")
    assert conn.caps == [slot_booking.SPREAD_ROWS_PER_THERAPIST]


def test_a_second_time_from_the_same_therapist_only_makes_up_the_count():
    reply, _ = offer([slot(PRAJNA, 7, 15), slot(PRAJNA, 7, 15, 30), slot(PRAJNA, 8, 9),
                      slot(BYRON, 9, 12)])
    assert "3:00 PM with Prajna" in reply and "3:30 PM with Prajna" in reply
    assert "12:00 PM with Byron Cole" in reply and "9:00 AM" not in reply


def test_a_therapist_with_many_early_times_cannot_hide_the_others():
    """Prajna's 60 earliest times would have filled the 60 rows read."""
    busy = [slot(PRAJNA, day, hour) for day in range(1, 11) for hour in range(8, 14)]
    reply, _ = offer(busy + [slot(CHRISTINA, 11, 9), slot(BYRON, 11, 10)])
    assert "Christina Lee" in reply and "Byron Cole" in reply and reply.count("Prajna") == 1


def test_two_therapists_at_the_same_time_are_offered_once():
    reply, _ = offer([slot(PRAJNA, 7, 15), slot(CHRISTINA, 7, 15), slot(CHRISTINA, 8, 16),
                      slot(BYRON, 9, 12)])
    assert reply.count("3:00 PM") == 1
    assert "4:00 PM with Christina Lee" in reply and "Byron Cole" in reply


def test_a_named_therapist_gets_their_own_nearest_times():
    reply, _ = offer(CALL, clinician_name="Prajna")
    assert "3:00 PM" in reply and "3:30 PM" in reply and "9:00 AM" in reply
    assert "Christina" not in reply and "Byron" not in reply


def test_a_gender_gets_different_therapists_of_that_gender():
    reply, _ = offer(CALL, clinician_name="male")
    assert "with a male therapist" in reply
    assert "Byron Cole" in reply and "Daniel Park" in reply and "Joseph Hart" in reply
    assert "Prajna" not in reply and "Christina" not in reply


def test_the_staff_calendar_still_lists_every_time_in_order():
    conn = SlotsConn(CALL)
    ctx = context()
    rows = slot_booking.search_slots(conn, ctx, start=ctx.now_local.date(),
                                     end=ctx.now_local.date() + timedelta(days=13),
                                     clinician_ids=list(PEOPLE), limit=60)
    assert [r["id"] for r in rows] == [r["id"] for r in CALL]
    assert conn.caps == [60]


def test_other_times_after_a_taken_time_are_spread_too(monkeypatch):
    import contextlib
    conn = SlotsConn(CALL)
    monkeypatch.setattr(slot_booking, "transaction", lambda: contextlib.nullcontext(conn))
    ctx = context()
    reply = slot_booking.alternatives(WorkflowTrace("t", "test"), ctx, None, ctx.now_local.date(),
                                      spread=True)
    assert reply.count("Prajna") == 1 and "Christina Lee" in reply and "Byron Cole" in reply
    # The SMS agent's other times stay in order.
    text = slot_booking.alternatives(WorkflowTrace("t", "test"), context(), None,
                                     ctx.now_local.date())
    assert text.count("Prajna") == 3 and "Christina" not in text


# The breaker's case: Prajna Mon 9:00, 9:30, 10:00; Christina Mon 11:00; Byron Tue 9:00.
PAGING = [slot(PRAJNA, 7, 9), slot(PRAJNA, 7, 9, 30), slot(PRAJNA, 7, 10), slot(CHRISTINA, 7, 11),
          slot(BYRON, 8, 9)]


def sms_search(rows, **kwargs):
    """The SMS agent's find_times search (sms_agent_tools: same_day_first, forward_first, no
    spread), on a fresh context as each tool call loads one."""
    return slot_booking.find_slots_readonly(WorkflowTrace("t", "test"), SlotsConn(rows), context(),
                                            same_day_first=True, forward_first=True, **kwargs)


def test_sms_anything_else_shows_every_open_time_once():
    from datetime import date, time
    first = sms_search(PAGING, when="earliest")
    assert first.startswith("OPENINGS")
    assert "9:00 AM" in first and "9:30 AM" in first and "10:00 AM" in first
    assert "Christina" not in first and "Byron" not in first
    # "Anything else?": after the last time listed, on its day.
    more = sms_search(PAGING, when="specific_date", specific_date=date(2026, 12, 7),
                      after=time(10, 0))
    assert "11:00 AM with Christina Lee" in more
    assert "Prajna" not in more and not more.startswith(("NO_OPENINGS", "NOTHING_IN_RANGE"))


def test_the_voice_find_slots_route_asks_for_spread_offers(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from rpt_agent.routes import booking_tools

    seen = {}

    class Trace:
        def complete(self):
            pass

    async def authenticated(request, name):
        return Trace(), SimpleNamespace(tool_call_id="tc-1", call_id="call-1", arguments={
            "when": "earliest", "lead_id": "00000000-0000-0000-0000-000000000001"})

    def find_slots(trace, **kwargs):
        seen.update(kwargs)
        return "OPENINGS"

    monkeypatch.setattr(booking_tools, "authenticated_tool_request", authenticated)
    monkeypatch.setattr(booking_tools, "find_slots", find_slots)
    asyncio.run(booking_tools.find_slots_tool(None))
    assert seen["spread"] is True
