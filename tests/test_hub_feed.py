"""Hub feed rules that need no database: settings, due dates, best time, provider text."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from rpt_agent.config import Settings
from rpt_agent.services import hub_feed
from rpt_agent.services.hub_feed import RETRY_SECONDS, _best_time, _next_working_day, _provider
from rpt_agent.services.lead_review import TITLES

TZ = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 24, 12, tzinfo=TZ)
HOURS = {str(day): {"open": "08:00", "close": "17:00"} for day in range(1, 6)}


def test_a_bad_hub_setting_never_stops_a_service(tmp_path, monkeypatch):
    base = {"SUPABASE_DB_URL": "postgresql://localhost/x"}
    for key, value in {**base, "HUB_FEED_ENABLED": "maybe", "HUB_SHEET_ID": "", "HUB_FEED_MINUTES": "",
                       "HUB_NO_ANSWER_DAYS": "9999", "DASHBOARD_PUBLIC_URL": "http://private.test",
                       "GOOGLE_SHEET_CREDENTIALS_FILE": "/none"}.items():
        monkeypatch.setenv(key, value)
    settings = Settings(_env_file=None)  # loads: every service shares this .env
    for service in ("api", "worker", "sheet-worker", "stride-worker", "booking-worker", "keap-worker"):
        assert not [e for e in settings.runtime_errors(service) if "HUB" in e or "GOOGLE" in e
                    or "DASHBOARD_PUBLIC" in e], service
    errors = settings.hub_feed_errors()
    assert [e.split()[0] for e in errors] == [
        "HUB_FEED_ENABLED", "HUB_SHEET_ID", "HUB_FEED_MINUTES", "HUB_NO_ANSWER_DAYS",
        "DASHBOARD_PUBLIC_URL", "GOOGLE_SHEET_CREDENTIALS_FILE"]
    assert not any(value in " ".join(errors) for value in ("maybe", "9999", "private.test", "/none"))


def test_a_misconfigured_feed_is_logged_once_and_starts_when_fixed(tmp_path, monkeypatch, caplog):
    key = tmp_path / "key.json"
    settings = Settings(_env_file=None, hub_feed_enabled=True, hub_sheet_id="x",
                        dashboard_public_url="https://d.test", google_sheet_credentials_file=str(key))
    ran = []
    monkeypatch.setattr(hub_feed, "run", lambda settings: ran.append(1) or {})
    monkeypatch.setattr(hub_feed, "_state", {"next": 0.0, "errors": []})
    for now in (1000.0, 1000.0 + RETRY_SECONDS, 1000.0 + 2 * RETRY_SECONDS):
        hub_feed.tick(settings, clock=lambda now=now: now)
    logged = [r for r in caplog.records if r.getMessage() == "hub_feed_not_configured"]
    assert len(logged) == 1 and ran == []
    assert "GOOGLE_SHEET_CREDENTIALS_FILE" in str(logged[0].details)
    key.write_text("{}")
    hub_feed.tick(settings, clock=lambda: 1000.0 + 3 * RETRY_SECONDS)
    assert ran == [1]


def test_off_is_the_default_and_checks_nothing(monkeypatch):
    settings = Settings(_env_file=None)
    assert settings.hub_feed_enabled is False
    monkeypatch.setattr(Settings, "hub_feed_errors", lambda self: pytest.fail("checked while off"))
    hub_feed.tick(settings, clock=lambda: 1e9)


def test_due_is_the_next_day_the_front_desk_is_open():
    assert _next_working_day(date(2026, 12, 23), HOURS, []) == date(2026, 12, 24)
    holidays = ["2026-12-25", {"date": "2026-12-28"}, {"date": "2026-12-29", "close": "12:00"}]
    assert _next_working_day(date(2026, 12, 24), HOURS, holidays) == date(2026, 12, 29)
    assert _next_working_day(date(2026, 12, 23), {**HOURS, "4": {"open": "8am"}}, []) == date(
        2026, 12, 25)
    assert _next_working_day(date(2026, 12, 23), {}, []) is None
    assert _next_working_day(date(2026, 12, 23), ["bad"], []) is None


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


@pytest.mark.parametrize(("provider", "expected"), [
    (None, None), ("  ", None), (" Dr. Jean-Paul Lee, MD ", "Dr. Jean-Paul Lee, MD"),
    ("Dr Rao", "Dr Rao"), ("Asha Rao", None), ("Rao, Asha", None), ("949 555 0100", None),
    ("lee@example.test", None),
])
def test_provider_is_left_out_when_it_holds_something_private(provider, expected):
    assert _provider({"provider": provider, "full_name": "Asha Kiran Rao"}) == expected


def test_review_titles_are_fixed_words():
    assert all(title and "{" not in title and not any(c.isdigit() for c in title)
               for title in TITLES.values())
