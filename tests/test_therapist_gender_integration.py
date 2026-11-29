# ruff: noqa: F401, F811  (the booking fixture `env` is imported and used as a parameter)
"""Therapist gender and two visit lengths per therapist on a real schema (2026-11-27).

Needs TEST_DATABASE_URL (disposable, migrations applied). Uses the booking engine's fixture from
test_slot_booking_integration: one clinic, Thao Nguyen (5981) and Alan Rome (5982), Physical
Therapy 60 min as the default service, a fake Stride."""

import pytest
from test_slot_booking_integration import DAY1, env, open_days

from rpt_agent.services import slot_booking

pytestmark = pytest.mark.integration


def add_service(env, name, minutes, *stride_ids):
    service = env.one(
        "insert into case_types(practice_id,name,stride_appointment_type_id,duration_minutes) "
        "values(%s,%s,%s,%s) returning id", env.practice_id, name, 2000 + minutes, minutes)["id"]
    for stride_id in stride_ids:
        env.db.execute("insert into clinician_assignments(clinician_id,booking_location_id,"
                       "case_type_id) values(%s,%s,%s)",
                       (env.clinicians[stride_id], env.location_id, service))
    return service


def genders(env, **by_stride):
    for key, gender in by_stride.items():
        env.db.execute("update clinicians set gender=%s where id=%s",
                       (gender, env.clinicians[int(key[1:])]))


def test_a_gender_request_offers_and_books_only_that_gender(env):
    genders(env, c5981="male", c5982="female")
    open_days(env, c5981={DAY1: ["09:00:00", "10:00:00"]}, c5982={DAY1: ["09:00:00", "11:00:00"]})
    env.sync()
    lead = env.lead()
    offer = env.find(lead, clinician_name="a female therapist")
    # One female therapist here, so the reply names her.
    assert "with Alan Rome" in offer and "Thao" not in offer
    assert "10:00 AM" not in offer
    booked = env.book(lead, date=DAY1, time="9 AM", clinician_name="female")
    assert booked.startswith("BOOKED") and "Alan Rome" in booked


def test_other_times_after_not_available_keep_the_gender(env):
    genders(env, c5981="male", c5982="female")
    open_days(env, c5981={DAY1: ["08:00:00"]}, c5982={DAY1: ["11:00:00"]})
    env.sync()
    lead = env.lead()
    env.find(lead, clinician_name="female")
    reply = env.book(lead, date=DAY1, time="2 PM", clinician_name="female")
    assert reply.startswith("NOT_AVAILABLE") and "11:00 AM" in reply and "8:00 AM" not in reply


def test_no_therapist_of_that_gender(env):
    genders(env, c5981="male", c5982="male")
    open_days(env, c5981={DAY1: ["09:00:00"]})
    env.sync()
    assert env.find(env.lead(), clinician_name="female").startswith("NO_THERAPIST_OF_GENDER")


def test_a_booking_blocks_the_same_therapists_overlapping_times_of_another_length(env):
    add_service(env, "Short Visit", 30, 5981)
    open_days(env, c5981={DAY1: ["09:00:00", "09:30:00", "11:00:00"]})
    env.sync()
    first = env.lead()
    env.find(first)
    assert env.book(first, date=DAY1, time="9 AM").startswith("BOOKED")
    other = env.lead(lead_type="Short Visit")
    offer = env.find(other, call_id="call-2")
    assert "11:00 AM" in offer and "9:00 AM" not in offer and "9:30 AM" not in offer
    gone = env.one("select count(*) n from availability_slots where clinician_id=%s "
                   "and duration_minutes=30 and status='gone' and local_date=%s",
                   env.clinicians[5981], DAY1)["n"]
    assert gone == 2


def test_another_patients_hold_on_an_overlapping_time_is_taken(env):
    add_service(env, "Short Visit", 30, 5981)
    open_days(env, c5981={DAY1: ["09:00:00", "09:30:00", "11:00:00"]})
    env.sync()
    first = env.lead()
    long_slot = env.one("select id from availability_slots where clinician_id=%s and "
                        "duration_minutes=60 and local_date=%s and local_time='09:00'",
                        env.clinicians[5981], DAY1)["id"]
    env.db.execute("insert into slot_holds(slot_id,lead_id,call_id,expires_at) "
                   "values(%s,%s,'call-1',now()+interval '2 minutes')", (long_slot, first))
    other = env.lead(lead_type="Short Visit")
    offer = env.find(other, call_id="call-2")
    assert "9:30 AM" not in offer and "11:00 AM" in offer
    reply = env.book(other, call_id="call-2", date=DAY1, time="9:30 AM")
    assert reply.startswith("TAKEN")


def test_sheet_case_pelvic_asks_which_pelvic_evaluation(env):
    add_service(env, "Pelvic Health Evaluation - Male", 30, 5981)
    add_service(env, "Pelvic Health Evaluation - Female", 45, 5982)
    with pytest.raises(ValueError, match="WHICH_SERVICE"):
        slot_booking.find_slots(env.trace, lead_id=env.lead(lead_type="pelvic"), call_id="c",
                                when="earliest", providers=env.stride, settings=env.settings())


def other_clinic(env, name, therapist, gender, *, active=True):
    """A second clinic where `therapist` sees Physical Therapy (the fixture's service)."""
    clinic = env.one("insert into booking_locations(practice_id,name,stride_location_id,timezone,"
                     "is_active) values(%s,%s,3171,'America/New_York',%s) returning id",
                     env.practice_id, name, active)["id"]
    person = env.one("insert into clinicians(practice_id,stride_user_id,display_name,gender) "
                     "values(%s,5990,%s,%s) returning id", env.practice_id, therapist, gender)["id"]
    service = env.one("select id from case_types where practice_id=%s and name='Physical Therapy'",
                      env.practice_id)["id"]
    env.db.execute("insert into clinician_assignments(clinician_id,booking_location_id,case_type_id) "
                   "values(%s,%s,%s)", (person, clinic, service))


def test_no_gender_here_names_the_clinic_that_has_one(env):
    """Owner 2026-11-29: offer the clinic where that gender sees the service, or say none does."""
    genders(env, c5981="male", c5982="male")
    assert "No clinic has a female therapist for Physical Therapy." in env.find(
        env.lead(), clinician_name="female")
    other_clinic(env, "Dana Point", "Nora Diaz", "female", active=False)
    assert "No clinic has a female therapist" in env.find(env.lead(), clinician_name="female")
    env.db.execute("update booking_locations set is_active=true where practice_id=%s",
                   (env.practice_id,))
    reply = env.find(env.lead(), clinician_name="a female therapist")
    assert reply.startswith("NO_THERAPIST_OF_GENDER: no female therapist sees Physical Therapy "
                            "patients at Laguna Niguel.")
    assert ("A female therapist sees Physical Therapy patients at: Dana Point (Nora Diaz). Tell the "
            "caller, then offer: any therapist here, Dana Point, or the front desk.") in reply


def test_a_therapist_at_another_clinic_is_offered_there(env):
    other_clinic(env, "Dana Point", "Nora Diaz", "female")
    reply = env.find(env.lead(), clinician_name="Nora")
    assert reply.startswith("NO_SUCH_THERAPIST: Nora Diaz doesn't see Physical Therapy patients at "
                            "Laguna Niguel; they see them at Dana Point.")
    assert "Offer: Dana Point with Nora Diaz, a therapist here, or the front desk." in reply
    assert env.find(env.lead(), clinician_name="Maria").startswith(
        "NO_SUCH_THERAPIST: no therapist named Maria")
