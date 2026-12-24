"""Clinic directory from the database (owner, 2026-11-26: "Laguna Niguel only does pelvic"; every moving
part in the DB, none in code). No database: `clinic_fixture` is DIRECTORY_SQL's row."""

from __future__ import annotations

import inspect
import re
from dataclasses import replace
from datetime import date
from pathlib import Path

import clinic_fixture
import pytest

from rpt_agent import worker
from rpt_agent.observability import WorkflowTrace
from rpt_agent.services import clinic_directory as cd
from rpt_agent.services import demo_form, lead_actions, sheet_direct
from rpt_agent.services.lead_actions import ActionExecution, LeadActionError
from rpt_agent.services.staff_access import FULL_ACCESS

D = clinic_fixture.directory()


class Conn:
    """Answers DIRECTORY_SQL only; counts the reads."""

    def __init__(self, row=None):
        self.row = clinic_fixture.row() if row is None else row
        self.reads = 0

    def execute(self, sql, params=None):
        assert "with clinics as" in sql, sql
        self.reads += 1
        row = self.row

        class Rows:
            def fetchone(self):
                return row
        return Rows()


# --- the rule ------------------------------------------------------------------------------------

@pytest.mark.parametrize(("location", "case", "offered"), [
    ("Laguna Niguel", "Physical Therapy - Pelvic", True),
    ("Laguna Niguel", "pelvic floor", True),           # alias
    ("Laguna Niguel", "Physical Therapy", False),
    ("Laguna Niguel", "knee", False),                  # unmatched -> the default service
    ("Dana Point", "Physical Therapy", True),
    ("Dana Point", "ortho", True),
    ("dana point", "Pelvic", False),                   # unique partial match
    ("Mission Viejo", "Physical Therapy - Pelvic", False),
    ("Irvine", "Physical Therapy", False),
])
def test_offered_follows_the_assignments(location, case, offered):
    assert D.offered(location, case) is offered


def test_not_offered_sentence_names_the_clinic_and_where_the_service_is():
    assert D.not_offered("Laguna Niguel", "Physical Therapy") == (
        "Laguna Niguel only offers Physical Therapy - Pelvic. Physical Therapy is offered at Dana "
        "Point and Mission Viejo.")
    assert D.not_offered("Mission Viejo", "pelvic") == (
        "Mission Viejo only offers Physical Therapy. Physical Therapy - Pelvic is offered at Laguna "
        "Niguel.")
    # Offered, or a side the directory does not know: no refusal here.
    assert D.not_offered("Dana Point", "Physical Therapy") is None
    assert D.not_offered("Irvine", "Physical Therapy") is None


def test_a_service_nobody_offers_and_a_clinic_with_none():
    row = clinic_fixture.row()
    row["pairs"] = [p for p in row["pairs"] if p["service_id"] != clinic_fixture.PELVIC]
    directory = cd.build_directory(1, row)
    assert directory.not_offered("Laguna Niguel", "pelvic") == (
        "Laguna Niguel has no services set up for booking. No clinic offers Physical Therapy - Pelvic "
        "right now.")


def test_one_assignment_change_moves_a_service():
    # The owner's example: tomorrow Dr X takes pelvic at Dana Point too. One row, no code.
    row = clinic_fixture.row()
    row["pairs"].append({"clinic_id": 102, "service_id": clinic_fixture.PELVIC, "therapist_id": 13,
                         "display_name": "Daniel Blank", "credentials": "PT"})
    directory = cd.build_directory(1, row)
    assert directory.offered("Dana Point", "pelvic")
    dana = directory.clinic("Dana Point")
    daniel = next(t for t in dana.therapists if t.name == "Daniel Blank")
    assert daniel.services == ("Physical Therapy", "Physical Therapy - Pelvic")
    assert directory.therapists_text("Dana Point", "pelvic") == "Daniel Blank"
    # The agents learn "only Daniel does pelvic here" from the directory line itself.
    line = directory.clinic_line(dana)
    assert "Daniel Blank (PT; Physical Therapy, Physical Therapy - Pelvic)" in line
    assert "Thao Nguyen (PT; Physical Therapy)" in line
    # A clinic with one service keeps the short form.
    assert "Priya Desai (PT), Marcus Hill (PT)." in directory.clinic_line(directory.clinic("Laguna Niguel"))


def test_clinic_lookup_exact_then_one_clinic_in_the_words():
    assert D.clinic("LAGUNA NIGUEL").name == "Laguna Niguel"
    assert D.clinic("the dana point office").name == "Dana Point"
    assert D.clinic("") is None and D.clinic(None) is None and D.clinic("Irvine") is None
    assert D.default.name == "Laguna Niguel"


# --- what the agents read --------------------------------------------------------------------------

