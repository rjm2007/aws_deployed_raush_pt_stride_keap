"""Hub feed rules that need no database: settings, due dates, best time, provider text."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from rpt_agent.config import Settings
from rpt_agent.services.hub_feed import _best_time, _next_working_day, _provider
from rpt_agent.services.lead_review import TITLES

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 24, 12, tzinfo=TZ)
HOURS = {str(day): {"open": "08:00", "close": "17:00"} for day in range(1, 6)}


def test_settings_are_off_by_default_and_checked_when_on(tmp_path):
    assert Settings(_env_file=None).hub_feed_enabled is False
    key = tmp_path / "key.json"
    key.write_text("{}")
    base = {"_env_file": None, "supabase_db_url": "postgresql://localhost/x", "hub_feed_enabled": True}
    errors = Settings(**base, google_sheet_credentials_file="/none").runtime_errors("sheet-worker")
    assert "HUB_SHEET_ID is required when HUB_FEED_ENABLED=true" in errors
    assert "DASHBOARD_PUBLIC_URL must use HTTPS" in errors
    assert "GOOGLE_SHEET_CREDENTIALS_FILE does not point to a readable key file" in errors
    good = Settings(**base, hub_sheet_id="x", dashboard_public_url="https://d.test",
                    google_sheet_credentials_file=str(key))
    assert good.runtime_errors("sheet-worker") == []
    assert Settings(**base).runtime_errors("worker") == Settings(
        **{**base, "hub_feed_enabled": False}).runtime_errors("worker")


def test_due_is_the_next_day_the_front_desk_is_open():
    assert _next_working_day(date(2026, 12, 23), HOURS, []) == date(2026, 12, 24)
    holidays = ["2026-12-25", {"date": "2026-12-28"}, {"date": "2026-12-29", "close": "12:00"}]
    assert _next_working_day(date(2026, 12, 24), HOURS, holidays) == date(2026, 12, 29)
    assert _next_working_day(date(2026, 12, 23), {**HOURS, "4": {"open": "8am"}}, []) == date(
        2026, 12, 25)
    assert _next_working_day(date(2026, 12, 23), {}, []) is None


def _signals(**values):
    return {"do_not_call": False, "callback_requested_at": None, "last_reached": None,
            "last_received": None, **values}


@pytest.mark.parametrize(("signals", "expected"), [
    ({}, None),
    ({"callback_requested_at": NOW.replace(day=28, hour=14, minute=30),
      "last_reached": NOW.replace(day=20)}, "Dec 28, 2:30 PM"),
    ({"callback_requested_at": NOW.replace(day=1, hour=9),
      "last_received": NOW.replace(day=22, hour=11, minute=59)}, "11 AM - 12 PM"),
    ({"last_received": NOW.replace(day=22, hour=23), "last_reached": NOW.replace(day=20, hour=16)},
     "4 PM - 5 PM"),  # a text at 11 PM is not a time to phone
    ({"do_not_call": True, "last_reached": NOW.replace(day=20)}, None),
])
def test_best_time_comes_from_what_the_patient_did(signals, expected):
    assert _best_time(_signals(**signals), NOW) == expected


@pytest.mark.parametrize(("typed", "expected"), [
    (None, None), ("  ", None), ("Dr. Jean-Paul Lee, MD", "Dr. Jean-Paul Lee, MD"),
    ("Center for Sports Medicine", "Center for Sports Medicine"),
    ("Dr Lee - torn ACL", "Dr Lee"), ("Dr Lee (knee pain)", "Dr Lee"), ("Dr Lee: knee", "Dr Lee"),
    ("Asha Rao", None), ("self, Rao Asha", None), ("Dr Rao", "Dr Rao"), ("call (555) 201", "call"),
    ("949 555 0100", None),
])
def test_typed_referrer_sends_only_a_name(typed, expected):
    row = {"stride_provider": None, "referred_by": typed, "full_name": "Asha Rao"}
    assert _provider(row) == expected


def test_review_titles_are_fixed_words():
    assert all(title and "{" not in title and not any(c.isdigit() for c in title)
               for title in TITLES.values())
