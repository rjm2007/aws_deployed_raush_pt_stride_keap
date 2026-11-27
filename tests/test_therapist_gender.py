"""Therapist gender (owner, 2026-11-27): a patient may ask for a female or male therapist on a call
or by text; only that gender's therapists are searched (clinicians.gender, migration 061). No
database: contexts and directory rows are built by hand."""

from datetime import datetime
from zoneinfo import ZoneInfo

import clinic_fixture
import pytest

from rpt_agent.config import get_settings
from rpt_agent.services import slot_booking, sms_agent_tools
from rpt_agent.services.clinic_directory import build_directory

PRIYA = {"id": 13, "display_name": "Priya Desai", "credentials": "PT", "gender": "female"}
MARCUS = {"id": 14, "display_name": "Marcus Hill", "credentials": "PT", "gender": "male"}
UNSET = {"id": 15, "display_name": "Jordan Lee", "credentials": None, "gender": None}
GUY = {"id": 16, "display_name": "Guy Smith", "credentials": None, "gender": "male"}


def context(*clinicians):
    return slot_booking.BookingContext(
        lead={"id": "lead-1", "location": "Laguna Niguel"},
        location={"id": 1, "name": "Laguna Niguel", "timezone": "America/New_York"},
        case_type={"id": 2, "name": "Pelvic Health Evaluation - Male", "duration_minutes": 30},
        clinicians=list(clinicians),
        now_local=datetime(2026, 11, 27, 9, 0, tzinfo=ZoneInfo("America/New_York")),
        settings=get_settings(),
    )


@pytest.mark.parametrize(("words", "gender"), [
    ("female", "female"), ("Female", "female"), ("a female therapist", "female"),
    ("a woman please", "female"), ("female doctor", "female"), ("Dr. female", "female"),
    ("male", "male"), ("a male provider", "male"), ("only a man", "male"),
    ("female or male", None), ("Priya", None), ("Priya Desai", None), ("", None), (None, None),
])
def test_gender_words(words, gender):
    assert slot_booking.wanted_gender(words) == gender


def test_gender_request_matches_only_that_gender():
    everyone = [PRIYA, MARCUS, UNSET]
    assert slot_booking.match_clinicians(everyone, "a female therapist") == [PRIYA]
    assert slot_booking.match_clinicians(everyone, "male") == [MARCUS]
    # A therapist with no gender set is never offered for a gender request.
    assert UNSET not in slot_booking.match_clinicians(everyone, "female")


def test_a_real_name_wins_over_a_gender_word():
    assert slot_booking.match_clinicians([PRIYA, GUY], "Guy") == [GUY]
    assert slot_booking.match_clinicians([PRIYA, MARCUS], "Marcus") == [MARCUS]


def test_search_with_no_therapist_of_that_gender_says_so():
    reply = slot_booking._search(context(MARCUS), get_settings(), when="earliest",
                                 specific_date=None, month=None, clinician_name="female")
    assert isinstance(reply, str)
    assert reply.startswith("NO_THERAPIST_OF_GENDER: no female therapist sees Pelvic Health "
                            "Evaluation - Male patients at Laguna Niguel.")
    assert "Marcus Hill (male)" in reply


def test_search_with_a_gender_keeps_that_gender_only():
    search = slot_booking._search(context(PRIYA, MARCUS), get_settings(), when="earliest",
                                  specific_date=None, month=None, clinician_name="a male therapist")
    assert [c["display_name"] for c in search.pool] == ["Marcus Hill"]


def test_no_openings_for_a_gender_names_the_gender_not_a_person():
    reply = slot_booking._no_openings(context(PRIYA, MARCUS, GUY), [MARCUS, GUY], "male", days=31)
    assert reply.startswith("NO_OPENINGS_FOR_THERAPIST: No male therapist has openings")


def test_providers_reply_names_each_gender():
    reply = slot_booking.providers_text(context(PRIYA, MARCUS))
    assert "Priya Desai (female; PT)" in reply and "Marcus Hill (male; PT)" in reply


def test_pelvic_alone_asks_which_pelvic_evaluation():
    row = {"lead": {"location": "Laguna Niguel"}, "location_names": "Laguna Niguel",
           "location": {"id": 1, "name": "Laguna Niguel", "timezone": "America/New_York"},
           "case_type": None, "clinicians": [],
           "case_type_names": "Pelvic Health Evaluation - Female, Pelvic Health Evaluation - Male, "
                              "Physical Therapy Evaluation"}
    with pytest.raises(ValueError, match="WHICH_SERVICE: pelvic could be Pelvic Health Evaluation - "
                                         "Female or Pelvic Health Evaluation - Male"):
        slot_booking._context_from_row(row, None, "pelvic", get_settings())
    with pytest.raises(ValueError, match="UNKNOWN_SERVICE"):
        slot_booking._context_from_row(row, None, "massage", get_settings())


def test_sms_agent_keeps_a_gender_request_and_refuses_a_missing_gender():
    assert sms_agent_tools.resolve_therapist(context(PRIYA, MARCUS), "female") == "female"
    with pytest.raises(ValueError, match="NO_THERAPIST_OF_GENDER"):
        sms_agent_tools.resolve_therapist(context(MARCUS), "a female therapist")


