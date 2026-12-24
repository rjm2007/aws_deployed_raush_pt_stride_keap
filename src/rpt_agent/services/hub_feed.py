"""Per-office feed into the client's own Google Sheet, "the Hub" (Kevin, 2026-12-24).

Two tabs, written by the sheet-worker in both Sheet sync modes, off unless HUB_FEED_ENABLED:

- CRM_Pipeline: one row per Date + Office. The numbers are `load_analytics`, the dashboard's Analytics
  page (medians are blank where several spellings of an office share a row): the pipeline as it is now and running totals; only "Leads Created
  Today" is daily. A run updates today's rows in place; of earlier days it only corrects yesterday's
  "Leads Created Today", for the leads created after that day's last run.
- CRM_Tasks: every lead that needs a person right now, rewritten whole each run, so a lead that was
  booked, resolved or closed otherwise drops off. Needs Attention (STAGE_SQL), and leads whose every
  automated step ran with no answer, for HUB_NO_ANSWER_DAYS after that.

It is somebody else's spreadsheet. Only our columns of these two tabs are written, each tab in one
batchUpdate (all-or-nothing: the Hub never reads a half-written tab), and a tab whose header is not
ours is refused. The database is read first, so a failed read leaves both tabs as they were.

Patient data: a lead is its display id and a dashboard link. Reason is a fixed label, never stored
words (status_reason, call summaries and review messages can carry names or a diagnosis), and Office
is a clinic's own name or a fixed label, never what was typed in Location. Values are typed cells, so
a provider named "=IMPORTXML(...)" stays text.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from ..config import Settings
from .analytics import load_analytics
from .clinic_directory import Directory, load_directory
from .google_sheet import SheetLayoutError, column_letter
from .lead_review import TITLES
from .lead_stage import CLOSED_STATUSES, STAGE_SQL
from .lead_status import _window_for
from .staff_access import FULL_ACCESS

PIPELINE_TAB, TASKS_TAB = "CRM_Pipeline", "CRM_Tasks"
PIPELINE_HEADER = (
    "Date", "Office", "New", "In Cadence", "Needs Attention", "Booked", "Closed",
    "Leads Created Today", "Texts Sent", "Texts Delivered", "Calls Made", "Calls Reached",
    "Median Minutes to First Contact", "Median Days Referral to Booked", "Closed - No Response",
    "Closed - Declined", "Closed - Insurance", "Closed - Went Elsewhere", "Closed - Other", "Updated",
)
TASKS_HEADER = (
    "Lead ID", "Office", "Stage", "Reason", "Due", "Referring Provider", "Attempts", "Last Attempt",
    "Best Time to Reach", "Deep Link",
)
NO_LOCATION = "No location"  # load_analytics' word for a lead with no office
OTHER_OFFICE = "Other office"  # Location names no active clinic
NO_ANSWER = "No answer after all calls and texts"
NO_BOOKING = "No booking after all calls and texts"  # the patient did answer, text or ask for a call
DO_NOT_CALL = " (do not call)"
RETRY_SECONDS = 300
# (connect, read) seconds per request: the lead Sheet sync waits behind this in the same loop.
HTTP_TIMEOUT = (5, 20)
FIRST_NEW_SHEET_ID = 718_260_001  # picked here so one batch can add a tab and fill it
LOCK = "rpt:hub-feed"
DB_TIMEOUT = "30s"  # per statement: a stuck read must not hold up the lead Sheet sync
SERIAL_EPOCH = datetime(1899, 12, 30)  # noqa: DTZ001 - Google Sheets counts wall-clock days from here
# An hour the patient texted at night is not an hour to phone them.
CALLABLE_HOURS = range(8, 20)
MEDIANS = (10, 11)  # their places in Feed.offices' cells

# No answer = the worker's own close (cadence 'completed'), or STAGE_SQL's spent cadence just before
# the worker gets to it. Every other close ('terminated': front desk, replaced row, declined, wrong
# number) had a person or a reason behind it. A newer or live lead on the same phone, or one booked
# since, is the one to work: staff must not chase the old row.
TASKS_SQL = f"""
with staged as (
    select l.*, {STAGE_SQL} as stage from leads l
), picked as (
    -- "Do not contact" is about the person, so it counts from any lead on the phone.
    select l.*, l.call_opt_out or l.status='do_not_contact' or exists(
               select 1 from suppressed_numbers s where s.phone_e164=l.phone_e164) or exists(
               select 1 from leads d where d.practice_id=l.practice_id and d.phone_e164=l.phone_e164
               and (d.status='do_not_contact' or d.call_opt_out)) as do_not_call,
           case when l.cadence_state='active' then coalesce(
                    (select max(coalesce(e.settled_at,e.executed_at,e.updated_at))
                       from outreach_events e where e.lead_id=l.id and e.status<>'skipped'),
                    l.status_changed_at, l.updated_at)
                else coalesce(l.status_changed_at, l.updated_at) end as ended_at
    from staged l
    where l.stage='attention' or (l.stage='closed' and (
        (l.status='closed_no_response' and l.cadence_state='completed')
        or (l.status<>all(%(closed_statuses)s) and l.cadence_state='active')))
)
select l.id, l.location, l.stage, l.full_name, l.do_not_call, l.callback_requested_at, l.ended_at,
       r.code, coalesce(r.flagged_at, l.review_flagged_at, l.ended_at) as flagged_at,
       -- Picked from Stride's provider list (it has an id). leads.referred_by is not used: it is
       -- free text, and staff type names, body parts and phone numbers there.
       (select c.referring_provider_name from stride_cases c
         where c.practice_id=l.practice_id and c.stride_id=l.stride_case_id
           and c.referring_provider_id is not null and c.deleted_at is null) as provider,
       coalesce(calls.placed,0) + coalesce(texts.sent,0) as attempts,
       greatest(calls.last_placed, texts.last_sent) as last_attempt,
       calls.last_reached, texts.last_received
