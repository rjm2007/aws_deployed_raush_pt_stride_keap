"""A therapist or gender not at the patient's clinic (owner, 2026-11-29): the reply names the clinics
where that therapist / that gender does see the patient's service, or says no clinic has one.

Real call: a Dana Point patient (Physical Therapy Evaluation, only male therapists) asked for a woman
and the agent suggested Mission Viejo, which has no female therapist either. No database: the
directory is DIRECTORY_SQL's row built by hand, the demo's data."""

import contextlib
from datetime import datetime
from zoneinfo import ZoneInfo

import clinic_fixture
import pytest

from rpt_agent.config import get_settings
from rpt_agent.services import slot_booking, sms_agent_tools
from rpt_agent.services.clinic_directory import DIRECTORY_SQL, build_directory

PT, PELVIC_MALE, PELVIC_FEMALE = 1, 2, 3
LAGUNA, DANA, MISSION = 101, 102, 103
PRIYA, MARCUS, DANIEL, THAO, ALAN, NORA = 11, 12, 13, 14, 15, 16
GENDER = {PRIYA: "female", MARCUS: "male", DANIEL: "male", THAO: "male", ALAN: "male",
          NORA: "female"}
NAMES = {PRIYA: "Priya Desai", MARCUS: "Marcus Hill", DANIEL: "Daniel Blank", THAO: "Thao Nguyen",
         ALAN: "Alan Rome", NORA: "Nora Diaz"}


def row(*extra_pairs):
    """The demo: Laguna Niguel does both pelvic evaluations (Priya, Marcus); Dana Point and Mission
    Viejo do Physical Therapy Evaluation (Daniel, Thao, Alan, all male)."""
    data = clinic_fixture.row()
    data["services"] = [
        {"id": PT, "name": "Physical Therapy Evaluation", "aliases": [], "is_default": True,
         "stride_appointment_type_id": 1571, "duration_minutes": 60},
        {"id": PELVIC_MALE, "name": "Pelvic Health Evaluation - Male", "aliases": [],
         "is_default": False, "stride_appointment_type_id": 1570, "duration_minutes": 30},
        {"id": PELVIC_FEMALE, "name": "Pelvic Health Evaluation - Female", "aliases": [],
         "is_default": False, "stride_appointment_type_id": 1572, "duration_minutes": 45},
    ]
    pairs = [(LAGUNA, service, tid) for service in (PELVIC_MALE, PELVIC_FEMALE)
             for tid in (PRIYA, MARCUS)]
    pairs += [(clinic, PT, tid) for clinic in (DANA, MISSION) for tid in (DANIEL, THAO, ALAN)]
    data["pairs"] = [{"clinic_id": c, "service_id": s, "therapist_id": t, "display_name": NAMES[t],
                      "credentials": "PT", "gender": GENDER[t]}
                     for c, s, t in [*pairs, *extra_pairs]]
    return data


def directory(*extra_pairs):
    return build_directory(1, row(*extra_pairs))


def clinician(tid):
    return {"id": tid, "display_name": NAMES[tid], "credentials": "PT", "gender": GENDER[tid]}


def context(clinic=DANA, service=PT):
    names = {LAGUNA: "Laguna Niguel", DANA: "Dana Point", MISSION: "Mission Viejo"}
    services = {PT: "Physical Therapy Evaluation", PELVIC_MALE: "Pelvic Health Evaluation - Male",
                PELVIC_FEMALE: "Pelvic Health Evaluation - Female"}
    people = (PRIYA, MARCUS) if clinic == LAGUNA else (ALAN, DANIEL, THAO)
    return slot_booking.BookingContext(
        lead={"id": "lead-1", "practice_id": 1, "location": names[clinic]},
        location={"id": clinic, "name": names[clinic], "timezone": "America/Los_Angeles"},
        case_type={"id": service, "name": services[service], "duration_minutes": 60},
        clinicians=[clinician(tid) for tid in people],
        now_local=datetime(2026, 11, 29, 9, 0, tzinfo=ZoneInfo("America/Los_Angeles")),
        settings=get_settings(),
    )


class Conn:
    """Answers DIRECTORY_SQL only and counts the queries."""

    def __init__(self, data):
        self.data, self.queries = data, 0

    def execute(self, sql, params=None):
        assert sql == DIRECTORY_SQL and params == {"practice_id": 1}
        self.queries += 1
        data = self.data

        class Rows:
            def fetchone(self):
                return data

        return Rows()

    def transaction(self):
        return contextlib.nullcontext()


class BrokenConn(Conn):
    """The directory read fails (reviewer, 2026-11-29)."""

    def execute(self, sql, params=None):
        self.queries += 1
        raise RuntimeError("directory read failed")


