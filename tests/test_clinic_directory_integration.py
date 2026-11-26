"""Clinic directory on a real schema (migration 059, owner 2026-11-26). Needs TEST_DATABASE_URL (a
disposable local database with the migrations applied).

Laguna Niguel offers only pelvic, Dana Point only Physical Therapy, as on the demo: the view, the
directory, a refused Sheet Start / Restart, the booking engine's NO_CLINICIANS sentence, and the
migration's backfill re-run without undoing staff edits.
"""

from pathlib import Path

import pytest
from test_lead_review_integration import _post, _reviews, review_env  # noqa: F401 - shared fixtures
from test_sheet_direct_integration import _phone, env  # noqa: F401 - shared fixtures

from rpt_agent.services import clinic_directory, slot_booking

pytestmark = pytest.mark.integration
MIGRATION = Path(__file__).resolve().parents[1] / "supabase" / "migrations" / "059_clinic_directory.sql"
REFUSED = ("Error: Laguna Niguel only offers Physical Therapy - Pelvic. Physical Therapy is offered "
           "at Dana Point.")


@pytest.fixture
def clinics(env):  # noqa: F811
    db, practice = env.db, env.practice_id
    ids = {}
    for name, stride_id in (("Laguna Niguel", 3445), ("Dana Point", 3444), ("Mission Viejo", 3443)):
        ids[name] = db.execute(
            "insert into booking_locations(practice_id,name,stride_location_id,timezone) "
            "values(%s,%s,%s,'America/New_York') returning id", (practice, name, stride_id)
        ).fetchone()["id"]
    services = {}
    for name, aliases, default, type_id, minutes in (
            ("Physical Therapy", ["ortho"], True, 1571, 60),
            ("Physical Therapy - Pelvic", ["pelvic", "pelvic floor"], False, 1570, 30)):
        services[name] = db.execute(
            "insert into case_types(practice_id,name,stride_appointment_type_id,duration_minutes,"
            "is_default,aliases) values(%s,%s,%s,%s,%s,%s) returning id",
            (practice, name, type_id, minutes, default, aliases)).fetchone()["id"]
    people = {}
    for name, stride_user in (("Priya Desai", 7875), ("Thao Nguyen", 7873)):
        people[name] = db.execute(
            "insert into clinicians(practice_id,stride_user_id,display_name,credentials) "
            "values(%s,%s,%s,'PT') returning id", (practice, stride_user, name)).fetchone()["id"]
    for person, clinic, service in (("Priya Desai", "Laguna Niguel", "Physical Therapy - Pelvic"),
                                    ("Thao Nguyen", "Dana Point", "Physical Therapy")):
        db.execute("insert into clinician_assignments(clinician_id,booking_location_id,case_type_id) "
                   "values(%s,%s,%s)", (people[person], ids[clinic], services[service]))
    # The backfill as on the demo (names match): addresses, hours, default, order.
    db.execute(MIGRATION.read_text())
    yield {"locations": ids, "services": services, "people": people}
    db.execute("delete from slot_offers where lead_id in (select id from leads where practice_id=%s)",
               (practice,))
    db.execute("delete from clinicians where practice_id=%s", (practice,))
    db.execute("delete from booking_locations where practice_id=%s", (practice,))
    db.execute("delete from case_types where practice_id=%s", (practice,))


def test_view_and_directory_follow_the_assignments(env, clinics):  # noqa: F811
    rows = env.db.execute(
        "select location_name,case_type_name,stride_appointment_type_id,duration_minutes "
        "from v_location_services where practice_id=%s order by location_name",
        (env.practice_id,)).fetchall()
    assert [tuple(r.values()) for r in rows] == [
        ("Dana Point", "Physical Therapy", 1571, 60),
        ("Laguna Niguel", "Physical Therapy - Pelvic", 1570, 30)]
    directory = clinic_directory.load_directory(env.db, env.practice_id)
    assert [c.name for c in directory.clinics] == ["Laguna Niguel", "Dana Point", "Mission Viejo"]
    laguna = directory.clinic("Laguna Niguel")
    assert laguna.is_default and laguna.address == (
        "30100 Town Center Drive, Suite YZ, Laguna Niguel, CA 92677")
    assert laguna.front_desk_hours["6"] == {"open": "07:00", "close": "13:30"}
    assert directory.services_text() == ("Laguna Niguel: Physical Therapy - Pelvic. Dana Point: "
                                         "Physical Therapy. Mission Viejo: none.")
    # A therapist who leaves takes the service with them: no code change.
    env.db.execute("update clinicians set is_active=false where id=%s",
                   (clinics["people"]["Thao Nguyen"],))
    assert not clinic_directory.offered(env.db, env.practice_id, "Dana Point", "Physical Therapy")
    assert env.db.execute("select count(*) as n from v_location_services where practice_id=%s",
                          (env.practice_id,)).fetchone()["n"] == 1


