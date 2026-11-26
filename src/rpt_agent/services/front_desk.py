"""Is the clinic's front desk open right now? For Elliot's live transfer offer (owner, 2026-10-29).

Elliot offers to connect the patient to the front desk (a different case, a booking he could not
make, ...) only while someone is there to answer: the worker sends `front_desk_open` ("yes"/"no")
with every call. These are the front desk's hours per clinic (booking_locations.front_desk_hours,
migration 059, in the clinic's own time zone), not the calling hours in
practice_settings.business_hours; clinic holidays (practice_settings.holidays) close it too.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .clinic_directory import Clinic
from .lead_status import _window_for

# Last resort only, for a clock with no clinic at all (nothing in the database to read a zone
# from). Every clinic's own zone is booking_locations.timezone.
FALLBACK_TZ = ZoneInfo("America/Los_Angeles")
CLINIC_TZ = FALLBACK_TZ  # older name, kept for imports

log = logging.getLogger(__name__)


def front_desk_open(clinic: Clinic | None, now: datetime | None = None,
                    holidays: list | None = None) -> bool:
    """Whether `clinic`'s front desk is open at `now` (clinic time), minus its last-call margin.
    No clinic or no hours set = closed: Elliot then says the front desk will call, never a transfer
    to an empty desk. Never raises: the worker asks this for every claimed job in one transaction,
    so a bad value (a staff-typed holiday close, an unknown zone) reads as closed and is logged."""
    if clinic is None or not clinic.front_desk_hours:
        return False
    try:
        return _open_at(clinic, now, holidays)
    except (KeyError, TypeError, ValueError):  # ZoneInfoNotFoundError is a KeyError
        log.warning("front_desk_hours_unreadable", extra={
            "event": "front_desk_hours_unreadable", "details": {"clinic": clinic.name}})
        return False


def _open_at(clinic: Clinic, now: datetime | None, holidays: list | None) -> bool:
    tz = ZoneInfo(clinic.timezone)
    local = (now or datetime.now(UTC)).astimezone(tz)
    hours = clinic.front_desk_hours
    regular = _window_for(hours, [], local.date())
    window = _window_for(hours, holidays or [], local.date())
    if not regular or not window:
        return False
    # A holiday's early close shortens the day, never lengthens it (13:30 on a Saturday stays 13:30).
    open_t, close_t = regular[0], min(regular[1], window[1])
    closing = (datetime.combine(local.date(), close_t, tzinfo=tz)
               - timedelta(minutes=clinic.front_desk_last_call_minutes))
    return open_t <= local.time() and local < closing


def front_desk_open_word(clinic: Clinic | None, now: datetime | None = None,
                         holidays: list | None = None) -> str:
    """The call variable's value: "yes" or "no"."""
    return "yes" if front_desk_open(clinic, now, holidays) else "no"
