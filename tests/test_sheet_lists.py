"""DB-driven Location/Case drop-downs in the Sheet (services/sheet_lists.py) with a fake Sheet."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from rpt_agent.services import sheet_lists
from rpt_agent.services.google_sheet import SheetLayoutError
from rpt_agent.services.sheet_lists import MARKER, SheetListsRefused, load_offerings, sync, tick

HEADER = ["Name", "Phone Number", "Email", "Gender", "Date Of Birth", "Location", "Case", "Action"]
OFFERS = [
    ("Laguna Niguel", "Physical Therapy - Pelvic"),
    ("Dana Point", "Physical Therapy"),
    ("Mission Viejo", "Physical Therapy"),
]
OLD_RULE = {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": "Physical Therapy"}]}}


class FakeBook:
    """The four spreadsheet calls sheet_lists makes; records every write."""

    def __init__(self, title="Copy of Copy of Lead_Sheet", rows=6, lists=False, backup="",
                 rules=None, header=None):
        self.title = title
        self.sheets = [{"properties": {"sheetId": 0, "title": "Leads",
                                       "gridProperties": {"rowCount": rows, "columnCount": 20}},
                        "conditionalFormats": list(rules or [])}]
        if lists:
            self.sheets.append({"properties": {"sheetId": 99, "title": "Lists", "hidden": True,
                                               "gridProperties": {"rowCount": 3, "columnCount": 5}}})
        self.backup = backup
        self.header = header or HEADER
        self.updates: list[list[dict]] = []
        self.validation_reads: list[list[str]] = []
        self.value_reads: list[list[str]] = []

    def metadata(self):
        return {"properties": {"title": self.title}, "sheets": self.sheets}

    def read_values(self, ranges):
        self.value_reads.append(ranges)
        out = [[list(self.header)]]
        if len(ranges) > 1:
            out.append([[self.backup]] if self.backup else [])
        return out

    def read_validation(self, ranges):
        self.validation_reads.append(ranges)
        rows = [{"values": [{"dataValidation": OLD_RULE}]}] * 4
        return {"sheets": [{"data": [{"startRow": 2, "rowData": rows},
                                     {"startRow": 2, "rowData": rows}]}]}

    def batch_update(self, requests):
        self.updates.append(requests)


def _run(book, **kw):
    return sync(book, OFFERS, tab="Leads", header_row=2, **kw)


def _of(requests, kind):
    return [r[kind] for r in requests if kind in r]


def _drop_downs(requests):
    """Each row's drop-down as {"range", "rule"}, read back from the updateCells requests."""
    out = []
    for cells in _of(requests, "updateCells"):
        if cells["fields"] != "dataValidation":
            continue
        g = cells["range"]
        for offset, row in enumerate(cells["rows"]):
            out.append({"range": {**g, "startRowIndex": g["startRowIndex"] + offset,
                                  "endRowIndex": g["startRowIndex"] + offset + 1},
                        "rule": row["values"][0]["dataValidation"]})
    return out


def _cells_at(requests, column):
    return next(c for c in _of(requests, "updateCells") if c["range"]["startColumnIndex"] == column)


def test_first_run_creates_hidden_tab_backs_up_and_writes_once():
    book = FakeBook()
    out = _run(book)
    assert len(book.updates) == 1  # one all-or-nothing batchUpdate
    reqs = book.updates[0]
    sheet = _of(reqs, "addSheet")[0]["properties"]
    assert sheet["title"] == "Lists" and sheet["hidden"] and sheet["sheetId"] != 0
    assert out["backup"] is True and out["lists_tab"] == "created"
    assert out == {**out, "clinics": 3, "services": 2, "pairs": 3, "rows": "3-6", "written": True}
    # The backup (D2) holds the old Leads rules as runs, before anything is replaced.
    note = _cells_at(reqs, 3)
    backup = json.loads(note["rows"][1]["values"][0]["userEnteredValue"]["stringValue"])
    assert backup["runs"][0] == {"column": "location", "from": 3, "to": 6, "rule": OLD_RULE}
    assert book.validation_reads == [["'Leads'!F3:F6", "'Leads'!G3:G6"]]


