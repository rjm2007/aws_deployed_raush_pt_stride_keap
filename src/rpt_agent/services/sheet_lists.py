"""Location and Case drop-downs in the outreach Google Sheet, driven by the database (2026-11-26).

Which services a clinic offers lives in the database only (`v_location_services`, migration 059: a
clinic offers a service when an active therapist is assigned to it there). A Sheet cannot read the
database, so this module copies that table into a hidden helper tab and points the Leads tab's
drop-downs at it:

- Lists!A:B   every (Location, Service) pair the database offers, one per row; below them the same
              pairs with each service's other words (case_types.aliases: "Ortho", "Pelvic"), used
              by the not-offered tint only, so a Case the backend accepts is not marked red;
- Lists!C     the clinics, for the Location drop-down;
- Lists!D1:D3 a note, the backup of the Leads drop-downs from before the first run (JSON, kept),
              and the fingerprint of the last write (see below);
- Lists!E:... one row per Leads row (same row number): a formula that spills the services offered at
              that row's Location (every service while the Location is blank);
- Leads Case cells: a drop-down from their own Lists row. Not strict: a typed value is kept and the
  backend check refuses a wrong pair with a plain reason (`case_not_offered_at_location`);
- Leads Location cells: a drop-down from Lists!C;
- one conditional format that tints a Location/Case pair the database does not offer.

Data cells are never read or written: only validation rules, our one formatting rule and the Lists
tab change. A write rebuilds that from scratch in ONE batchUpdate (all-or-nothing), so it is
idempotent and also repairs drop-downs staff pasted over. The Case drop-down needs one request per
row (each row points at its own Lists row; the API does not shift a range per row), so an hourly
run writes only when the offerings, aliases, columns or grid size changed, or once a day (the
fingerprint in Lists!D3 includes the date) to repair pasted-over drop-downs. An empty offerings
table writes nothing (a bad read must never wipe the drop-downs).

The Sheet matches exact names and aliases (any case, trimmed). The backend also accepts a unique
part of a service name and a clinic named inside longer text ("Dana Point office"); those still
work in the backend but are tinted in the Sheet.

Production guard: the demo Sheet is a copy ("Copy of Copy of Lead_Sheet"). A Sheet whose title does
not contain "Copy of" is refused unless forced.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

from ..config import Settings
from .google_sheet import COLUMNS, SheetLayoutError, as_text, column_letter

LISTS_TAB = "Lists"
DEMO_TITLE_MARK = "Copy of"
# Inside our conditional-format formula (as a no-op N("...")): how a run finds the rule it wrote.
MARKER = "rpt-sheet-lists"
RUN_EVERY_SECONDS = 3600
RETRY_SECONDS = 300
# Rows given a Case drop-down; Leads grid rows past this keep none (one request per row).
MAX_ROWS = 5000
CLINIC_COL, HELPER_COL = 2, 4  # C, E (0-based)
BACKUP_LIMIT = 45_000  # a cell holds 50,000 characters
# Picked once for a new Lists tab so later requests in the same batch can address it.
NEW_SHEET_ID = 718_250_001
NOT_OFFERED_TINT = {"red": 0.99, "green": 0.85, "blue": 0.85}

OFFERINGS_SQL = (
    "select v.location_name,v.case_type_name,min(bl.sort_order) as sort_order,"
    "max(ct.aliases) as aliases "
    "from v_location_services v join booking_locations bl on bl.id=v.booking_location_id "
    "join case_types ct on ct.id=v.case_type_id "
    "where v.practice_id=(select id from practices where slug=%s) "
    "group by v.location_name,v.case_type_name order by 3,1,2"
)

log = logging.getLogger(__name__)


class SheetListsRefused(RuntimeError):
    """Not this Sheet (production guard) or nothing safe to write."""


class ListsBackend(Protocol):
    def metadata(self) -> dict[str, Any]:
        """Title and every tab's properties and conditional formats (no cell data)."""

    def read_values(self, ranges: list[str]) -> list[list[list[Any]]]:
        """Formatted values, one list of rows per range."""

    def read_validation(self, ranges: list[str]) -> dict[str, Any]:
        """spreadsheets.get grid data holding only each cell's dataValidation."""

    def batch_update(self, requests: list[dict[str, Any]]) -> None: ...


