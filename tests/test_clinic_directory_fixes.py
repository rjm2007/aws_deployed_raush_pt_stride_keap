"""Breaker fix round for the clinic directory (2026-11-26), no database: bad front desk hours, the
Sheet's aliases and text-only names, skipped unchanged Sheet writes, one directory read per Sheet
poll, the SMS agent's two clocks, the staff assistant's visit times."""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace

import clinic_fixture
import pytest

from rpt_agent.agent import service as agent_service
from rpt_agent.services import clinic_directory as cd
from rpt_agent.services import lead_actions, sheet_direct, sheet_lists
from rpt_agent.services.front_desk import front_desk_open, front_desk_open_word
from rpt_agent.services.sms_agent_context import LeadView, context_block

# --- one bad front desk hours value never stops outreach ---------------------------------------

BAD_DAYS = [{"open": "7:00", "close": "19:00"}, {"open": "07:00", "close": "24:00"},
            {"open": "07:00"}, {"open": "19:00", "close": "07:00"}, "07:00-19:00", ["07:00"]]


@pytest.mark.parametrize("bad", BAD_DAYS)
def test_a_bad_hours_value_reads_closed_and_never_raises(bad, caplog):
    row = clinic_fixture.row()
    row["clinics"][1]["front_desk_hours"] = {str(day): bad for day in range(1, 8)}
    directory = cd.build_directory(1, row)
    # What worker.claim_jobs asks for every claimed job, inside one transaction.
    variables = directory.call_variables("Dana Point", "Ortho")
    assert "Dana Point: " in variables["clinic_directory"]
    assert "Front desk Mon-Sun closed." in variables["clinic_directory"].splitlines()[1]
    assert front_desk_open_word(directory.clinic("Dana Point"),
                                datetime(2026, 11, 30, 15, tzinfo=UTC)) == "no"
    assert "front_desk_hours_invalid" in caplog.text
    # The other clinics keep their hours.
    assert front_desk_open_word(directory.clinic("Laguna Niguel"),
                                datetime(2026, 11, 30, 15, tzinfo=UTC)) == "yes"


def test_only_the_bad_day_closes():
    hours = {**clinic_fixture.LONG, "3": {"open": "7:00", "close": "19:00"}}
    assert cd.hours_text(cd.clean_hours(hours)) == (
        "Mon-Tue 7:00 AM-7:00 PM, Wed closed, Thu-Fri 7:00 AM-7:00 PM, Sat 7:00 AM-1:30 PM, Sun closed")
    # hours_text alone (a caller that skipped clean_hours) does not raise either.
    assert "Wed closed" in cd.hours_text(hours)


def test_a_bad_holiday_close_or_zone_reads_closed():
    clinic = clinic_fixture.directory().clinic("Laguna Niguel")
    monday = datetime(2026, 11, 30, 15, tzinfo=UTC)
    assert front_desk_open(clinic, monday, [{"date": "2026-11-30", "close": "soon"}]) is False
    assert front_desk_open(clinic.__class__(**{**clinic.__dict__, "timezone": "Mars/Base"}),
                           monday) is False


# --- the Sheet: aliases for the tint, names as text, unchanged runs skipped ---------------------

OFFERS = [("Laguna Niguel", "Physical Therapy - Pelvic"), ("Dana Point", "Physical Therapy")]
ALIASES = [("Laguna Niguel", "pelvic"), ("Dana Point", "Ortho")]


def _plan(offers=OFFERS, aliases=ALIASES, stamp=None):
    return sheet_lists.build_plan(
        offers, leads={"properties": {"sheetId": 1}, "conditionalFormats": []}, lists=None,
        tab="Leads", columns={"location": 5, "case": 6}, first=3, last=4, backup=None, taken={1},
        aliases=aliases, stamp=stamp)


def _table(plan):
    cells = next(r["updateCells"] for r in plan.requests
                 if "updateCells" in r and r["updateCells"]["range"]["startColumnIndex"] == 0)
    return [[c.get("userEnteredValue", {}) for c in row["values"]] for row in cells["rows"]]