from picked l
left join lateral (
    -- The oldest open review: the one the dashboard card shows.
    select code, flagged_at from lead_reviews
    where lead_id=l.id and resolved_at is null order by flagged_at, id limit 1
) r on l.stage='attention'
left join lateral (
    -- executed_at is set even when a dispatch fails, so placed = the provider took it.
    select count(*) as placed, max(executed_at) as last_placed,
           max(executed_at) filter (
               where outcome in ('booked','not_interested','callback','transferred','booking_link')
           ) as last_reached
    from outreach_events where lead_id=l.id and channel='call'
      and (status in ('attempted','delivered') or vapi_call_id is not null)
) calls on true
left join lateral (
    select count(*) filter (where direction='outbound' and delivery_status<>'failed') as sent,
           max(occurred_at) filter (
               where direction='outbound' and delivery_status<>'failed') as last_sent,
           max(occurred_at) filter (where direction='inbound') as last_received
    from sms_messages where lead_id=l.id
) texts on true
where l.stage='attention' or (
    not l.do_not_call and l.ended_at >= now() - make_interval(days => %(no_answer_days)s)
    and not exists(
        select 1 from leads o where o.practice_id=l.practice_id and o.phone_e164=l.phone_e164
        and o.id<>l.id and (o.created_at>l.created_at
            or o.cadence_state in ('pending','active','paused')
            or (o.status='booked' and o.status_changed_at>l.ended_at))))
order by case when l.stage='attention' then coalesce(r.flagged_at, l.review_flagged_at, l.ended_at)
              else l.ended_at end, l.id
"""

# Yesterday as load_analytics counts today: a lead made after a day's last run is on no row of it.
CREATED_YESTERDAY_SQL = """
select l.location, count(*) as created from leads l join practices p on p.id=l.practice_id
where (l.created_at at time zone p.timezone)::date = (now() at time zone p.timezone)::date - 1
group by l.location
"""

log = logging.getLogger(__name__)


class HubBackend(Protocol):
    def tabs(self) -> dict[str, dict[str, Any]]:
        """Every tab's properties (sheetId, gridProperties) by title."""

    def read_values(self, ranges: list[str]) -> list[list[list[Any]]]:
        """Unformatted values, dates as serial numbers, one list of rows per range."""

    def batch_update(self, requests: list[dict[str, Any]]) -> None: ...


