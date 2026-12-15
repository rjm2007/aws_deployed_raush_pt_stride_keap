from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from ..config import Settings, get_settings
from .lead_stage import sheet_lead_status

CALL_OUTCOME_LABELS = {
    "booked": "Booked",
    "not_interested": "Answered - declined",
    "no_answer": "No answer",
    "voicemail": "Voicemail left",
    "callback": "Callback requested",
    "transferred": "Call transferred",
    "booking_link": "Booking link sent",
    "call_opt_out": "Do not contact",
    "do_not_contact": "Do not contact",
    "manual": "Needs staff review",
}


def dashboard_call_link(lead_id: str, settings: Settings | None = None) -> str | None:
    """Return the stable dashboard conversation page for a lead."""
    dashboard_url = (settings or get_settings()).dashboard_public_url.rstrip("/")
    dashboard_url = dashboard_url.removesuffix("/login")
    if not dashboard_url:
        return None
    return f"{dashboard_url}/leads/{lead_id}/conversations/calls"


def format_callback_time(value: datetime, timezone: str) -> str:
    """Format a callback for staff while preserving the exact timestamp in the database."""
    local = value.astimezone(ZoneInfo(timezone))
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%b')} {local.day}, {local.year} at {hour}:{local:%M %p} PT"


def enqueue_sheet_update(
    conn,
    *,
    lead_id: str,
    event_type: str,
    source_key: str,
    outreach_event_id: int | None = None,
) -> None:
    """Add one idempotent, minimal n8n delivery job inside the caller's transaction."""
    identity = f"{event_type}:{source_key}"
    digest = hashlib.sha256(identity.encode()).hexdigest()[:32]
    event_id = f"n8n:{event_type}:{digest}"
    payload: dict[str, Any] = {"lead_id": str(lead_id), "reason": event_type}
    if outreach_event_id is not None:
        payload["outreach_event_id"] = int(outreach_event_id)
    conn.execute(
        "insert into integration_outbox(event_id,event_type,aggregate_id,payload,status,"
        "destination,outreach_event_id) select %s,%s,%s,%s,'pending','n8n',%s "
        "where exists(select 1 from leads where id=%s and source_system='google_sheets') "
        "on conflict(event_id) do nothing",
        (
            event_id,
            f"sheet.{event_type}",
            str(lead_id),
            Jsonb(payload),
            outreach_event_id,
            lead_id,
        ),
    )


SHEET_REPLACED = "Closed: a newer row has this phone number"
SHEET_RESTARTED = "Closed: another row with this phone number was restarted"
# The patient said no on a call (2026-10-27): the cell kept "Cadence started" under Lead Status
# "Closed" and Call Outcome "Answered - declined", so staff thought the calls were still going.
SHEET_DECLINED = "Declined on the call"
# The patient said they already booked or are already a patient (2026-10-29): closed, not "declined".
SHEET_ALREADY_BOOKED = "Closed: already booked or already a patient"


def _action_label(lead: dict[str, Any]) -> str | None:
    """Action Status for Sheet sync — only system outcomes, never intake command results.

    Intake/recovery already write Lead ID and Cadence started / restarted / DNC.
    Re-sending those from the AWS webhook overwrote the intake row and made it look
    like the status webhook owned start/Lead ID. Only emit labels that outreach can
    set after the fact (completed cadence, voice/tool DNC, declined on the call).
    """
    from .lead_review import (  # lead_review imports this module
        BOOKED_BY_FRONT_DESK_REASON,
        SHEET_BOOKED_CASE_CHANGE,
        SHEET_BOOKED_FRONT_DESK,
        SMS_FRONT_DESK_CODE,
    )
    from .review import REPLACED_REASON, RESTARTED_REASON  # review imports this module

    if lead["status"] == "booked" and lead.get("needs_review"):
        # Only a case change card (owner, 2026-10-29) or Elliot's front-desk card by text
        # (2026-11-02) stays open on a booked lead: it stays Booked. The case change comes first.
        if lead.get("open_review_code") == SMS_FRONT_DESK_CODE:
            return SHEET_BOOKED_FRONT_DESK
        return SHEET_BOOKED_CASE_CHANGE
    if lead["status"] == "booked" and lead.get("status_reason") == BOOKED_BY_FRONT_DESK_REASON:
        return BOOKED_BY_FRONT_DESK_REASON
    if lead["status"] == "booked":
        return "Booked"
    if lead["cadence_state"] == "terminated" and lead.get("status_reason") == REPLACED_REASON:
        # One lead per phone number: a newer row on the same number took over. Without this the cell
        # kept its last words ("Resolved: old name kept") under "Closed" (demo test 2026-10-22).
        return SHEET_REPLACED
    if lead["cadence_state"] == "terminated" and lead.get("status_reason") == RESTARTED_REASON:
        # An older row on the same number was restarted and took it back (owner, 2026-10-26).
        return SHEET_RESTARTED
    if lead["status"] == "do_not_contact":
        return "Do Not Contact applied"  # same words as the Sheet command's own result
    if _already_booked_on_call(lead):
        return SHEET_ALREADY_BOOKED
    if _declined_on_call(lead):
        return SHEET_DECLINED
    if _stride_problem(lead):
        # The n8n intake skips rows whose Outcome Status starts with "Needs review".
        return f"Needs review: {lead['review_reason']}"
    if lead["cadence_state"] == "completed":
        return "Cadence completed"
    return None