def test_sheet_tint_accepts_the_case_words_the_backend_accepts():
    assert clinic_fixture.directory().not_offered("Dana Point", "Ortho") is None  # backend: offered
    plan = _plan()
    pairs = [[v.get("stringValue") for v in row[:2]] for row in _table(plan)]
    assert pairs[1:5] == [["Laguna Niguel", "Physical Therapy - Pelvic"],
                          ["Dana Point", "Physical Therapy"],
                          ["Laguna Niguel", "pelvic"], ["Dana Point", "Ortho"]]
    rule = next(r["addConditionalFormatRule"] for r in plan.requests if "addConditionalFormatRule" in r)
    formula = rule["rule"]["booleanRule"]["condition"]["values"][0]["userEnteredValue"]
    assert "A2:A5" in formula and "B2:B5" in formula  # the tint reads the other words too
    helper = next(r["updateCells"] for r in plan.requests
                  if "updateCells" in r and r["updateCells"]["range"]["startColumnIndex"] == 4)
    spill = helper["rows"][-1]["values"][0]["userEnteredValue"]["formulaValue"]
    assert "$B$2:$B$3" in spill and "$B$5" not in spill  # the drop-down lists the names only


def test_load_lists_adds_aliases_once_and_skips_the_name_itself():
    rows = [{"location_name": "Dana Point", "case_type_name": "Physical Therapy",
             "aliases": ["ortho", "Physical therapy", "ortho", " pt "]},
            {"location_name": "Laguna Niguel", "case_type_name": "Physical Therapy - Pelvic",
             "aliases": None}]
    conn = SimpleNamespace(execute=lambda sql, params: SimpleNamespace(fetchall=lambda: rows))
    offerings, aliases = sheet_lists.load_lists(conn, "rausch-pt")
    assert offerings == [("Dana Point", "Physical Therapy"),
                         ("Laguna Niguel", "Physical Therapy - Pelvic")]
    assert aliases == [("Dana Point", "ortho"), ("Dana Point", "pt")]


def test_a_database_name_starting_with_equals_is_written_as_text():
    plan = _plan(offers=[("=IMPORTXML(\"x\")", "=HYPERLINK(\"y\")")], aliases=[])
    values = [v for row in _table(plan) for v in row if v]
    assert all("formulaValue" not in v for v in values)
    assert {"stringValue": "=IMPORTXML(\"x\")"} in values
    # Our own helper formulas still go in as formulas.
    helper = next(r["updateCells"] for r in plan.requests
                  if "updateCells" in r and r["updateCells"]["range"]["startColumnIndex"] == 4)
    assert "formulaValue" in helper["rows"][-1]["values"][0]["userEnteredValue"]


class Book:
    """A Lists tab that already has a backup (D2) and a fingerprint (D3)."""

    def __init__(self, stamp=""):
        self.stamp = stamp
        self.updates = []
        ours = {"booleanRule": {"condition": {"values": [
            {"userEnteredValue": f'=N("{sheet_lists.MARKER}")=0'}]}}}
        self.sheets = [
            {"properties": {"sheetId": 0, "title": "Leads",
                            "gridProperties": {"rowCount": 6, "columnCount": 9}},
             "conditionalFormats": [ours]},
            {"properties": {"sheetId": 9, "title": "Lists"}}]

    def metadata(self):
        return {"properties": {"title": "Copy of Lead_Sheet"}, "sheets": self.sheets}

    def read_values(self, ranges):
        assert ranges[1].endswith("!D2:D3")
        return [[["Name", "Location", "Case"]], [["{\"runs\":[]}"], [self.stamp]]]

    def read_validation(self, ranges):
        raise AssertionError("the backup is kept")

    def batch_update(self, requests):
        self.updates.append(requests)


def test_unchanged_offerings_skip_the_write_and_a_new_day_or_change_writes():
    day = date(2026, 11, 26)
    book = Book()
    first = sheet_lists.sync(book, OFFERS, aliases=ALIASES, tab="Leads", header_row=2, today=day)
    assert first["written"] and len(book.updates) == 1
    stamp = next(r["updateCells"] for r in book.updates[0] if "updateCells" in r
                 and r["updateCells"]["range"]["startRowIndex"] == 2
                 and r["updateCells"]["range"]["startColumnIndex"] == 3)
    book.stamp = stamp["rows"][0]["values"][0]["userEnteredValue"]["stringValue"]
    again = sheet_lists.sync(book, OFFERS, aliases=ALIASES, tab="Leads", header_row=2, today=day)
    assert again["written"] is False and again["unchanged"] and len(book.updates) == 1
    sheet_lists.sync(book, OFFERS[:1], aliases=ALIASES, tab="Leads", header_row=2, today=day)
    sheet_lists.sync(book, OFFERS, aliases=ALIASES, tab="Leads", header_row=2,
                     today=date(2026, 11, 27))
    assert len(book.updates) == 3  # an offering change and the daily repair both write
    book.sheets[0]["conditionalFormats"] = []  # staff deleted our rule: written again
    sheet_lists.sync(book, OFFERS, aliases=ALIASES, tab="Leads", header_row=2, today=day)
    assert len(book.updates) == 4