def test_table_comes_from_the_database_and_clears_old_lines():
    book = FakeBook()
    _run(book)
    table = _cells_at(book.updates[0], 0)
    # Whole tab height: a pair removed in the database leaves no stale row behind.
    assert table["range"]["endRowIndex"] == 6 and table["fields"] == "userEnteredValue"
    cells = [[v.get("userEnteredValue", {}).get("stringValue", "") for v in r["values"]]
             for r in table["rows"]]
    assert cells[0] == ["Location", "Service", "Clinics"]
    assert cells[1] == ["Laguna Niguel", "Physical Therapy - Pelvic", "Laguna Niguel"]
    assert cells[3] == ["Mission Viejo", "Physical Therapy", "Mission Viejo"]


def test_each_case_cell_drops_down_its_own_rows_services():
    book = FakeBook()
    _run(book)
    reqs = book.updates[0]
    rules = _drop_downs(reqs)
    location = rules[0]
    cases = [r for r in rules if r["range"]["startColumnIndex"] == 6]
    assert location["range"]["startColumnIndex"] == 5
    assert location["rule"]["condition"]["values"][0]["userEnteredValue"] == "='Lists'!$C$2:$C$4"
    assert [c["range"]["startRowIndex"] for c in cases] == [2, 3, 4, 5]
    assert all(c["range"]["startColumnIndex"] == 6 for c in cases)
    assert cases[0]["rule"]["condition"] == {
        "type": "ONE_OF_RANGE", "values": [{"userEnteredValue": "='Lists'!$E$3:$F$3"}]}
    # Not strict: a typed value is kept and the backend refuses a wrong pair with a reason.
    assert all(c["rule"]["strict"] is False and c["rule"]["showCustomUi"] for c in rules)
    helper = _cells_at(reqs, 4)
    formula = helper["rows"][2]["values"][0]["userEnteredValue"]["formulaValue"]  # Lists row 3
    assert "'Leads'!$F3" in formula and "FILTER($B$2:$B$4,$A$2:$A$4=TRIM('Leads'!$F3))" in formula
    assert "UNIQUE($B$2:$B$4)" in formula  # blank Location: every service
    assert helper["range"]["endColumnIndex"] == 6  # E:F, the widest spill (2 services)


def test_rerun_replaces_its_own_format_rule_keeps_staff_rules_and_backup():
    staff = {"booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                           "values": [{"userEnteredValue": "=$H3=\"Start\""}]}}}
    ours = {"booleanRule": {"condition": {"type": "CUSTOM_FORMULA",
                                          "values": [{"userEnteredValue": f'=N("{MARKER}")=0'}]}}}
    book = FakeBook(lists=True, backup='{"runs":[]}', rules=[staff, ours, ours])
    out = _run(book)
    reqs = book.updates[0]
    assert _of(reqs, "addSheet") == []
    assert _of(reqs, "updateSheetProperties")[0]["properties"]["sheetId"] == 99
    assert [d["index"] for d in _of(reqs, "deleteConditionalFormatRule")] == [2, 1]
    added = _of(reqs, "addConditionalFormatRule")[0]["rule"]
    formula = added["booleanRule"]["condition"]["values"][0]["userEnteredValue"]
    assert MARKER in formula and "COUNTIFS(INDIRECT(\"'Lists'!A2:A4\"),TRIM($F3)" in formula
    assert out["backup"] is False and book.validation_reads == []  # backup kept, not redone
    note = _cells_at(reqs, 3)
    assert note["range"]["endRowIndex"] == 1  # only the note: D2 (backup) untouched


def test_same_input_same_requests():
    a, b = FakeBook(lists=True, backup="x"), FakeBook(lists=True, backup="x")
    _run(a)
    _run(b)
    assert a.updates == b.updates