@dataclass(frozen=True)
class Plan:
    requests: list[dict[str, Any]]
    summary: dict[str, Any]


def load_lists(conn, practice_slug: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """(Location, Service) pairs the database offers, in clinic order, and (Location, other word)
    pairs from each offered service's aliases (the words the backend also accepts as that service,
    services/clinic_directory.Directory.service). One query."""
    rows = conn.execute(OFFERINGS_SQL, (practice_slug,)).fetchall()
    offerings = [(row["location_name"], row["case_type_name"]) for row in rows]
    aliases: list[tuple[str, str]] = []
    seen = {(loc.casefold(), name.casefold()) for loc, name in offerings}
    for row in rows:
        for word in row.get("aliases") or ():
            key = (row["location_name"].casefold(), str(word).strip().casefold())
            if key[1] and key not in seen:
                seen.add(key)
                aliases.append((row["location_name"], str(word).strip()))
    return offerings, aliases


def load_offerings(conn, practice_slug: str) -> list[tuple[str, str]]:
    """(Location, Service) pairs the database offers, in clinic order."""
    return load_lists(conn, practice_slug)[0]


def fingerprint(offerings, aliases, *, tab: str, columns: dict[str, int], first: int, last: int,
                today: date) -> str:
    """What a write depends on, plus the day (one repair write a day)."""
    data = [list(map(list, offerings)), list(map(list, aliases)), tab, sorted(columns.items()),
            first, last, today.isoformat()]
    return "v1:" + hashlib.sha256(json.dumps(data).encode()).hexdigest()[:32]


def sync(backend: ListsBackend, offerings: list[tuple[str, str]], *, tab: str, header_row: int,
         dry_run: bool = False, force: bool = False,
         aliases: list[tuple[str, str]] | None = None, today: date | None = None) -> dict[str, Any]:
    """Read what is needed (2-3 small reads), then write everything in one batchUpdate, or nothing
    when the last write's fingerprint (Lists!D3) still matches."""
    aliases = list(aliases or [])
    if not offerings:
        raise SheetListsRefused("the database offers no clinic/service pair: nothing written")
    meta = backend.metadata()
    title = str((meta.get("properties") or {}).get("title") or "")
    if DEMO_TITLE_MARK.casefold() not in title.casefold() and not force:
        raise SheetListsRefused(
            f'the Sheet title does not contain "{DEMO_TITLE_MARK}" (production guard); use --force')
    sheets = {s["properties"]["title"]: s for s in meta.get("sheets") or []}
    leads = sheets.get(tab)
    if leads is None:
        raise SheetLayoutError(f'the Sheet has no "{tab}" tab')
    lists = sheets.get(LISTS_TAB)

    ranges = [f"{_quote(tab)}!{header_row}:{header_row}"]
    if lists is not None:
        ranges.append(f"{_quote(LISTS_TAB)}!D2:D3")
    values = backend.read_values(ranges)
    columns = _find_columns(values[0][0] if values and values[0] else [])
    stored = values[1] if lists is not None and len(values) > 1 else []
    has_backup = bool(_cell(stored, 0).strip())

    grid = leads["properties"].get("gridProperties") or {}
    first = header_row + 1
    last = max(first, min(int(grid.get("rowCount") or first), MAX_ROWS))
    stamp = fingerprint(offerings, aliases, tab=tab, columns=columns, first=first, last=last,
                         today=today or datetime.now(UTC).date())
    if has_backup and _cell(stored, 1).strip() == stamp and _our_rules(leads):
        return {"tab": tab, "pairs": len(offerings), "title": title, "dry_run": dry_run,
                "written": False, "unchanged": True, "requests": 0}
    backup = None
    if not has_backup:
        backup = _backup(backend, tab, columns, first, last)
    plan = build_plan(offerings, leads=leads, lists=lists, tab=tab, columns=columns,
                      first=first, last=last, backup=backup,
                      taken={s["properties"]["sheetId"] for s in sheets.values()},
                      aliases=aliases, stamp=stamp)
    if not dry_run:
        backend.batch_update(plan.requests)
    return {**plan.summary, "title": title, "dry_run": dry_run, "written": not dry_run}


def build_plan(offerings: list[tuple[str, str]], *, leads: dict[str, Any],
               lists: dict[str, Any] | None, tab: str, columns: dict[str, int], first: int,
               last: int, backup: str | None, taken: set[int],
               aliases: list[tuple[str, str]] | None = None, stamp: str | None = None) -> Plan:
    """Every request for one run. Pure: the tests check it without a Sheet. `aliases`: extra
    (Location, other word) rows below the pairs, for the tint only; `stamp`: the fingerprint
    written to Lists!D3."""
    aliases = list(aliases or [])
    leads_id = leads["properties"]["sheetId"]
    clinics = list(dict.fromkeys(location for location, _ in offerings))
    services = list(dict.fromkeys(service for _, service in offerings))
    width = len(services)  # the widest spill: every service (blank Location)
    matches = offerings + aliases  # A:B, the pairs then their other words
    row_count = max(last, len(matches) + 1, 2)
    col_count = HELPER_COL + width
    loc, case = columns["location"], columns["case"]
    loc_ref = f"{_quote(tab)}!${column_letter(loc)}"
    pairs_end = len(offerings) + 1   # the drop-down reads the pairs only
    match_end = len(matches) + 1     # the tint reads the other words too

    requests: list[dict[str, Any]] = []
    if lists is None:
        lists_id = NEW_SHEET_ID
        while lists_id in taken:
            lists_id += 1
        requests.append({"addSheet": {"properties": {
            "sheetId": lists_id, "title": LISTS_TAB, "hidden": True,
            "gridProperties": {"rowCount": row_count, "columnCount": col_count}}}})
    else:
        lists_id = lists["properties"]["sheetId"]
        requests.append({"updateSheetProperties": {
            "properties": {"sheetId": lists_id, "hidden": True,
                           "gridProperties": {"rowCount": row_count, "columnCount": col_count}},
            "fields": "hidden,gridProperties.rowCount,gridProperties.columnCount"}})

    # A:C, the table and the clinics. The range covers the whole tab height, so rows not sent
    # are cleared: a pair or clinic removed in the database leaves no stale line behind.
    table = [_row("Location", "Service", "Clinics")]
    for index in range(max(len(matches), len(clinics))):
        pair = matches[index] if index < len(matches) else ("", "")
        table.append(_row(*pair, clinics[index] if index < len(clinics) else ""))
    requests.append(_cells(lists_id, 0, row_count, 0, CLINIC_COL + 1, table))

    note = [_row("Written every hour by the outreach system from the database (which clinic offers "
                 "which service). Do not edit: changes are overwritten. A:B: the pairs, then "
                 "the same pairs with other words for each service (for the red mark only). "
                 "D2: the Leads drop-downs before the first run. D3: last write.")]
    if backup is not None:
        note.append(_row(backup))
    requests.append(_cells(lists_id, 0, len(note), HELPER_COL - 1, HELPER_COL, note))
    if stamp:
        requests.append(_cells(lists_id, 2, 3, HELPER_COL - 1, HELPER_COL, [_row(stamp)]))

    # E:..., one formula per Leads row (same number). FILTER and = ignore case, as staff type.
    pairs = f"$A$2:$A${pairs_end}", f"$B$2:$B${pairs_end}"
    helper = [_row(f"Case choices for the {tab} row with the same number")]
    helper += [{} for _ in range(2, first)]
    for number in range(first, last + 1):
        where = f"TRIM({loc_ref}{number})"
        helper.append(_row(
            f'=IF({where}="",TRANSPOSE(UNIQUE({pairs[1]})),'
            f'IFERROR(TRANSPOSE(FILTER({pairs[1]},{pairs[0]}={where})),""))', formula=True))
    requests.append(_cells(lists_id, 0, row_count, HELPER_COL, col_count, helper))

    # Drop-downs as updateCells, not setDataValidation: setDataValidation skips rows a filter
    # hides, so a staff filter left those rows on the old rules (demo Sheet1, 2026-11-26).
    lists_ref = _quote(LISTS_TAB)
    clinic_rule = _one_of(f"={lists_ref}!$C$2:$C${len(clinics) + 1}",
                          "Pick a clinic. The list comes from the database.")
    requests.append(_rules(leads_id, first, loc, [clinic_rule] * (last - first + 1)))
    end_letter = column_letter(col_count - 1)
    requests.append(_rules(leads_id, first, case, [
        _one_of(f"={lists_ref}!$E${number}:${end_letter}${number}",
                "Only the services this row's Location offers.")
        for number in range(first, last + 1)]))

    # Our earlier rule(s) out (highest index first, so the others keep theirs), the new one in.
    for index in sorted(_our_rules(leads), reverse=True):
        requests.append({"deleteConditionalFormatRule": {"sheetId": leads_id, "index": index}})
    loc_cell, case_cell = f"${column_letter(loc)}{first}", f"${column_letter(case)}{first}"
    formula = (
        f'=AND(LEN(TRIM({loc_cell}))>0,LEN(TRIM({case_cell}))>0,'
        f'COUNTIFS(INDIRECT("{lists_ref}!A2:A{match_end}"),TRIM({loc_cell}),'
        f'INDIRECT("{lists_ref}!B2:B{match_end}"),TRIM({case_cell}))=0,N("{MARKER}")=0)'
    )
    requests.append({"addConditionalFormatRule": {"index": 0, "rule": {
        "ranges": [_grid(leads_id, first - 1, last, loc, loc + 1),
                   _grid(leads_id, first - 1, last, case, case + 1)],
        "booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                      "values": [{"userEnteredValue": formula}]},
                        "format": {"backgroundColor": NOT_OFFERED_TINT}}}}})

    summary = {"tab": tab, "clinics": len(clinics), "services": len(services),
               "pairs": len(offerings), "aliases": len(aliases), "rows": f"{first}-{last}",
               "lists_tab": "created" if lists is None else "updated",
               "backup": backup is not None, "requests": len(requests)}
    return Plan(requests, summary)


