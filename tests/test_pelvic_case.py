"""A pelvic case is never general Physical Therapy (production chat simulation 4h, 2026-12-11).

A lead whose Sheet case was "Pelvic floor" matched no service name or alias, fell back to the default
service (Physical Therapy Evaluation) and Elliot offered an orthopedic therapist. Any case with a
word starting "pelvic" now means a pelvic service: the one it fits ("female pelvic floor"), else
WHICH_SERVICE (female or male?), never the default. No database: rows are built by hand; the SQL side
is in test_therapist_gender_integration.py."""

import clinic_fixture
import pytest

from rpt_agent.config import get_settings
from rpt_agent.services import slot_booking
from rpt_agent.services.clinic_directory import build_directory, not_offered_refusal, pelvic_fits

FEMALE, MALE = "Pelvic Health Evaluation - Female", "Pelvic Health Evaluation - Male"
GENERAL = "Physical Therapy Evaluation"
NAMES = [FEMALE, MALE, GENERAL]


def production_like():
    """Production's services (2026-12-11): the default general evaluation and the two pelvic ones,
    with the aliases production has; Danielle (female) at Laguna Niguel and Analise at Mission Viejo
    see both pelvic services, Sarah only the general one."""
    row = clinic_fixture.row()
    row["services"] = [
        {"id": 1, "name": GENERAL, "aliases": ["physical therapy", "ortho"], "is_default": True,
         "stride_appointment_type_id": 1571, "duration_minutes": 60},
        {"id": 2, "name": MALE, "aliases": ["physical therapy - pelvic", "male pelvic floor"],
         "is_default": False, "stride_appointment_type_id": 1570, "duration_minutes": 30},
        {"id": 3, "name": FEMALE, "aliases": ["female pelvic floor"], "is_default": False,
         "stride_appointment_type_id": 1572, "duration_minutes": 45},
    ]

    def pair(clinic_id, service_id, therapist_id, name):
        return {"clinic_id": clinic_id, "service_id": service_id, "therapist_id": therapist_id,
                "display_name": name, "credentials": "PT"}

    row["pairs"] = [
        pair(101, 2, 21, "Danielle Simons"), pair(101, 3, 21, "Danielle Simons"),
        pair(103, 2, 22, "Analise Richtsmeier"), pair(103, 3, 22, "Analise Richtsmeier"),
        pair(103, 1, 23, "Sarah Young"), pair(102, 1, 23, "Sarah Young"),
    ]
    return build_directory(1, row)


@pytest.mark.parametrize(("case", "fits"), [
    ("Pelvic floor", [FEMALE, MALE]), ("pelvic PT", [FEMALE, MALE]),
    ("Pelvic Health", [FEMALE, MALE]), ("pelvis pain", []), ("hip / pelvis fracture", []),
    ("female pelvic floor", [FEMALE]), ("Pelvic floor - women's health", [FEMALE]),
    ("pelvic male", [MALE]), ("Men's pelvic health", [MALE]),
    ("male or female pelvic", [FEMALE, MALE]),
    ("ortho", []), ("knee", []), ("", []), (None, []), ("female", []),
])
def test_pelvic_fits(case, fits):
    assert pelvic_fits(case, NAMES) == fits


def sheet_row(case):
    return {"lead": {"location": "Laguna Niguel", "lead_type": case},
            "location_names": "Laguna Niguel, Mission Viejo",
            "location": {"id": 1, "name": "Laguna Niguel", "timezone": "America/Los_Angeles"},
            "case_type": None, "clinicians": [], "case_type_names": ", ".join(sorted(NAMES))}


@pytest.mark.parametrize("case", ["Pelvic floor", "pelvic PT", "Pelvic Health", "pelvic floor PT"])
def test_a_pelvic_sheet_case_asks_female_or_male(case):
    # Was the default (SQL) / UNKNOWN_SERVICE (here): never a general PT search.
    with pytest.raises(ValueError, match=f"WHICH_SERVICE: {case} could be {FEMALE} or {MALE}"):
        slot_booking._context_from_row(sheet_row(case), None, "", get_settings())
    with pytest.raises(ValueError, match="WHICH_SERVICE"):
        slot_booking._context_from_row(sheet_row(""), None, case, get_settings())


def test_a_pelvic_case_with_no_pelvic_service_is_unknown_not_the_default():
    row = {**sheet_row("Pelvic floor"), "case_type_names": GENERAL}
    with pytest.raises(ValueError, match="UNKNOWN_SERVICE: we don't book Pelvic floor"):
        slot_booking._context_from_row(row, None, "", get_settings())


def test_directory_never_reads_a_pelvic_case_as_general_pt():
    directory = production_like()
    for case in ("Pelvic floor", "pelvic PT", "Pelvic Health"):
        assert directory.service(case) is None, case
        assert [s.name for s in directory.ambiguous(case)] == [FEMALE, MALE], case
    assert directory.service("female pelvic").name == FEMALE
    assert directory.service("Pelvic floor (male)").name == MALE
    assert directory.ambiguous("female pelvic") == []
    # Exact names and aliases, "ortho", an empty or unknown case: as before.
    assert directory.service("female pelvic floor").name == FEMALE
    assert directory.service("physical therapy - pelvic").name == MALE
    assert directory.service("Ortho").name == GENERAL
    assert directory.service("knee").name == GENERAL
    assert directory.service("").name == GENERAL
    # "pelvis" is a bone, not pelvic floor (reviewer 2026-12-11): general PT as before.
    assert directory.service("hip / pelvis fracture").name == GENERAL
    assert directory.ambiguous("pelvis pain") == []
    assert directory.service("pelvic floor", spoken=True) is None