# --- NO_THERAPIST_OF_GENDER ----------------------------------------------------------------------

def test_no_clinic_has_a_female_therapist_for_the_service():
    """The call on 29 Nov: Mission Viejo has no woman either, so the reply says no clinic has one."""
    reply = slot_booking.no_gender_message(context(), "female", directory())
    assert reply == (
        "NO_THERAPIST_OF_GENDER: no female therapist sees Physical Therapy Evaluation patients at "
        "Dana Point. Therapists there: Alan Rome (male), Daniel Blank (male), Thao Nguyen (male). "
        "No clinic has a female therapist for Physical Therapy Evaluation. Tell the caller, then "
        "offer: any therapist here or the front desk.")
    assert "Mission Viejo" not in reply


def test_a_female_therapist_at_another_clinic_is_named():
    reply = slot_booking.no_gender_message(context(), "female",
                                           directory((MISSION, PT, NORA), (LAGUNA, PT, PRIYA)))
    assert reply.endswith(
        "A female therapist sees Physical Therapy Evaluation patients at: Laguna Niguel (Priya "
        "Desai), Mission Viejo (Nora Diaz). Tell the caller, then offer: any therapist here, "
        "Laguna Niguel or Mission Viejo, or the front desk.")


def test_another_service_of_that_gender_elsewhere_does_not_count():
    # Priya sees pelvic patients at Laguna Niguel, not Physical Therapy Evaluation.
    reply = slot_booking.no_gender_message(context(), "female", directory())
    assert "Priya" not in reply


def test_without_a_directory_the_reply_is_as_before():
    reply = slot_booking.no_gender_message(context(), "female")
    assert reply.endswith("Tell the caller, then ask if any therapist is fine and search again "
                          "without a therapist.")


def test_the_search_reads_the_directory_once_only_on_the_error_path():
    conn = Conn(row((MISSION, PT, NORA)))
    reply = slot_booking._search(context(), get_settings(), when="earliest", specific_date=None,
                                 month=None, clinician_name="a female therapist", conn=conn)
    assert reply.startswith("NO_THERAPIST_OF_GENDER") and "Mission Viejo (Nora Diaz)" in reply
    assert conn.queries == 1
    found = slot_booking._search(context(), get_settings(), when="earliest", specific_date=None,
                                 month=None, clinician_name="Thao", conn=conn)
    assert [c["display_name"] for c in found.pool] == ["Thao Nguyen"]
    assert conn.queries == 1


def test_a_failed_directory_read_gives_the_plain_reply_not_an_error():
    """The extra sentence is a nicety: a failed read must never turn the search into a tool error."""
    conn = BrokenConn(None)
    reply = slot_booking._search(context(), get_settings(), when="earliest", specific_date=None,
                                 month=None, clinician_name="a female therapist", conn=conn)
    assert reply.startswith("NO_THERAPIST_OF_GENDER") and conn.queries == 1
    assert reply.endswith("search again without a therapist.")
    reply = slot_booking._search(context(), get_settings(), when="earliest", specific_date=None,
                                 month=None, clinician_name="Nora Diaz", conn=conn)
    assert reply.startswith(slot_booking.NO_SUCH_NAME_PREFIX)


# --- NO_SUCH_THERAPIST ---------------------------------------------------------------------------

def test_a_therapist_who_sees_the_service_at_another_clinic():
    reply = slot_booking.no_such_therapist_message(context(), "Nora",
                                                   directory((MISSION, PT, NORA)))
    assert reply == (
        "NO_SUCH_THERAPIST: Nora Diaz doesn't see Physical Therapy Evaluation patients at Dana "
        "Point; they see them at Mission Viejo. Therapists at Dana Point: Alan Rome, Daniel Blank, "
        "Thao Nguyen. Offer: Mission Viejo with Nora Diaz, a therapist here, or the front desk.")


def test_a_therapist_at_two_other_clinics():
    reply = slot_booking.no_such_therapist_message(context(), "Dr. Diaz",
                                                   directory((MISSION, PT, NORA), (LAGUNA, PT, NORA)))
    assert "Nora Diaz doesn't see Physical Therapy Evaluation patients at Dana Point; they see " \
           "them at Laguna Niguel and Mission Viejo." in reply
    assert "Offer: Laguna Niguel or Mission Viejo with Nora Diaz" in reply


def test_a_therapist_who_does_not_see_the_service_anywhere():
    reply = slot_booking.no_such_therapist_message(context(), "Priya Desai", directory())
    assert reply == (
        "NO_SUCH_THERAPIST: Priya Desai doesn't see Physical Therapy Evaluation patients. "
        "Therapists here: Alan Rome, Daniel Blank, Thao Nguyen. Ask if one of them is fine, or "
        "offer the front desk.")