def test_call_variables_contract():
    values = D.call_variables("Laguna Niguel", "Physical Therapy - Pelvic")
    assert set(values) == {"clinic_directory", "clinic_services", "clinic_therapists"}
    assert values["clinic_directory"].splitlines()[0] == (
        "Laguna Niguel: 30100 Town Center Drive, Suite YZ, Laguna Niguel, CA 92677. Phone (949) "
        "276-5401. Front desk Mon-Fri 7:00 AM-7:00 PM, Sat 7:00 AM-1:30 PM, Sun closed. Services: "
        "Physical Therapy - Pelvic. Therapists: Priya Desai (PT), Marcus Hill (PT).")
    assert values["clinic_directory"].splitlines()[2] == (
        "Mission Viejo: 24000 Alicia Parkway, Suite 27, Mission Viejo, CA 92691. Phone (949) "
        "276-5401. Front desk Mon-Fri 7:00 AM-5:00 PM, Sat-Sun closed. Services: Physical Therapy. "
        "Therapists: Daniel Blank (PT), Thao Nguyen (PT), Alan Rome (PT).")
    assert values["clinic_services"] == (
        "Laguna Niguel: Physical Therapy - Pelvic. Dana Point: Physical Therapy. Mission Viejo: "
        "Physical Therapy.")
    assert values["clinic_therapists"] == "Priya Desai, Marcus Hill"
    assert D.call_variables("Irvine", "x")["clinic_therapists"] == ""


def test_hours_text_groups_days_and_says_when_unset():
    assert cd.hours_text(None) == "hours not set"
    assert cd.hours_text({"3": {"open": "08:00", "close": "12:30"}}) == (
        "Mon-Tue closed, Wed 8:00 AM-12:30 PM, Thu-Sun closed")


def test_utc_offsets_follow_daylight_saving():
    assert cd.utc_offsets("America/New_York", date(2026, 11, 26)) == (
        "-05:00 until Mar 13 2027, -04:00 from Mar 14 2027 to Nov 6 2027, -05:00 from Nov 7 2027")
    assert cd.utc_offsets("UTC", date(2026, 11, 26)) == "+00:00"


def test_load_directory_is_one_query_and_an_empty_practice_is_empty():
    conn = Conn()
    directory = cd.load_directory(conn, 1)
    assert conn.reads == 1 and len(directory.clinics) == 3
    empty = cd.load_directory(Conn({"clinics": [], "services": [], "pairs": []}), 1)
    assert empty.clinics == () and empty.default is None and empty.directory_text() == ""


def test_directory_sql_uses_only_active_rows():
    sql = " ".join(cd.DIRECTORY_SQL.split())
    for rule in ("bl.is_active", "ct.is_active", "c.is_active", "ca.is_active"):
        assert rule in sql


# --- worker: one read per practice, variables sent ---------------------------------------------------

def test_worker_sends_the_directory_variables():
    job = worker.Job(9, "lead-9", "call", "+15555550123", "Test Patient", None, None, 0,
                     "assistant", "phone", **D.call_variables("Dana Point", "Physical Therapy"))
    sent = {}

    class Provider:
        def create_vapi_call(self, trace, payload):
            sent.update(payload)
            return "vapi-call-9"

    worker.dispatch_job(WorkflowTrace("worker", "test"), job, Provider())
    values = sent["assistantOverrides"]["variableValues"]
    assert values["clinic_services"].startswith("Laguna Niguel: Physical Therapy - Pelvic.")
    assert values["clinic_therapists"] == "Daniel Blank, Thao Nguyen, Alan Rome"
    assert values["clinic_directory"].count("\n") == 2
    # The contract with the voice prompt (config/vapi_booking_assistant_prompt.md): every
    # {{ variable }} it reads is one the worker sends (names it assigns itself in Liquid aside).
    prompt = Path("config/vapi_booking_assistant_prompt.md").read_text(encoding="utf-8")
    assigned = set(re.findall(r"\{%-?\s*assign\s+(\w+)", prompt))
    read = set(re.findall(r"\{\{-?\s*(\w+)", prompt)) - assigned
    assert {"clinic_directory", "clinic_services", "clinic_therapists", "clinic_location"} <= read
    assert read <= set(values), read - set(values)


def test_claim_reads_the_directory_once_per_practice():
    source = inspect.getsource(worker.claim_jobs)
    assert "if practice_id not in directories" in source
    assert "directory.call_variables(location, case)" in source
    assert "front_desk_open_word(directory.clinic_or_default(location)" in source


# --- Start / Restart refused (Sheet), labels ---------------------------------------------------------