def test_directory_tells_the_agents_each_therapists_gender():
    row = clinic_fixture.row()
    genders = {"Priya Desai": "female", "Marcus Hill": "male"}
    for pair in row["pairs"]:
        pair["gender"] = genders.get(pair["display_name"], "male")
    directory = build_directory(1, row)
    assert directory.therapists_text("Laguna Niguel", "pelvic") == \
        "Priya Desai (female), Marcus Hill (male)"
    laguna = directory.clinic("Laguna Niguel")
    assert "Priya Desai (PT, female)" in directory.clinic_line(laguna)
    # Without a gender (not set yet) the text is as before.
    assert clinic_fixture.directory().therapists_text("Laguna Niguel", "pelvic") == \
        "Priya Desai, Marcus Hill"


# --- breaker / reviewer round (2026-11-27) ------------------------------------------------------

@pytest.mark.parametrize(("words", "gender"), [
    ("I'd prefer a woman", "female"), ("prefer female", "female"), ("female physio", "female"),
    ("a female pelvic therapist", "female"), ("female clinician", "female"), ("girl", "female"),
    ("Guy", None), ("a gentleman", None),
])
def test_more_gender_phrasings(words, gender):
    assert slot_booking.wanted_gender(words) == gender


def test_a_gender_word_with_a_name_keeps_the_name():
    assert sms_agent_tools.resolve_therapist(context(PRIYA, MARCUS), "female Marcus") == "Marcus Hill"


def test_no_openings_for_a_named_therapist_names_them_even_with_a_gender_like_name():
    man = {"id": 17, "display_name": "Man Lee", "credentials": None, "gender": "male"}
    reply = slot_booking._no_openings(context(PRIYA, man), [man], "Man", days=31)
    assert "Man Lee has no openings" in reply
    assert slot_booking.gender_request([PRIYA, man], "Man") is None
    assert slot_booking.gender_request([PRIYA, MARCUS], "a man") == "male"


def test_sms_card_accepts_a_gender_request_for_the_cards_therapist():
    from datetime import date, time

    from rpt_agent.services import sms_agent_texts as texts
    from rpt_agent.services.sms_agent_context import Turn

    card = texts.confirm_card(date(2026, 12, 1), time(9, 0), "Priya Desai", "Laguna Niguel")
    answered = [Turn("patient", "a female therapist please", None), Turn("elliot", card, None),
                Turn("patient", "yes", None)]
    for therapist in ("female", "a female therapist", "Priya"):
        booked, why = sms_agent_tools.card_guard(answered, day="2026-12-01", time="9:00 AM",
                                                 therapist=therapist, clinic=None)
        assert why == "" and booked["therapist"] == "Priya Desai"
    assert sms_agent_tools.card_guard(answered, day="2026-12-01", time="9:00 AM",
                                      therapist="Marcus", clinic=None)[0] is None


def three_services():
    row = clinic_fixture.row()
    row["services"] = [
        {"id": 1, "name": "Physical Therapy Evaluation", "aliases": ["physical therapy", "pt"],
         "is_default": True, "stride_appointment_type_id": 1571, "duration_minutes": 60},
        {"id": 2, "name": "Pelvic Health Evaluation - Male",
         "aliases": ["physical therapy - pelvic", "male pelvic floor"], "is_default": False,
         "stride_appointment_type_id": 1570, "duration_minutes": 30},
        {"id": 3, "name": "Pelvic Health Evaluation - Female", "aliases": ["female pelvic floor"],
         "is_default": False, "stride_appointment_type_id": 1572, "duration_minutes": 45},
    ]
    row["pairs"] = [p for p in row["pairs"] if p["service_id"] != clinic_fixture.PELVIC]
    for service_id in (2, 3):
        for tid, name in ((clinic_fixture.PRIYA, "Priya Desai"), (clinic_fixture.MARCUS, "Marcus Hill")):
            row["pairs"].append({"clinic_id": 101, "service_id": service_id, "therapist_id": tid,
                                 "display_name": name, "credentials": "PT"})
    return build_directory(1, row)


def test_an_old_sheet_case_pelvic_is_never_the_default_service():
    from rpt_agent.services.clinic_directory import not_offered_refusal

    directory = three_services()
    assert directory.service("pelvic") is None  # was the default Physical Therapy Evaluation
    assert [s.name for s in directory.ambiguous("Pelvic")] == [
        "Pelvic Health Evaluation - Female", "Pelvic Health Evaluation - Male"]
    assert directory.service("physical therapy - pelvic").name == "Pelvic Health Evaluation - Male"
    assert directory.ambiguous("Pelvic Health Evaluation - Male") == []
    for clinic in ("Laguna Niguel", "Dana Point"):
        refusal = not_offered_refusal(None, 1, clinic, "Pelvic", cache={1: directory})
        assert refusal == ("Case Pelvic could be Pelvic Health Evaluation - Female or Pelvic Health "
                           "Evaluation - Male. Pick one from the Case drop-down.")
    # A case that fits nothing still gets the default, as before ("knee" from the referral).
    assert directory.service("knee").name == "Physical Therapy Evaluation"
    assert not_offered_refusal(None, 1, "Dana Point", "knee", cache={1: directory}) is None


def test_sheet_case_pelvic_on_a_call_asks_which_service():
    row = {"lead": {"location": "Laguna Niguel", "lead_type": "pelvic"},
           "location_names": "Laguna Niguel",
           "location": {"id": 1, "name": "Laguna Niguel", "timezone": "America/New_York"},
           "case_type": None, "clinicians": [],
           "case_type_names": "Pelvic Health Evaluation - Female, Pelvic Health Evaluation - Male, "
                              "Physical Therapy Evaluation"}
    with pytest.raises(ValueError, match="WHICH_SERVICE: pelvic could be"):
        slot_booking._context_from_row(row, None, "", get_settings())