@dataclass(frozen=True)
class Feed:
    now: datetime               # clinic time
    offices: dict[str, list]    # office -> its CRM_Pipeline cells from "New" to "Closed - Other"
    created_yesterday: dict[str, int]
    tasks: list[list]


# --- database -> rows ---------------------------------------------------------------------------


def load_feed(conn, settings: Settings) -> Feed:
    conn.execute("select set_config('statement_timeout',%s,true)", (DB_TIMEOUT,))
    practice = conn.execute(
        "select p.id,p.timezone,ps.business_hours,ps.holidays,now() as now from practices p "
        "left join practice_settings ps on ps.practice_id=p.id where p.slug=%s",
        (settings.stride_practice_slug,),
    ).fetchone()
    if not practice:
        raise RuntimeError("the practice is not in the database")
    now = practice["now"].astimezone(ZoneInfo(practice["timezone"]))
    directory = load_directory(conn, practice["id"])
    analytics = load_analytics(conn, scope=FULL_ACCESS)
    rows = conn.execute(TASKS_SQL, {
        "closed_statuses": sorted(CLOSED_STATUSES),
        "no_answer_days": settings.hub_no_answer_days,
    }).fetchall()
    created = {name: 0 for name in [*(c.name.strip() for c in directory.clinics), NO_LOCATION,
                                    OTHER_OFFICE]}
    for row in conn.execute(CREATED_YESTERDAY_SQL).fetchall():
        created[_office(row["location"], directory)] += row["created"]
    base_url = settings.dashboard_public_url.rstrip("/").removesuffix("/login")
    return Feed(now, _offices(analytics, directory), created,
                [_task(row, directory, practice, now, base_url) for row in rows])


def _office(location: str | None, directory: Directory) -> str:
    """The clinic's own name for whatever was typed in Location, else a fixed label."""
    typed = (location or "").strip()
    if typed in {"", NO_LOCATION}:
        return NO_LOCATION
    clinic = directory.clinic(typed)
    return clinic.name.strip() if clinic else OTHER_OFFICE


def _offices(analytics: dict, directory: Directory) -> dict[str, list]:
    """Active clinics first (a row even with no leads), then leads with another or no office."""
    offices: dict[str, list] = {}
    for location, counts in analytics["counts_by_location"].items():
        office = _office(location, directory)
        cells = _counts(counts, analytics["metrics_by_location"][location])
        if office in offices:  # "Dana Point" and "dana point": counts add up, medians do not
            cells = [None if index in MEDIANS else old + new
                     for index, (old, new) in enumerate(zip(offices[office], cells, strict=True))]
        offices[office] = cells
    names = [clinic.name.strip() for clinic in directory.clinics]
    names += [name for name in (OTHER_OFFICE, NO_LOCATION) if name in offices]
    return {name: offices.get(name) or _no_leads() for name in names}


def _counts(counts: dict, metrics: dict) -> list:
    closed = metrics["closed_by_reason"]
    return [
        counts["new"], counts["cadence"], counts["attention"], counts["booked"], counts["closed"],
        metrics["leads_created_today"], metrics["messages_sent"], metrics["messages_delivered"],
        metrics["calls_attempted"], metrics["calls_reached"],
        metrics["median_minutes_to_first_contact"], metrics["median_days_to_booked"],
        closed["no_response"], closed["declined"], closed["insurance"], closed["went_elsewhere"],
        closed["other"],
    ]


def _no_leads() -> list:
    """Zero counts; a median of nothing is blank, not 0."""
    return [None if index in MEDIANS else 0 for index in range(17)]


def _task(row: dict, directory: Directory, practice: dict, now: datetime, base_url: str) -> list:
    tz = now.tzinfo
    attention = row["stage"] == "attention"
    if attention:
        reason, since = TITLES.get(row["code"], TITLES["other"]), row["flagged_at"]
        # Staff still have to settle the card, but must not phone someone who asked us not to.
        if row["do_not_call"]:
            reason += DO_NOT_CALL
    else:
        reached = row["last_reached"] or row["last_received"] or row["callback_requested_at"]
        reason, since = NO_BOOKING if reached else NO_ANSWER, row["ended_at"]
    clinic = directory.clinic_or_default(row["location"])
    hours = (clinic.front_desk_hours if clinic else None) or practice["business_hours"] or {}
    last_attempt = row["last_attempt"]
    return [
        f"RPT-{str(row['id']).split('-')[0].upper()}",  # the id staff see (routes/dashboard._lead)
        _office(row["location"], directory),
        "Needs Attention" if attention else "Closed",
        reason,
        _next_working_day(since.astimezone(tz).date(), hours, practice["holidays"] or []),
        _provider(row),
        row["attempts"],
        last_attempt.astimezone(tz) if last_attempt else None,
        _best_time(row, now),
        f"{base_url}/leads/{row['id']}",
    ]