def test_rerunning_the_migration_keeps_staff_edits(env, clinics):  # noqa: F811
    laguna = clinics["locations"]["Laguna Niguel"]
    env.db.execute("update booking_locations set phone='(000) 000-0000', is_default=false "
                   "where id=%s", (laguna,))
    env.db.execute("update booking_locations set is_default=true where id=%s",
                   (clinics["locations"]["Mission Viejo"],))
    env.db.execute(MIGRATION.read_text())
    rows = {r["name"]: r for r in env.db.execute(
        "select name,phone,is_default from booking_locations where practice_id=%s",
        (env.practice_id,)).fetchall()}
    assert rows["Laguna Niguel"]["phone"] == "(000) 000-0000"
    assert not rows["Laguna Niguel"]["is_default"] and rows["Mission Viejo"]["is_default"]
    # One default per practice.
    with pytest.raises(Exception, match="idx_booking_locations_one_default"):
        env.db.execute("update booking_locations set is_default=true where id=%s", (laguna,))


def test_sheet_start_for_a_pair_not_offered_is_refused_with_the_sentence(env, clinics):  # noqa: F811
    number = env.start_row(location="Laguna Niguel", case="Physical Therapy")
    env.tick()
    assert env.cell(number, "outcome_status") == REFUSED
    assert env.cell(number, "lead_id") == "" and env.leads() == []
    assert env.cell(number, "action") == ""  # handled: staff fix the row and pick Start again
    ok = env.start_row(location="Laguna Niguel", case="Pelvic")
    env.tick()
    assert env.cell(ok, "outcome_status") == "Cadence started"


def test_restart_of_a_lead_whose_clinic_stopped_offering_its_case_is_refused(env, clinics):  # noqa: F811
    number = env.start_row(location="Dana Point", case="Physical Therapy")
    env.tick()
    lead_id = env.cell(number, "lead_id")
    assert lead_id
    # Staff move Physical Therapy away from Dana Point.
    env.db.execute("update clinician_assignments set is_active=false where booking_location_id=%s",
                   (clinics["locations"]["Dana Point"],))
    env.db.execute("update outreach_events set created_at=created_at-interval '1 hour' "
                   "where lead_id=%s", (lead_id,))
    env.db.execute("update leads set updated_at=now()-interval '1 hour' where id=%s", (lead_id,))
    env.db.execute("update lead_action_requests set created_at=created_at-interval '1 hour', "
                   "updated_at=updated_at-interval '1 hour' where lead_id::text=%s", (lead_id,))
    env.sheet.set(number, "action", "Restart cadence")
    env.tick()
    assert env.cell(number, "outcome_status").startswith("Error: Dana Point has no services set up")


def test_booking_engine_says_what_the_clinic_offers(env, clinics):  # noqa: F811
    lead = env.db.execute(
        "insert into leads(practice_id,source_system,full_name,phone_e164,timezone,status,"
        "cadence_state,lead_type,location) values(%s,'dashboard','Test Lead',%s,"
        "'America/New_York','in_progress','active','Physical Therapy','Laguna Niguel') returning id",
        (env.practice_id, "+1" + _phone())).fetchone()["id"]
    with pytest.raises(ValueError) as refused:
        slot_booking.load_context(env.db, str(lead))
    assert str(refused.value) == (
        "NO_CLINICIANS: Laguna Niguel only offers Physical Therapy - Pelvic. Physical Therapy is "
        "offered at Dana Point. Offered at: Dana Point. Ask if one of those works.")
    context = slot_booking.load_context(env.db, str(lead), location_name="Dana Point")
    assert context.location["city"] == "Dana Point" and context.location["zip"] == "92629"