def test_sheet_start_for_a_pair_not_offered_is_refused():
    with pytest.raises(LeadActionError) as refused:
        lead_actions._refuse_not_offered(Conn(), 1, "Laguna Niguel", "Physical Therapy")
    assert refused.value.code == "case_not_offered_at_location"
    assert refused.value.status_code == 422
    assert refused.value.detail.startswith("Laguna Niguel only offers Physical Therapy - Pelvic.")
    # Offered, unknown clinic or no clinic: nothing refused here.
    lead_actions._refuse_not_offered(Conn(), 1, "Dana Point", "Physical Therapy")
    lead_actions._refuse_not_offered(Conn(), 1, "Irvine", "Physical Therapy")
    lead_actions._refuse_not_offered(None, 1, "", "Physical Therapy")  # no read at all


def test_start_and_restart_both_check_the_pair():
    assert "_refuse_not_offered(conn, practice[\"id\"], lead_data.get(\"location\")" in \
        inspect.getsource(lead_actions._start_cadence)
    assert "_refuse_not_offered(conn, practice[\"id\"], lead.get(\"location\")" in \
        inspect.getsource(lead_actions._restart_cadence)


def test_sheet_shows_the_whole_sentence():
    detail = ("Laguna Niguel only offers Physical Therapy - Pelvic. Physical Therapy is offered at "
              "Dana Point and Mission Viejo.")
    outcome = sheet_direct.label_result(ActionExecution(422, {
        "code": "case_not_offered_at_location", "detail": detail, "lead_id": None}))
    assert outcome.status == "Error: " + detail


# --- demo form ---------------------------------------------------------------------------------------

def test_demo_form_options_are_names_only():
    assert demo_form.form_options(D) == {"clinics": [
        {"name": "Laguna Niguel", "is_default": True, "services": ["Physical Therapy - Pelvic"]},
        {"name": "Dana Point", "is_default": False, "services": ["Physical Therapy"]},
        {"name": "Mission Viejo", "is_default": False, "services": ["Physical Therapy"]},
    ]}


def test_payload_has_no_hidden_fields():
    body = cd.clinics_payload(replace(D, clinics=D.clinics[:1]), scope=FULL_ACCESS)
    assert set(body) == {"clinics", "services"}
    assert set(body["clinics"][0]) == {"id", "name", "is_default", "address", "phone", "timezone",
                                       "services", "therapists"}


# --- the front desk number in texts comes from the clinic (integration lead, 2026-11-26) ----------------

def test_front_desk_phone_is_the_clinics_else_the_defaults():
    clinics = [replace(c, phone=f"(949) 000-000{i}") for i, c in
               enumerate(clinic_fixture.directory().clinics, start=1)]
    directory = replace(clinic_fixture.directory(), clinics=tuple(clinics))
    assert directory.front_desk_phone("Dana Point") == "(949) 000-0002"
    assert directory.front_desk_phone("nowhere") == "(949) 000-0001"  # Laguna Niguel = default
    assert directory.front_desk_phone(None) == "(949) 000-0001"
    no_phones = replace(directory, clinics=tuple(replace(c, phone=None) for c in clinics))
    assert no_phones.front_desk_phone("Dana Point") == ""


class _PhoneConn:
    """Answers FRONT_DESK_PHONE_SQL (and nothing else the texts read) without a database."""

    def __init__(self, phone):
        self.phone, self.params = phone, []

    def execute(self, sql, params=None):
        self.params.append(params)
        phone = self.phone if sql == cd.FRONT_DESK_PHONE_SQL else None

        class _Result:
            def fetchone(_self):
                return {"phone": phone} if phone else None

        return _Result()


def test_texts_name_the_lead_clinics_phone_and_fall_back_to_the_setting(monkeypatch):
    from rpt_agent.config import get_settings
    from rpt_agent.services import sms_agent_texts as texts

    monkeypatch.setattr(texts, "template_body", lambda conn, key, practice_id=None: "Call {front_desk_phone}")
    monkeypatch.setattr(texts, "booking_link", lambda conn, practice_id=None: "")
    settings = get_settings().model_copy(update={"clinic_front_desk_phone": "(000) 000-0000"})
    conn = _PhoneConn("(949) 111-2222")
    assert texts.render(conn, "insurance", practice_id=7, settings=settings,
                        lead_clinic="Dana Point") == "Call (949) 111-2222"
    assert conn.params[-1] == {"practice_id": 7, "clinic": "Dana Point"}
    assert texts.render(_PhoneConn(None), "insurance", settings=settings) == "Call (000) 000-0000"
    assert texts.render(None, "insurance", settings=settings) == "Call (000) 000-0000"
    # A caller that already knows the number (the agent's tools) is not overridden.
    assert texts.render(conn, "insurance", settings=settings,
                        front_desk_phone="(949) 333-4444") == "Call (949) 333-4444"