def _declined_on_call(lead: dict[str, Any]) -> bool:
    """Closed by the patient's own "no" on a call (lead_status: declined + not_interested).

    A board move to Closed also sets status 'declined', but keeps the last call outcome; it writes
    its own "Closed on the dashboard" once (DASHBOARD_OUTCOMES) and later snapshots leave it.
    """
    return (lead["status"] == "declined" and lead.get("last_call_outcome") == "not_interested"
            and not _already_booked_on_call(lead))


def _already_booked_on_call(lead: dict[str, Any]) -> bool:
    """Closed because the patient said on a call they already booked / are already a patient."""
    from .lead_status import ALREADY_BOOKED_REASON  # lead_status imports this module

    return lead["status"] == "declined" and lead.get("status_reason") == ALREADY_BOOKED_REASON


def _stride_problem(lead: dict[str, Any]) -> bool:
    """Booked lead whose Stride appointment was cancelled / no-show (see stride_leads)."""
    return bool(lead.get("needs_review")) and str(lead.get("review_reason") or "").endswith(" in Stride")


def _call_label(event: dict[str, Any], lead: dict[str, Any]) -> str:
    if lead["status"] == "invalid_phone":
        return "Wrong number"
    if event.get("outcome") == "not_interested" and _already_booked_on_call(lead):
        return "Already booked or a patient"
    if event.get("status") in {"failed", "unknown"}:
        return "Failed" if event["status"] == "failed" else "Needs staff review"
    return CALL_OUTCOME_LABELS.get(event.get("outcome"), "Needs staff review")


def _sms_label(event: dict[str, Any]) -> str:
    if event.get("delivery_status") == "delivered":
        return "Delivered"
    if event.get("delivery_status") == "sent":
        return "Sent"
    if event.get("status") == "unknown":
        return "Needs staff review"
    return "Not delivered"


def format_cadence_result(
    events: list[dict[str, Any]], lead: dict[str, Any]
) -> tuple[str | None, str | None]:
    """Return the human Sheet labels for one cadence day."""
    event_label, call_outcome, message_outcome, _ = format_cadence_columns(events, lead)
    labels = [
        ("Call", call_outcome),
        ("SMS", message_outcome),
    ]
    populated = [(channel, label) for channel, label in labels if label is not None]
    if not populated:
        return event_label, None
    if len(populated) == 1:
        return event_label, populated[0][1]
    return event_label, ", ".join(f"{channel}: {label}" for channel, label in populated)