def test_sheet_start_of_a_pelvic_floor_lead_asks_staff_to_pick():
    directory = production_like()
    refusal = not_offered_refusal(None, 1, "Mission Viejo", "Pelvic floor", cache={1: directory})
    assert refusal == (f"Case Pelvic floor could be {FEMALE} or {MALE}. Pick one from the Case "
                       "drop-down.")
    assert not_offered_refusal(None, 1, "Mission Viejo", "female pelvic floor",
                               cache={1: directory}) is None


def test_elliot_is_told_only_the_pelvic_therapists():
    directory = production_like()
    # Was every therapist at the clinic, Sarah Young (general PT) included.
    assert directory.therapists_text("Mission Viejo", "Pelvic floor") == "Analise Richtsmeier"
    assert directory.therapists_text("Mission Viejo", "female pelvic") == "Analise Richtsmeier"
    assert directory.therapists_text("Mission Viejo", "ortho") == "Sarah Young"
    assert directory.therapists_text("Laguna Niguel", "Pelvic floor") == "Danielle Simons"


def only_male_pelvic():
    """A practice with the general service and only the male pelvic evaluation (breaker 2026-12-11)."""
    row = clinic_fixture.row()
    row["services"] = [
        {"id": 1, "name": GENERAL, "aliases": [], "is_default": True,
         "stride_appointment_type_id": 1571, "duration_minutes": 60},
        {"id": 2, "name": MALE, "aliases": [], "is_default": False,
         "stride_appointment_type_id": 1570, "duration_minutes": 30}]
    row["pairs"] = [{"clinic_id": 103, "service_id": 2, "therapist_id": 22,
                     "display_name": "Analise Richtsmeier", "credentials": "PT"},
                    {"clinic_id": 103, "service_id": 1, "therapist_id": 23,
                     "display_name": "Sarah Young", "credentials": "PT"}]
    return build_directory(1, row)


def test_a_pelvic_case_no_pelvic_service_fits_gets_nobody_and_is_refused():
    directory = only_male_pelvic()
    # Was every therapist at the clinic (Sarah Young, general PT) and a Sheet Start allowed.
    assert directory.therapists_text("Mission Viejo", "female pelvic floor") == ""
    assert not_offered_refusal(None, 1, "Mission Viejo", "female pelvic floor",
                               cache={1: directory}) == (
        "Case female pelvic floor is not a pelvic service we book. Pick one from the Case drop-down.")
    # The one pelvic service there is still found; general cases as before.
    assert directory.therapists_text("Mission Viejo", "pelvic floor") == "Analise Richtsmeier"
    assert not_offered_refusal(None, 1, "Mission Viejo", "knee", cache={1: directory}) is None


class FakeConn:
    """Answers the one slot_offers lookup _picked_service makes (the service offered on this call)."""

    def __init__(self, offered):
        self.offered, self.asked = offered, []

    def execute(self, sql, params):
        self.asked.append(params)
        return self

    def fetchone(self):
        return {"name": self.offered} if self.offered else None


def which(case="Pelvic floor"):
    try:
        slot_booking._context_from_row(sheet_row(case), None, "", get_settings())
    except slot_booking.WhichService as error:
        return error
    raise AssertionError("no WHICH_SERVICE")


def test_a_tool_call_with_no_case_uses_the_service_offered_on_this_call():
    # Breaker 2026-12-11: book_appointment with no case_type ("never case_type", prompt step 3g)
    # after a Female search asked female or male again.
    row = {**sheet_row("Pelvic floor"), "lead": {"id": "lead-1", "lead_type": "Pelvic floor"}}
    error = which()
    assert error.fits == [FEMALE, MALE]
    conn = FakeConn(FEMALE)
    assert slot_booking._picked_service(conn, row, "", "call-1", error) == FEMALE
    assert conn.asked[0][0] == "call-1" and conn.asked[0][3] == [FEMALE, MALE]
    # Nothing offered on this call, no call, or a case said on the call: still ask.
    assert slot_booking._picked_service(FakeConn(None), row, "", "call-1", error) is None
    assert slot_booking._picked_service(FakeConn(FEMALE), row, "", None, error) is None
    assert slot_booking._picked_service(FakeConn(FEMALE), row, "pelvic", "call-1", error) is None


@pytest.mark.parametrize(("said", "picked"), [
    ("male", MALE), ("Male", MALE), ("men", MALE), ("a male", MALE), ("female", FEMALE),
    ("woman", FEMALE), ("knee", None),
])
def test_a_bare_gender_word_picks_that_pelvic_evaluation_for_a_pelvic_lead(said, picked):
    # Breaker 2026-12-11: "male" is in both pelvic names (WHICH_SERVICE again), "men" in none.
    row = {**sheet_row("Pelvic floor"), "lead": {"id": "lead-1", "lead_type": "Pelvic floor"}}
    error = ValueError("UNKNOWN_SERVICE: x")
    assert slot_booking._picked_service(FakeConn(None), row, said, "call-1", error) == picked
    # Not for a lead whose case is not pelvic.
    knee = {**row, "lead": {"id": "lead-1", "lead_type": "knee"}}
    assert slot_booking._picked_service(FakeConn(None), knee, said, "call-1", error) is None