def _next_working_day(day: date, hours: dict, holidays: list) -> date | None:
    """The first day after `day` the front desk is open; None when no hours say so."""
    for ahead in range(1, 22):
        candidate = day + timedelta(days=ahead)
        try:
            if _window_for(hours, holidays, candidate):
                return candidate
        except (AttributeError, KeyError, TypeError, ValueError):  # a staff-typed bad value reads as closed
            continue
    return None


def _provider(row: dict) -> str | None:
    """Stride's referring provider for the lead's case; nothing if it holds the patient's name, a
    number or an email."""
    name = (row["provider"] or "").strip()
    patient = re.findall(r"\w+", (row["full_name"] or "").casefold())
    if "@" in name or len(re.findall(r"\d", name)) >= 6 or (
            patient and {patient[0], patient[-1]} <= set(re.findall(r"\w+", name.casefold()))):
        return None
    return name or None


def _best_time(row: dict, now: datetime) -> str | None:
    """The callback the patient asked for, else the hour they last answered, texted or asked for."""
    if row["do_not_call"]:
        return None
    asked = row["callback_requested_at"]
    if asked and asked > now:
        local = asked.astimezone(now.tzinfo)
        return f"{local:%b} {local.day}, {_hour(local)[:-3]}:{local:%M %p}"
    signals = [value.astimezone(now.tzinfo)
               for value in (asked, row["last_reached"], row["last_received"]) if value]
    signals = [value for value in signals if value.hour in CALLABLE_HOURS]
    if not signals:
        return None
    start = max(signals)
    return f"{_hour(start)} - {_hour(start.replace(hour=start.hour + 1))}"


def _hour(value: datetime) -> str:
    return f"{value:%I %p}".lstrip("0")


# --- rows -> spreadsheet requests ---------------------------------------------------------------


def write_feed(backend: HubBackend, feed: Feed) -> dict[str, str]:
    """Write both tabs, each on its own: {tab: "written" | "refused" | "failed"}."""
    # Google treats tab names as the same in any case, so "crm_tasks" is our tab.
    tabs = {title.casefold(): tab for title, tab in backend.tabs().items()}
    plans = {PIPELINE_TAB: (PIPELINE_HEADER, _pipeline_requests),
             TASKS_TAB: (TASKS_HEADER, _task_requests)}
    found = {name: tabs[name.casefold()] for name in plans if name.casefold() in tabs}
    values = dict(zip(found, backend.read_values(
        [_range(tab, len(plans[name][0])) for name, tab in found.items()]), strict=True)
    ) if found else {}
    taken = {tab["sheetId"] for tab in tabs.values()}
    results = {}
    for name, (header, build) in plans.items():
        try:
            requests, tab, rows = _prepare(name, header, found.get(name), values.get(name, []), taken)
            backend.batch_update(requests + build(feed, tab, rows))
            results[name] = "written"
        except SheetLayoutError as exc:
            log.error("hub_feed_refused", extra={"event": "hub_feed_refused",
                                                 "details": {"tab": name, "reason": str(exc)}})
            results[name] = "refused"
        except Exception as exc:  # noqa: BLE001 - one tab's failure must not stop the other
            _log_failure(exc, tab=name)
            results[name] = "failed"
    return results