def _backup(backend: ListsBackend, tab: str, columns: dict[str, int], first: int,
            last: int) -> str:
    """The Location and Case drop-downs as they are now, as runs of equal rules (compact JSON)."""
    keys = ("location", "case")
    ranges = [f"{_quote(tab)}!{column_letter(columns[k])}{first}:{column_letter(columns[k])}{last}"
              for k in keys]
    data = backend.read_validation(ranges)
    blocks = [block for sheet in data.get("sheets") or [] for block in sheet.get("data") or []]
    out: list[dict[str, Any]] = []
    for key, block in zip(keys, blocks, strict=False):
        start = int(block.get("startRow") or (first - 1)) + 1
        run: dict[str, Any] | None = None
        for offset, row in enumerate(block.get("rowData") or []):
            cells = row.get("values") or [{}]
            rule = (cells[0] or {}).get("dataValidation")
            number = start + offset
            if run and run["rule"] == rule and run["to"] == number - 1:
                run["to"] = number
                continue
            if rule is not None:
                run = {"column": key, "from": number, "to": number, "rule": rule}
                out.append(run)
            else:
                run = None
    text = json.dumps({"tab": tab, "runs": out}, separators=(",", ":"), sort_keys=True)
    if len(text) > BACKUP_LIMIT:
        text = json.dumps({"tab": tab, "truncated": True, "runs": out[:20]},
                          separators=(",", ":"), sort_keys=True)[:BACKUP_LIMIT]
    return text


