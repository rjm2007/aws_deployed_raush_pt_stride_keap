"""Front desk open now? (services/front_desk.py, owner 2026-10-29): Elliot offers a live transfer
only while the lead's clinic's front desk is open, with 10 minutes' margin before closing.

Since 2026-11-26 hours, margin and time zone are the clinic's own database row (migration 059): these
run on tests/clinic_fixture.py (migration 059's values) in Pacific time, as the original tests did."""

from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import clinic_fixture
import pytest

from rpt_agent.services import front_desk as fd

DIRECTORY = clinic_fixture.directory("America/Los_Angeles")


def front_desk_open(location, now, holidays=None):
    """The lead's clinic as the worker picks it: by name, else the default clinic (database)."""
    return fd.front_desk_open(DIRECTORY.clinic_or_default(location), now, holidays)


def front_desk_open_word(location, now, holidays=None):
    return fd.front_desk_open_word(DIRECTORY.clinic_or_default(location), now, holidays)

PT = ZoneInfo("America/Los_Angeles")


def at(text: str) -> datetime:
    """A clinic wall time ("2026-10-30 07:00") as an aware moment, converted to UTC like `now`."""
    return datetime.fromisoformat(text).replace(tzinfo=PT).astimezone(ZoneInfo("UTC"))


@pytest.mark.parametrize("location", ["Laguna Niguel", "Dana Point", "dana point office"])
@pytest.mark.parametrize(("when", "open_"), [
    ("2026-10-30 06:59", False),  # Friday, before opening
    ("2026-10-30 07:00", True),
    ("2026-10-30 18:49", True),
    ("2026-10-30 18:50", False),  # last 10 minutes before 19:00
    ("2026-10-31 07:00", True),   # Saturday
    ("2026-10-31 13:19", True),
    ("2026-10-31 13:20", False),  # Saturday closes 13:30
    ("2026-11-01 10:00", False),  # Sunday
])
def test_laguna_niguel_and_dana_point_hours(location, when, open_):
    assert front_desk_open(location, at(when)) is open_


@pytest.mark.parametrize(("when", "open_"), [
    ("2026-10-30 16:49", True),
    ("2026-10-30 16:50", False),  # Mission Viejo closes 17:00 on weekdays
    ("2026-10-31 09:00", False),  # and on Saturday
])
def test_mission_viejo_hours(when, open_):
    assert front_desk_open("Mission Viejo", at(when)) is open_


@pytest.mark.parametrize("location", [None, "", "Irvine"])
def test_unknown_location_uses_laguna_niguel_hours(location):
    assert front_desk_open(location, at("2026-10-30 18:00")) is True
    assert front_desk_open(location, at("2026-10-31 13:00")) is True
    assert front_desk_open(location, at("2026-10-31 13:25")) is False


def test_daylight_saving_ends_1_november_2026():
    # PDT (UTC-7) before, PST (UTC-8) after: 18:45 Monday 2 Nov is 02:45 UTC on 3 Nov.
    assert front_desk_open("Laguna Niguel", datetime.fromisoformat("2026-11-03T02:45:00+00:00")) is True
    assert front_desk_open("Laguna Niguel", datetime.fromisoformat("2026-11-03T02:55:00+00:00")) is False
    # 07:00 PST = 15:00 UTC; 14:30 UTC is still 06:30 there.
    assert front_desk_open("Laguna Niguel", datetime.fromisoformat("2026-11-02T14:30:00+00:00")) is False
    assert front_desk_open("Laguna Niguel", datetime.fromisoformat("2026-11-02T15:00:00+00:00")) is True
    # Saturday 31 Oct, still PDT: 13:15 local is 20:15 UTC.
    assert front_desk_open("Dana Point", datetime.fromisoformat("2026-10-31T20:15:00+00:00")) is True


def test_clinic_holidays_close_it_and_an_early_close_shortens_the_day():
    holidays = ["2026-11-26", {"date": "2026-12-24", "close": "12:00"},
                {"date": "2026-10-31", "close": "15:00"}]
    assert front_desk_open("Laguna Niguel", at("2026-11-26 10:00"), holidays) is False
    assert front_desk_open("Laguna Niguel", at("2026-12-24 11:49"), holidays) is True
    assert front_desk_open("Laguna Niguel", at("2026-12-24 11:50"), holidays) is False
    # A holiday close later than the desk's own (Saturday 13:30) never lengthens the day.
    assert front_desk_open("Laguna Niguel", at("2026-10-31 14:00"), holidays) is False


def test_the_call_variable_is_yes_or_no():
    assert front_desk_open_word("Laguna Niguel", at("2026-10-30 10:00")) == "yes"
    assert front_desk_open_word("Laguna Niguel", at("2026-11-01 10:00")) == "no"


# --- from the database (owner, 2026-11-26) ---------------------------------------------------------

def test_hours_and_margin_are_the_clinics_own_row():
    laguna = DIRECTORY.clinic("Laguna Niguel")
    shorter = replace(laguna, front_desk_hours={**laguna.front_desk_hours,
                                                "5": {"open": "09:00", "close": "12:00"}})
    assert fd.front_desk_open(shorter, at("2026-10-30 08:30")) is False
    assert fd.front_desk_open(shorter, at("2026-10-30 11:49")) is True
    assert fd.front_desk_open(shorter, at("2026-10-30 11:50")) is False
    no_margin = replace(laguna, front_desk_last_call_minutes=0)
    assert fd.front_desk_open(no_margin, at("2026-10-30 18:59")) is True


def test_the_clinics_own_time_zone_is_used():
    eastern = clinic_fixture.directory("America/New_York").clinic("Dana Point")
    # 10:00 Pacific is 13:00 Eastern: open there. 17:00 Pacific is 20:00 Eastern: closed there.
    assert fd.front_desk_open(eastern, at("2026-10-30 10:00")) is True
    assert fd.front_desk_open(eastern, at("2026-10-30 17:00")) is False


def test_no_clinic_or_no_hours_is_closed():
    assert fd.front_desk_open(None, at("2026-10-30 10:00")) is False
    laguna = DIRECTORY.clinic("Laguna Niguel")
    assert fd.front_desk_open(replace(laguna, front_desk_hours=None), at("2026-10-30 10:00")) is False


def test_the_default_clinic_comes_from_the_database():
    assert DIRECTORY.clinic_or_default("Irvine").name == "Laguna Niguel"
    moved = replace(DIRECTORY, clinics=tuple(
        replace(c, is_default=c.name == "Mission Viejo") for c in DIRECTORY.clinics))
    assert moved.clinic_or_default("Irvine").name == "Mission Viejo"