def _prepare(name: str, header: tuple[str, ...], tab: dict | None, rows: list[list],
             taken: set[int]) -> tuple[list[dict], dict, list[list]]:
    """(requests that make the tab ready, its properties, its rows under a header that is ours)."""
    if tab is None:
        sheet_id = next(n for n in range(FIRST_NEW_SHEET_ID, FIRST_NEW_SHEET_ID + 1000)
                        if n not in taken)
        taken.add(sheet_id)
        grid = {"rowCount": 1000, "columnCount": len(header), "frozenRowCount": 1}
        tab = {"sheetId": sheet_id, "title": name, "gridProperties": grid}
        return [{"addSheet": {"properties": tab}}, _cells(tab, 0, [header])], tab, [list(header)]
    if not any(str(cell).strip() for row in rows for cell in row):
        missing = len(header) - tab["gridProperties"]["columnCount"]
        return [*_grow(tab, "COLUMNS", missing), _cells(tab, 0, [header])], tab, [list(header)]
    found = [str(cell).strip() for cell in rows[0]]
    found += [""] * (len(header) - len(found))
    for index, title in enumerate(header):
        if found[index] != title:
            # The cell's own text stays out of the log: it may be anything.
            raise SheetLayoutError(
                f'header cell {column_letter(index)}1 is not "{title}"; nothing written to this tab')
    return [], tab, rows


def _pipeline_requests(feed: Feed, tab: dict, rows: list[list]) -> list[dict]:
    today, yesterday = feed.now.date(), feed.now.date() - timedelta(days=1)
    offices = dict(feed.offices)
    requests, written = [], set()
    for index, row in enumerate(rows[1:], 1):
        office = str(row[1]).strip() if len(row) > 1 else ""
        if office in feed.created_yesterday and _is_day(row[0], yesterday):
            requests.append(_cells(tab, index, [[feed.created_yesterday[office]]],
                                   column=PIPELINE_HEADER.index("Leads Created Today")))
        if not office or not _is_day(row[0], today):
            continue
        # An office with a row from earlier today but no leads any more (their location was
        # corrected) goes to zero, or the day's rows would count those leads twice.
        cells = [today, office, *offices.get(office, _no_leads()), feed.now]
        requests.append(_cells(tab, index, [cells]))
        written.add(office)
    new = [[today, office, *cells, feed.now] for office, cells in offices.items()
           if office not in written]
    if new:
        requests += _grow(tab, "ROWS", len(rows) + len(new) - tab["gridProperties"]["rowCount"])
        requests.append(_cells(tab, len(rows), new))
    return requests


def _task_requests(feed: Feed, tab: dict, rows: list[list]) -> list[dict]:
    have = tab["gridProperties"]["rowCount"]
    # Always at least one row under the header, so an empty list still clears the old ones.
    need = 1 + max(1, len(feed.tasks))
    # The range runs to the last row in use: cells with no new value in it are cleared.
    return [*_grow(tab, "ROWS", need - have),
            _cells(tab, 1, feed.tasks or [[None] * len(TASKS_HEADER)], end=max(need, len(rows)))]


def _is_day(cell: Any, day: date) -> bool:
    return isinstance(cell, (int, float)) and int(cell) == _serial(day)


def _serial(value: date) -> float:
    """A Google Sheets date / time: days since 1899-12-30 on the clinic's wall clock."""
    if not isinstance(value, datetime):
        return (value - SERIAL_EPOCH.date()).days
    return (value.replace(tzinfo=None, microsecond=0) - SERIAL_EPOCH) / timedelta(days=1)


def _cell(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, datetime):
        return _number(_serial(value), "DATE_TIME", "yyyy-mm-dd h:mm am/pm")
    if isinstance(value, date):
        return _number(_serial(value), "DATE", "yyyy-mm-dd")
    if isinstance(value, float):
        return _number(value, "NUMBER", "0.0")
    if isinstance(value, int):
        return _number(value, "NUMBER", "0")
    return {"userEnteredValue": {"stringValue": value}}  # never parsed, so never a formula


def _number(value: float, kind: str, pattern: str) -> dict[str, Any]:
    return {"userEnteredValue": {"numberValue": value},
            "userEnteredFormat": {"numberFormat": {"type": kind, "pattern": pattern}}}


def _cells(tab: dict, first: int, rows: list, *, end: int | None = None,
           column: int = 0) -> dict[str, Any]:
    """Our columns of rows `first`.. (0-based), and nothing to the right of them."""
    return {"updateCells": {
        "range": {"sheetId": tab["sheetId"], "startRowIndex": first,
                  "endRowIndex": end or first + len(rows),
                  "startColumnIndex": column, "endColumnIndex": column + len(rows[0])},
        "rows": [{"values": [_cell(value) for value in row]} for row in rows],
        "fields": "userEnteredValue,userEnteredFormat.numberFormat"}}