# --- one clinic directory read per Sheet poll ---------------------------------------------------

def test_a_sheet_poll_reads_the_directory_once_for_every_start():
    reads = []

    class Conn:
        def execute(self, sql, params=None):
            assert "with clinics as" in sql
            reads.append(1)
            return SimpleNamespace(fetchone=clinic_fixture.row)

    seen = []

    def fake_execute(**kwargs):
        cache = kwargs["directories"]
        seen.append(id(cache))
        for _ in range(2):
            with pytest.raises(lead_actions.LeadActionError):
                lead_actions._refuse_not_offered(Conn(), 1, "Laguna Niguel", "Ortho",
                                                 directories=cache)
        return lead_actions.ActionExecution(200, {"result": "cadence_started", "lead_id": None})

    original = sheet_direct.execute_lead_action
    sheet_direct.execute_lead_action = fake_execute
    try:
        request = SimpleNamespace(action="start_cadence", lead_id=None,
                                  lead=SimpleNamespace(model_dump=lambda mode: {}))
        trace = SimpleNamespace(log=lambda *a, **k: None)
        token = sheet_direct._directories.set({})
        try:
            for _ in range(3):
                sheet_direct._execute(request, "00000000-0000-0000-0000-000000000001", trace)
        finally:
            sheet_direct._directories.reset(token)
    finally:
        sheet_direct.execute_lead_action = original
    assert len(set(seen)) == 1 and len(reads) == 1  # 6 checks, one query
    assert sheet_direct._directories.get() is None  # nothing leaks past the batch


# --- SMS agent: calling hours in the practice zone, visits in the clinic zone -------------------

def test_sms_context_keeps_calling_time_in_the_practice_zone():
    lead = LeadView(is_new_person=False, first_name="Sam", last_name="Test",
                    date_of_birth=date(1990, 3, 14), clinic="Laguna Niguel",
                    service="Physical Therapy - Pelvic", referral_word="pelvic",
                    status="in_progress", cadence_state="active", needs_review=False,
                    review_reason="", booked_visit="", recent_calls=[])
    # 4:30 PM Pacific = 7:30 PM Eastern, the evening before a new day in neither zone.
    now = datetime(2026, 11, 30, 0, 30, tzinfo=UTC)
    text = context_block(lead, now=now, front_desk_open=False, booking_link=None,
                         front_desk_phone="x", timezone="America/Los_Angeles",
                         visit_timezone="America/New_York")
    assert "4:30 PM clinic time (PST)" in text  # the worker's calling clock
    assert "- Clinic UTC offset: -08:00" in text  # callbacks, as lead_status._practice_clock
    assert "patient's clinic time: now 7:30 PM EST there, Sunday" in text
    same = context_block(lead, now=now, front_desk_open=False, booking_link=None,
                         front_desk_phone="x", timezone="America/Los_Angeles",
                         visit_timezone="America/Los_Angeles")
    assert "Visit times" not in same


def test_sms_live_context_reads_the_calling_zone_like_the_worker():
    from rpt_agent.services import sms_agent_context

    assert "coalesce(l.timezone,p.timezone) as calling_tz" in sms_agent_context.LEAD_SQL


# --- staff assistant: a visit in its own clinic's zone -------------------------------------------

def test_assistant_reads_a_visit_in_its_clinic_zone():
    start = datetime(2026, 12, 1, 14, tzinfo=UTC)
    item = agent_service._visit_times({"start_utc": start, "end_utc": start, "tag": "elliot",
                                       "_zone": "America/New_York"})
    assert item == {"tag": "elliot", "starts": "Tue 2026-12-01 09:00 AM EST",
                    "ends": "Tue 2026-12-01 09:00 AM EST"}
    fallback = agent_service._visit_times({"start_utc": start, "_zone": "Nowhere/Zone"})
    assert fallback["starts"] == "Tue 2026-12-01 06:00 AM PST"