def test_a_therapist_at_the_patients_clinic_for_another_service():
    # Marcus works at the patient's clinic, but (here) only sees male pelvic patients.
    data = row()
    data["pairs"] = [p for p in data["pairs"]
                     if not (p["therapist_id"] == MARCUS and p["service_id"] == PELVIC_FEMALE)]
    patient = context(LAGUNA, PELVIC_FEMALE)
    patient.clinicians = [clinician(PRIYA)]
    reply = slot_booking.no_such_therapist_message(patient, "Marcus", build_directory(1, data))
    assert reply.startswith("NO_SUCH_THERAPIST: Marcus Hill doesn't see Pelvic Health Evaluation "
                            "- Female patients. Therapists here: Priya Desai.")


def test_a_name_nobody_has_keeps_the_old_reply():
    reply = slot_booking.no_such_therapist_message(context(), "Maria Lopez", directory())
    assert reply == (
        "NO_SUCH_THERAPIST: no therapist named Maria Lopez sees Physical Therapy Evaluation "
        "patients at Dana Point. Therapists there: Alan Rome, Daniel Blank, Thao Nguyen. Ask if one "
        "of them is fine, or offer the earliest time with any therapist.")


def test_every_spoken_word_must_be_in_the_name():
    # "Nora Smith" is not Nora Diaz (match_clinicians' rule).
    reply = slot_booking.no_such_therapist_message(context(), "Nora Smith",
                                                   directory((MISSION, PT, NORA)))
    assert reply.startswith("NO_SUCH_THERAPIST: no therapist named Nora Smith")


def test_two_therapists_elsewhere_with_that_name():
    names = {**NAMES, 17: "Nora Kim"}
    data = row((MISSION, PT, NORA))
    data["pairs"].append({"clinic_id": LAGUNA, "service_id": PT, "therapist_id": 17,
                          "display_name": names[17], "credentials": "PT", "gender": "female"})
    reply = slot_booking.no_such_therapist_message(context(), "Nora", build_directory(1, data))
    assert ("Therapists named Nora who see them elsewhere: Nora Kim at Laguna Niguel; Nora Diaz at "
            "Mission Viejo.") in reply
    assert "Ask which one they mean" in reply


def test_the_search_names_the_other_clinic():
    conn = Conn(row((MISSION, PT, NORA)))
    reply = slot_booking._search(context(), get_settings(), when="earliest", specific_date=None,
                                 month=None, clinician_name="Nora Diaz", conn=conn)
    assert reply.startswith("NO_SUCH_THERAPIST: Nora Diaz doesn't see")
    assert conn.queries == 1


# --- SMS agent -----------------------------------------------------------------------------------

def test_sms_agent_gets_the_richer_replies():
    with pytest.raises(ValueError, match="No clinic has a female therapist"):
        sms_agent_tools.resolve_therapist(context(), "a female therapist", Conn(row()))
    with pytest.raises(ValueError, match="they see them at Mission Viejo"):
        sms_agent_tools.resolve_therapist(context(), "Nora Diaz", Conn(row((MISSION, PT, NORA))))
    # closest_therapist never queries (it only swallows the error) and keeps the name.
    assert sms_agent_tools.closest_therapist(context(), "Nora Diaz") == "Nora Diaz"


def test_sms_retries_a_wrong_surname_only_when_the_name_fits_nobody():
    """Alan Brooks at another clinic is a real person: no second search with Alan Rome."""
    data = row((MISSION, PT, NORA))
    nobody = slot_booking.no_such_therapist_message(context(), "Alan Brooks", build_directory(1, data))
    assert sms_agent_tools.maybe_wrong_surname(nobody)
    elsewhere = slot_booking.no_such_therapist_message(context(), "Nora Diaz",
                                                       build_directory(1, data))
    assert not sms_agent_tools.maybe_wrong_surname(elsewhere)
    nowhere = slot_booking.no_such_therapist_message(context(), "Priya", build_directory(1, data))
    assert not sms_agent_tools.maybe_wrong_surname(nowhere)
    assert not sms_agent_tools.maybe_wrong_surname("OPENINGS: ...")


def test_gender_words_with_a_name_still_find_the_therapist():
    """'female Priya' for a Physical Therapy patient: say Priya doesn't see these patients
    (breaker, 2026-11-29), not 'no therapist named female Priya'."""
    for spoken in ("female Priya", "a woman, Priya Desai"):
        reply = slot_booking.no_such_therapist_message(context(), spoken, directory())
        assert reply.startswith("NO_SUCH_THERAPIST: Priya Desai doesn't see"), reply