# --- breaker fix round (2026-11-26) ---------------------------------------------------------------

def test_board_move_to_new_refuses_a_pair_not_offered(review_env, clinics):  # noqa: F811
    number = review_env.start_row(location="Dana Point", case="Ortho")
    review_env.tick()
    lead_id = review_env.cell(number, "lead_id")
    review_env.db.execute("update clinician_assignments set is_active=false "
                          "where booking_location_id=%s", (clinics["locations"]["Dana Point"],))
    before = review_env.db.execute("select count(*) as n from outreach_events where lead_id=%s",
                                   (lead_id,)).fetchone()["n"]
    response = _post(f"leads/{lead_id}/stage", {"stage": "new"})
    assert response.status_code == 422
    # The sentence is the whole detail: the board's notice shows it as written.
    assert response.json()["detail"] == (
        "Dana Point has no services set up for booking. No clinic offers Physical Therapy right now.")
    after = review_env.db.execute("select count(*) as n from outreach_events where lead_id=%s",
                                  (lead_id,)).fetchone()["n"]
    assert after == before  # nothing deleted or replanned


@pytest.mark.parametrize("choice", ["use_new_value_restart", "use_new_value"])
def test_review_use_new_location_refuses_a_pair_not_offered(review_env, clinics, choice):  # noqa: F811
    number = review_env.start_row(location="Dana Point", case="Ortho")
    review_env.tick()
    lead_id = review_env.cell(number, "lead_id")
    review_env.sheet.set(number, "location", "Laguna Niguel")
    review_env.tick()
    review_env.tick()
    assert [r["code"] for r in _reviews(review_env, lead_id)] == ["location_changed"]
    response = _post(f"review/{lead_id}/resolve", {"choice": choice})
    assert response.status_code == 422
    assert response.json()["detail"].startswith("Laguna Niguel only offers Physical Therapy - Pelvic.")
    lead = review_env.lead(lead_id)
    assert (lead["location"], lead["needs_review"]) == ("Dana Point", True)  # nothing changed
    # Keeping the old location is still allowed.
    assert _post(f"review/{lead_id}/resolve", {"choice": "keep_old_value"}).status_code == 200
    assert review_env.lead(lead_id)["location"] == "Dana Point"


def test_review_use_new_case_refuses_a_pair_not_offered(review_env, clinics):  # noqa: F811
    number = review_env.start_row(location="Dana Point", case="Ortho")
    review_env.tick()
    lead_id = review_env.cell(number, "lead_id")
    review_env.sheet.set(number, "case", "Pelvic")
    review_env.tick()
    review_env.tick()
    assert [r["code"] for r in _reviews(review_env, lead_id)] == ["case_changed"]
    response = _post(f"review/{lead_id}/resolve", {"choice": "use_new_value"})
    assert response.status_code == 422
    assert "Physical Therapy - Pelvic is offered at Laguna Niguel." in response.json()["detail"]


@pytest.mark.parametrize("bad", [
    '{"1":{"open":"7:00","close":"19:00"}}', '{"1":{"open":"07:00","close":"24:00"}}',
    '{"1":{"open":"07:00"}}', '{"1":{"open":"19:00","close":"07:00"}}', '{"8":null}',
    '{"1":"07:00-19:00"}'])
def test_migration_060_refuses_unreadable_front_desk_hours(env, clinics, bad):  # noqa: F811
    import psycopg

    with pytest.raises(psycopg.errors.CheckViolation):
        env.db.execute("update booking_locations set front_desk_hours=%s::jsonb where id=%s",
                       (bad, clinics["locations"]["Dana Point"]))


def test_migration_060_accepts_good_hours_and_reruns(env, clinics):  # noqa: F811
    good = '{"1":{"open":"07:00","close":"19:00"},"6":{"open":"07:00","close":"13:30"},"7":null}'
    env.db.execute("update booking_locations set front_desk_hours=%s::jsonb where id=%s",
                   (good, clinics["locations"]["Dana Point"]))
    env.db.execute((MIGRATION.parent / "060_front_desk_hours_check.sql").read_text())