def _grow(tab: dict, dimension: str, length: int) -> list[dict]:
    return [{"appendDimension": {"sheetId": tab["sheetId"], "dimension": dimension,
                                 "length": length}}] if length > 0 else []


def _range(tab: dict, width: int) -> str:
    # A range past the grid's last column is an error, and a new tab may be narrower than ours.
    last = min(width, tab["gridProperties"]["columnCount"])
    return f"'{tab['title']}'!A1:{column_letter(last - 1)}{tab['gridProperties']['rowCount']}"


class GoogleHubBackend:
    """gspread's HTTP client over the lead Sheet's service account; the Hub spreadsheet."""

    def __init__(self, settings: Settings):
        import gspread  # local: only the sheet-worker needs it

        self.http = gspread.service_account(
            filename=settings.google_sheet_credentials_file).http_client
        self.http.set_timeout(HTTP_TIMEOUT)
        self.sheet_id = settings.hub_sheet_id.strip()

    def tabs(self) -> dict[str, dict[str, Any]]:
        meta = self.http.fetch_sheet_metadata(self.sheet_id, {
            "fields": "sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"})
        return {sheet["properties"]["title"]: sheet["properties"] for sheet in meta["sheets"]}

    def read_values(self, ranges: list[str]) -> list[list[list[Any]]]:
        result = self.http.values_batch_get(self.sheet_id, ranges, {
            "valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "SERIAL_NUMBER"})
        return [value_range.get("values") or [] for value_range in result["valueRanges"]]

    def batch_update(self, requests: list[dict[str, Any]]) -> None:
        self.http.batch_update(self.sheet_id, {"requests": requests})


# --- the sheet-worker's hook --------------------------------------------------------------------


def run(settings: Settings) -> dict[str, str]:
    """One run. One at a time (advisory lock): two would each add today's rows."""
    from ..db import get_pool  # local: the request-building tests need no database

    with get_pool().connection() as conn:
        conn.autocommit = True
        try:
            if not conn.execute("select pg_try_advisory_lock(hashtext(%s)) as ok",
                                (LOCK,)).fetchone()["ok"]:
                return {"lock": "failed"}
            try:
                with conn.transaction():
                    feed = load_feed(conn, settings)
                # A new client each run: it is only every HUB_FEED_MINUTES, and it picks up a new key file.
                results = write_feed(GoogleHubBackend(settings), feed)
            finally:
                conn.execute("select pg_advisory_unlock(hashtext(%s))", (LOCK,))
        finally:
            conn.autocommit = False  # hand the pooled connection back as we found it
    log.info("hub_feed_run", extra={"event": "hub_feed_run", "details": {
        "offices": len(feed.offices), "tasks": len(feed.tasks), "tabs": results}})
    return results


_state: dict[str, Any] = {"next": 0.0, "errors": []}


def tick(settings: Settings, *, clock=time.monotonic) -> None:
    """At start, then every HUB_FEED_MINUTES. Never raises: the lead Sheet sync goes on."""
    now = clock()
    if settings.hub_feed_enabled is False or now < _state["next"]:
        return
    _state["next"] = now + RETRY_SECONDS
    try:
        errors = settings.hub_feed_errors()
        if errors:
            if errors != _state["errors"]:  # once, not every few minutes
                log.error("hub_feed_not_configured", extra={"event": "hub_feed_not_configured",
                                                            "details": {"errors": errors}})
        elif "failed" not in run(settings).values():
            _state["next"] = now + settings.hub_feed_minutes * 60
        _state["errors"] = errors
    except Exception as exc:  # noqa: BLE001 - see above
        _log_failure(exc)


def _log_failure(exc: Exception, **details: Any) -> None:
    """The kind of error and Google's status only: an error's text can quote a cell or a row."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    log.error("hub_feed_failed", extra={"event": "hub_feed_failed", "details": {
        **details, "error_category": type(exc).__name__, "http_status": status,
        "retry_in_seconds": RETRY_SECONDS}})