def _find_columns(header: list[Any]) -> dict[str, int]:
    """Location and Case by header text (staff move columns); only these two are needed here."""
    titles = [as_text(t).strip().casefold() for t in header]
    columns = {}
    for key in ("location", "case"):
        name = COLUMNS[key]
        if name.casefold() not in titles:
            raise SheetLayoutError(f"the Sheet is missing column: {name}")
        columns[key] = titles.index(name.casefold())
    return columns


def _our_rules(sheet: dict[str, Any]) -> list[int]:
    found = []
    for index, rule in enumerate(sheet.get("conditionalFormats") or []):
        condition = ((rule.get("booleanRule") or {}).get("condition") or {})
        if any(MARKER in str(v.get("userEnteredValue", "")) for v in condition.get("values") or []):
            found.append(index)
    return found


def _quote(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def _grid(sheet: int, row0: int, row1: int, col0: int, col1: int) -> dict[str, int]:
    return {"sheetId": sheet, "startRowIndex": row0, "endRowIndex": row1,
            "startColumnIndex": col0, "endColumnIndex": col1}


def _row(*texts: str, formula: bool = False) -> dict[str, Any]:
    """Cells as text; only our own helper formulas pass formula=True. A database name that starts
    with "=" (clinic / service names are staff-edited) is written as text, never run as a formula."""
    kind = "formulaValue" if formula else "stringValue"
    return {"values": [{"userEnteredValue": {kind: text}} if text else {} for text in texts]}


def _cell(rows: list[list[Any]], index: int) -> str:
    """One cell of a single-column read ("" when the API left the row or cell out)."""
    row = rows[index] if index < len(rows) else []
    return str(row[0]) if row else ""


def _cells(sheet: int, row0: int, row1: int, col0: int, col1: int,
           rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"updateCells": {"range": _grid(sheet, row0, row1, col0, col1), "rows": rows,
                            "fields": "userEnteredValue"}}


def _rules(sheet: int, first: int, column: int, rules: list[dict[str, Any]]) -> dict[str, Any]:
    """One drop-down rule per row of one column, from row `first` (1-based) down."""
    return {"updateCells": {
        "range": _grid(sheet, first - 1, first - 1 + len(rules), column, column + 1),
        "rows": [{"values": [{"dataValidation": rule}]} for rule in rules],
        "fields": "dataValidation"}}


def _one_of(formula: str, message: str) -> dict[str, Any]:
    return {"condition": {"type": "ONE_OF_RANGE", "values": [{"userEnteredValue": formula}]},
            "strict": False, "showCustomUi": True, "inputMessage": message}


class GoogleListsBackend:
    """gspread over the sheet-worker's service account; the whole spreadsheet (two tabs)."""

    _META = ("properties.title,sheets(properties(sheetId,title,hidden,"
             "gridProperties(rowCount,columnCount)),conditionalFormats)")

    def __init__(self, settings: Settings):
        import gspread  # local: only the sheet-worker and the CLI need it

        client = gspread.service_account(filename=settings.google_sheet_credentials_file)
        self.book = client.open_by_key(settings.google_sheet_id)

    def metadata(self) -> dict[str, Any]:
        return self.book.fetch_sheet_metadata({"fields": self._META})

    def read_values(self, ranges: list[str]) -> list[list[list[Any]]]:
        result = self.book.values_batch_get(ranges)
        return [list(r.get("values") or []) for r in result.get("valueRanges") or []]

    def read_validation(self, ranges: list[str]) -> dict[str, Any]:
        return self.book.fetch_sheet_metadata({
            "ranges": ranges,
            "fields": "sheets(data(startRow,startColumn,rowData(values(dataValidation))))"})

    def batch_update(self, requests: list[dict[str, Any]]) -> None:
        self.book.batch_update({"requests": requests})


def run(settings: Settings, *, dry_run: bool = False, force: bool = False,
        backend: ListsBackend | None = None) -> dict[str, Any]:
    """One run: read the offerings, then sync the Sheet (the CLI's `rpt sheet-lists`)."""
    from ..db import transaction  # local: tests of sync/build_plan need no database

    with transaction() as conn:
        offerings, aliases = load_lists(conn, settings.stride_practice_slug)
    return sync(backend or GoogleListsBackend(settings), offerings, tab=settings.google_sheet_tab,
                header_row=settings.google_sheet_header_row, dry_run=dry_run, force=force,
                aliases=aliases)


_state: dict[str, Any] = {"next": 0.0, "backend": None}


def tick(settings: Settings, *, clock=time.monotonic) -> None:
    """The sheet-worker's hook: at start, then hourly. Never raises: the cadence sync goes on."""
    now = clock()
    if not settings.sheet_sync_enabled or now < _state["next"]:
        return
    _state["next"] = now + RUN_EVERY_SECONDS
    try:
        if _state["backend"] is None:
            _state["backend"] = GoogleListsBackend(settings)
        result = run(settings, backend=_state["backend"])
        log.info("sheet_lists_synced", extra={"event": "sheet_lists_synced", "details": result})
    except (SheetListsRefused, SheetLayoutError) as exc:
        # A setup problem: the next hourly run tries again, the log says why.
        log.warning("sheet_lists_refused", extra={"event": "sheet_lists_refused",
                                                  "details": {"reason": str(exc)}})
    except Exception:
        _state["next"] = now + RETRY_SECONDS
        log.exception("sheet_lists_failed", extra={"event": "sheet_lists_failed"})