def test_dry_run_writes_nothing():
    book = FakeBook()
    out = _run(book, dry_run=True)
    assert book.updates == [] and out["written"] is False and out["requests"] > 0


def test_production_sheet_refused_unless_forced():
    book = FakeBook(title="Lead_Sheet")
    with pytest.raises(SheetListsRefused, match="production guard"):
        _run(book)
    assert book.updates == []
    _run(book, force=True)
    assert len(book.updates) == 1


def test_empty_database_never_wipes_the_drop_downs():
    book = FakeBook()
    with pytest.raises(SheetListsRefused):
        sync(book, [], tab="Leads", header_row=2)
    assert book.updates == [] and book.value_reads == []


def test_missing_case_column_or_tab_refused():
    with pytest.raises(SheetLayoutError, match="Case"):
        _run(FakeBook(header=[h for h in HEADER if h != "Case"]))
    with pytest.raises(SheetLayoutError, match="no \"Leads2\" tab"):
        sync(FakeBook(), OFFERS, tab="Leads2", header_row=2)


def test_rows_capped_and_moved_columns_followed():
    header = ["Name", "Phone Number", "Case", "Location", "Action"]
    book = FakeBook(rows=10_000, header=header)
    out = _run(book)
    assert out["rows"] == f"3-{sheet_lists.MAX_ROWS}"
    rules = _drop_downs(book.updates[0])
    assert rules[0]["range"]["startColumnIndex"] == 3 and rules[-1]["range"]["startColumnIndex"] == 2


def test_tab_name_with_quote_is_escaped():
    book = FakeBook()
    book.sheets[0]["properties"]["title"] = "Rausch's Leads"
    sync(book, OFFERS, tab="Rausch's Leads", header_row=2)
    assert book.value_reads[0][0] == "'Rausch''s Leads'!2:2"


def test_load_offerings_reads_the_view_for_the_practice():
    seen = {}

    class Conn:
        def execute(self, sql, params):
            seen["sql"], seen["params"] = sql, params
            return SimpleNamespace(fetchall=lambda: [
                {"location_name": "Laguna Niguel", "case_type_name": "Physical Therapy - Pelvic"}])

    assert load_offerings(Conn(), "rausch-pt") == [("Laguna Niguel", "Physical Therapy - Pelvic")]
    assert "v_location_services" in seen["sql"] and seen["params"] == ("rausch-pt",)


def test_tick_runs_at_start_then_hourly_and_never_raises(monkeypatch):
    calls = []
    monkeypatch.setattr(sheet_lists, "_state", {"next": 0.0, "backend": object()})

    def fake_run(settings, backend):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("Sheets API down")
        return {}

    monkeypatch.setattr(sheet_lists, "run", fake_run)
    settings = SimpleNamespace(sheet_sync_enabled=True)
    tick(settings, clock=lambda: 100.0)
    tick(settings, clock=lambda: 200.0)  # within the hour: nothing
    assert len(calls) == 1
    tick(settings, clock=lambda: 100.0 + 3600)  # fails: logged, retried sooner
    assert len(calls) == 2
    tick(settings, clock=lambda: 100.0 + 3600 + sheet_lists.RETRY_SECONDS)
    assert len(calls) == 3
    tick(SimpleNamespace(sheet_sync_enabled=False), clock=lambda: 1e9)
    assert len(calls) == 3


def test_drop_downs_reach_rows_a_filter_hides():
    # setDataValidation skips rows hidden by a filter (demo Sheet1 had a Gender filter hiding rows
    # 3-16, 2026-11-26), so every rule goes in as cells: one request per column, every row.
    book = FakeBook()
    _run(book)
    reqs = book.updates[0]
    assert not _of(reqs, "setDataValidation")
    rows = [r["range"]["startRowIndex"] for r in _drop_downs(reqs) if r["range"]["startColumnIndex"] == 6]
    assert rows == list(range(2, 6))