def format_cadence_columns(
    events: list[dict[str, Any]], lead: dict[str, Any]
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return separate Sheet outcomes while email outreach remains unsupported."""
    latest_by_channel: dict[str, dict[str, Any]] = {}
    for event in events:
        latest_by_channel[event["channel"]] = event
    call_outcome = _call_label(call, lead) if (call := latest_by_channel.get("call")) else None
    message_outcome = _sms_label(sms) if (sms := latest_by_channel.get("sms")) else None
    channels = [
        channel
        for channel, outcome in (("Call", call_outcome), ("SMS", message_outcome))
        if outcome is not None
    ]
    return " + ".join(channels) or None, call_outcome, message_outcome, None


# Dashboard events that write their own Outcome Status. "Unblocked" alone is
# what an older Do Not Contact row on the same number gets. The intake workflow
# never re-sends a row whose status ends in "in dashboard" while its Action
# still reads Do Not Contact, so an unblocked patient is not blocked again by
# the stale cell. Listed strongest first; Lead Status is set where it changes.
#
# The third value is the Action cell for n8n mode only: there a dashboard unblock replaces the stale
# "Do Not Contact", and a restart is written as the plain "Cadence restarted" (next to Action
# "Restart cadence" a status the n8n intake skips). Direct mode never fills Action (owner,
# 2026-10-23/25): it empties the cell once a command is handled, so nothing old is left to re-run
# (sheet_direct._clear_action).
DASHBOARD_OUTCOMES = {
    # Board move to Closed (2026-10-26): without it the cell kept e.g. "Needs review: name changed".
    "board_closed": ("Closed on the dashboard", "Closed", None),
    "cadence_restarted_after_unblock": ("Cadence restarted", "In cadence", "Restart cadence"),
    "cadence_resumed_after_unblock": ("Cadence resumed in dashboard", "In cadence", "Start cadence"),
    "number_unblocked": ("Unblocked in dashboard", None, None),
}


SHEET_TEXTS_OFF = "Calls only (texts off)"


def _review_status(conn, lead, reasons: set[str]) -> tuple[str | None, str | None]:
    """Outcome Status for a review that was just flagged or resolved, and the Action to set.

    Sent only with the review's own update, like DASHBOARD_OUTCOMES: a later snapshot leaves the
    cell alone, so a staff member who cleared it to run a command is not overwritten. The Action
    returned with a resolution ("Start cadence", or "Restart cadence") is for n8n mode only, whose
    intake has no memory of the last command; direct mode ignores it (it empties Action once a
    command is handled, sheet_direct._clear_action).
    """
    from .lead_review import (  # lead_review imports this module
        SHEET_RESOLVED_ACTION,
        sheet_open_status,
        sheet_resolved_text,
    )

    if lead["status"] in {"booked", "do_not_contact"}:
        return None, None
    if "review_flagged" in reasons and lead["needs_review"]:
        row = conn.execute(
            "select code,details from lead_reviews where lead_id=%s and resolved_at is null "
            "order by flagged_at,id limit 1",  # the one the dashboard shows first
            (lead["id"],),
        ).fetchone()
        return (sheet_open_status(row["code"], row["details"]) if row else "Needs review"), None
    if "review_resolved" in reasons and not lead["needs_review"]:
        # A Sheet command that finished after the resolution (staff restarted the row before this
        # poll) owns the cell: its result is already there and is newer.
        row = conn.execute(
            "select r.resolution,r.code from lead_reviews r where r.lead_id=%s "
            "and r.resolved_at is not null "
            # As text: the live databases store lead_action_requests.lead_id as text (2026-10-22).
            "and not exists(select 1 from lead_action_requests a where a.lead_id::text=r.lead_id::text "
            "and a.completed_at>r.resolved_at) "
            "order by r.resolved_at desc,r.id desc limit 1",
            (lead["id"],),
        ).fetchone()
        text = sheet_resolved_text(row["resolution"], row.get("code")) if row else None
        action = SHEET_RESOLVED_ACTION.get(row["resolution"], "Start cadence") if row else None
        return (text, action) if text else (None, None)
    return None, None


def _kept_name(conn, lead) -> tuple[str, str] | None:
    """(name on file, the Sheet name it replaces) after "Same person, keep old name" (2026-10-23).

    Sent only with that resolution's own update: the row's Name goes back to the name on file, and
    only over the exact name the review was about.
    """
    row = conn.execute(
        "select l.full_name,r.details from lead_reviews r join leads l on l.id=r.lead_id "
        "where r.lead_id=%s and r.code='name_changed' "
        "and r.resolution in ('keep_old_name','keep_old_name_restart') "
        "and r.resolved_at is not null order by r.resolved_at desc,r.id desc limit 1",
        (lead["id"],),
    ).fetchone() or {}
    kept = " ".join(str(row.get("full_name") or "").split())
    new = " ".join(str((row.get("details") or {}).get("new_name") or "").split())
    if not (kept and new) or kept.casefold() == new.casefold():
        return None
    return kept, new


# Review code -> (lead column, Sheet column) for "Keep old location / case / date of birth".
KEPT_VALUE_COLUMNS = {"location_changed": ("location", "location"),
                      "case_changed": ("lead_type", "case"),
                      "dob_changed": ("date_of_birth", "date_of_birth")}


def _kept_values(conn, lead) -> dict[str, list[str]]:
    """Sheet column -> [value on file, the Sheet value it replaces] after "Keep old <field>".

    Owner, 2026-10-25: like the Name (`_kept_name`), sent only with that resolution's own update.
    The latest resolved review of each field counts, and only while it was a "keep old" choice.
    """
    rows = conn.execute(
        "select distinct on (r.code) r.code,r.resolution,r.details,l.location,l.lead_type,"
        "l.date_of_birth from lead_reviews r join leads l on l.id=r.lead_id where r.lead_id=%s "
        "and r.code=any(%s) and r.resolved_at is not null "
        "order by r.code,r.resolved_at desc,r.id desc",
        (lead["id"], list(KEPT_VALUE_COLUMNS)),
    ).fetchall()
    kept: dict[str, list[str]] = {}
    for row in rows:
        if row["resolution"] not in {"keep_old_value", "keep_old_value_restart"}:
            continue
        column, sheet_column = KEPT_VALUE_COLUMNS[row["code"]]
        value = row[column]
        text = value.strftime("%m/%d/%Y") if hasattr(value, "strftime") else " ".join(
            str(value or "").split())
        replaces = " ".join(str((row.get("details") or {}).get("new_value") or "").split())
        if text and replaces and text.casefold() != replaces.casefold():
            kept[sheet_column] = [text, replaces]
    return kept


def _needs_review_text(conn, lead) -> str:
    if lead["needs_review"]:
        return "Needs Review"
    from .appointment_views import dob_check  # local: appointment_views imports stride_import

    differs = dob_check(conn, lead["id"])
    if differs:
        return (f"Check date of birth: Sheet has {differs['on_file']}, "
                f"patient said {differs['said']} on the booking call")
    return ""


def build_sheet_snapshot(
    conn,
    lead_id: str,
    *,
    practice_slug: str | None = None,
    reasons: Iterable[str] = (),
) -> dict[str, Any]:
    """Build the current Sheet view from committed database truth."""
    lead = conn.execute(
        "select l.id,l.status,l.cadence_state,l.needs_review,l.review_reason,l.callback_requested_at,"
        "l.sms_disabled,l.status_reason,l.last_call_outcome,l.email,"
        # Which card a booked lead still has open (Outcome Status words); a case change first.
        "(select r.code from lead_reviews r where r.lead_id=l.id and r.resolved_at is null "
        "order by r.code='case_change_asked' desc,r.flagged_at,r.id limit 1) as open_review_code,"
        "coalesce(l.timezone,p.timezone,'America/Los_Angeles') as timezone,"
        # For the board column (Lead Status): is the cadence spent?
        "(select count(*) from outreach_events t where t.lead_id=l.id) as cadence_total,"
        "(select oe.id from outreach_events oe where oe.lead_id=l.id "
        "and oe.status in ('planned','in_flight','attempted') limit 1) as next_event_id "
        "from leads l join practices p on p.id=l.practice_id where l.id=%s "
        "and (%s::text is null or p.slug=%s::text)",
        (lead_id, practice_slug, practice_slug),
    ).fetchone()
    if not lead:
        raise LookupError("lead not found")

    sheet_action = conn.execute(
        "select request_id from lead_action_requests where lead_id=%s and status='completed' "
        "order by completed_at desc nulls last,created_at desc limit 1",
        (lead_id,),
    ).fetchone()
    action_request_id = str(sheet_action["request_id"]) if sheet_action else None

    run_action = conn.execute(
        "select request_id,created_at,"
        "coalesce(response_body#>>'{body,result}',response_body->>'result') as result "
        "from lead_action_requests where lead_id=%s and status='completed' "
        "and coalesce(response_body#>>'{body,result}',response_body->>'result') "
        "in ('cadence_started','cadence_restarted','already_started') "
        "order by completed_at desc nulls last,created_at desc limit 1",
        (lead_id,),
    ).fetchone()
    run_started_at = (
        run_action["created_at"]
        if run_action and run_action["result"] != "already_started"
        else None
    )

    latest = conn.execute(
        "select oe.day_offset,coalesce(sm.delivered_at,oe.settled_at,oe.executed_at,oe.updated_at) "
        "as finished_at from outreach_events oe "
        "left join sms_messages sm on sm.outreach_event_id=oe.id "
        "where oe.lead_id=%s "
        "and (%s::timestamptz is null or oe.created_at>=%s::timestamptz) and ("
        "(oe.channel='call' and oe.status in ('delivered','failed','unknown') "
        "and oe.settled_at is not null) or "
        "(oe.channel='sms' and (sm.delivery_status in ('sent','delivered','failed','undelivered') "
        "or (oe.status in ('failed','unknown') and oe.settled_at is not null)))) "
        "order by finished_at desc nulls last,oe.id desc limit 1",
        (lead_id, run_started_at, run_started_at),
    ).fetchone()

    events: list[dict[str, Any]] = []
    cadence_day = None
    if latest:
        events = conn.execute(
            "select oe.id,oe.channel,oe.status,oe.outcome,sm.delivery_status,"
            "coalesce(sm.delivered_at,oe.settled_at,oe.executed_at,oe.updated_at) as finished_at "
            "from outreach_events oe left join sms_messages sm on sm.outreach_event_id=oe.id "
            "where oe.lead_id=%s and oe.day_offset is not distinct from %s "
            "and (%s::timestamptz is null or oe.created_at>=%s::timestamptz) and ("
            "(oe.channel='call' and oe.status in ('delivered','failed','unknown') "
            "and oe.settled_at is not null) or "
            "(oe.channel='sms' and (sm.delivery_status in ('sent','delivered','failed','undelivered') "
            "or (oe.status in ('failed','unknown') and oe.settled_at is not null)))) "
            "order by finished_at,oe.id",
            (lead_id, latest["day_offset"], run_started_at, run_started_at),
        ).fetchall()
        cadence_day = (
            f"Day {int(latest['day_offset'])}"
            if latest["day_offset"] is not None
            else "Callback"
        )

    cadence, call_outcome, message_outcome, email_outcome = format_cadence_columns(events, lead)
    _, cadence_status = format_cadence_result(events, lead)
    callback_at: str | None = None
    if isinstance(lead.get("callback_requested_at"), datetime):
        callback_at = format_callback_time(
            lead["callback_requested_at"], lead["timezone"]
        )

    if lead.get("sms_disabled"):
        # Staff chose calls only: no text goes out, so the column says that instead of the last
        # text's fate (usually "Not delivered", the reason texts were turned off).
        message_outcome = SHEET_TEXTS_OFF

    # Omit action_status unless outreach changed it — n8n keeps the existing cell.
    sheet: dict[str, Any] = {
        "cadence_day": cadence_day,
        "cadence": cadence,
        "cadence_status": cadence_status,
        "call_outcome": call_outcome,
        "message_outcome": message_outcome,
        "email_outcome": email_outcome,
        "needs_review": _needs_review_text(conn, lead),
        "transcript_link": dashboard_call_link(str(lead["id"])),
        "callback_at": callback_at,
    }
    action_status = _action_label(lead)
    pending = set(reasons)
    dashboard_outcome = next(
        (DASHBOARD_OUTCOMES[reason] for reason in DASHBOARD_OUTCOMES if reason in pending), None
    )
    if dashboard_outcome and lead["status"] not in {"booked", "do_not_contact"}:
        action_status, lead_status, action = dashboard_outcome
        if lead_status:
            sheet["lead_status"] = lead_status
        if action:
            sheet["action"] = action
    if action_status is not None:
        sheet["action_status"] = action_status
    review_status, review_action = _review_status(conn, lead, pending)
    if review_status:
        sheet["review_status"] = review_status
        if review_action:
            sheet["review_action"] = review_action
    if "name_kept" in pending and (kept := _kept_name(conn, lead)):
        # Direct mode writes it back into the Name cell (sheet_direct._restore_name); n8n ignores it.
        sheet["name"], sheet["name_replaces"] = kept
    if "value_kept" in pending and (values := _kept_values(conn, lead)):
        # Direct mode only (sheet_direct._restore_values), like the Name; n8n ignores the key.
        sheet["kept"] = values
    if "lead_email_given" in pending and (email := str(lead.get("email") or "").strip()):
        # Direct mode only (sheet_direct.apply_snapshot): the email the patient gave Elliot on a call
        # or by text goes into the row's EMPTY Email cell, once (client, 2026-12-14). Only with that
        # update (2026-12-15 review): on every snapshot it wrote back an email staff had deleted.
        sheet["fill_email"] = email
    # Lead Status always mirrors the dashboard column (client decision 2026-10-15), so a pause, a
    # resolved review or a board move shows in the Sheet too, and "Needs Review" never sticks.
    sheet["lead_status"] = sheet_lead_status(lead)
    # n8n mode only (`action`): its intake re-sends any command whose Outcome Status is not final,
    # so the cell is overwritten once booked, and cleared after a Stride cancel (it re-booked the
    # lead every two minutes, 2026-10-13). Direct mode ignores the key: there staff pick a command,
    # it runs and the cell empties (owner, 2026-10-25); the backend never fills Action.
    if lead["status"] == "booked":
        sheet["action"] = "Booked"
    elif _stride_problem(lead) or _declined_on_call(lead) or _already_booked_on_call(lead):
        # Declined: the n8n intake would re-send a "Start cadence" left next to the new words.
        sheet["action"] = ""

    return {
        "lead_id": str(lead["id"]),
        "action_request_id": action_request_id,
        "sheet": sheet,
    }
