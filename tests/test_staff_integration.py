"""Team page and sign-in on a real Postgres: who gets in, what admins can change, and that a change
counts on the very next request. Needs TEST_DATABASE_URL (local); see tests/office_world.py."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from office_world import (  # noqa: F401 (fixtures)
    CASES,
    _office_template,
    _service_template,
    marks_in,
    service_world,
    world,
)

from rpt_agent import cli
from rpt_agent.config import get_settings
from rpt_agent.db import transaction
from rpt_agent.security import load_staff_actor

pytestmark = pytest.mark.integration
TOKEN = {"X-Dashboard-Token": "x" * 32}


@pytest.fixture
def team(world, monkeypatch):  # noqa: F811
    """Two admins and a Dana Point person, as real rows, signed in through the real endpoints."""
    monkeypatch.setattr(get_settings(), "staff_workspace_domain", "clinic.example")
    db, offices = world.db, world.ids["offices"]

    def add(name, role="employee", login_id=None, email=None, office=None):
        row = db.execute(
            "insert into staff_users(practice_id,display_name,role,all_offices,login_id,email) "
            "values(%s,%s,%s,%s,%s,%s) returning id",
            (world.ids["practice"], name, role, office is None, login_id, email)).fetchone()
        if office:
            db.execute("insert into staff_user_offices values(%s,%s)", (row["id"], offices[office]))
        return row["id"]

    def headers(session):
        return {**TOKEN, "X-Dashboard-User-ID": str(session["staff_id"]),
                "X-Dashboard-Session-Version": str(session["session_version"])}

    def google(sub="g-1", email="dana@clinic.example", email_verified=True, hosted_domain="clinic.example"):
        return world.call(TOKEN, "POST", "session/google", json={
            "sub": sub, "email": email, "email_verified": email_verified, "hosted_domain": hosted_domain})

    def password(login_id):
        return world.call(TOKEN, "POST", "session/password", json={"login_id": login_id})

    world.boss = add("Boss One", "super_admin", "admin")
    world.second = add("Boss Two", "super_admin", "boss2")
    world.dana = add("Dana Desk", email="dana@clinic.example", office="Dana Point")
    world.google, world.password, world.headers, world.add = google, password, headers, add
    world.as_boss = headers(password("admin").json())
    world.as_second = headers(password("boss2").json())
    world.as_dana = headers(google().json())
    return world


def _audits(team):
    return [row["action"] for row in team.db.execute(
        "select action from dashboard_audit_log where entity_type='staff' order by id")]


def test_me_and_snapshot_say_who_is_signed_in(team):
    me = team.call(team.as_dana, "GET", "me").json()
    assert (me["name"], me["role"], me["all_offices"]) == ("Dana Desk", "employee", False)
    assert [office["name"] for office in me["offices"]] == ["Dana Point"]
    assert me["user_id"] == f"staff-{team.dana}"
    assert team.call(team.as_dana, "GET", "snapshot").json()["viewer"] == me
    boss = team.call(team.as_boss, "GET", "me").json()
    assert (boss["user_id"], boss["role"], len(boss["offices"])) == ("admin", "super_admin", 3)


def test_an_office_change_counts_on_the_next_request(team):
    ids, offices = team.ids, team.ids["offices"]
    assert marks_in(team.call(team.as_dana, "GET", "lead-list").text) == {"DP"}
    changed = team.call(team.as_boss, "PATCH", f"team/{team.dana}", json={
        "office_ids": [offices["Mission Viejo"]]})
    assert changed.status_code == 200
    assert marks_in(team.call(team.as_dana, "GET", "lead-list").text) == {"MV"}
    assert team.call(team.as_dana, "GET", f"leads/{ids['DP'].lead}").status_code == 404
    team.call(team.as_boss, "PATCH", f"team/{team.dana}", json={"all_offices": True})
    assert marks_in(team.call(team.as_dana, "GET", "lead-list").text) == {"LN", "DP", "MV", "NO"}


def test_a_service_change_counts_on_the_next_request(service_world):  # noqa: F811
    db, services = service_world.db, service_world.ids["services"]
    for name, login in (("Boss", "admin"), ("Desk", "desk1")):
        db.execute("insert into staff_users(practice_id,display_name,role,all_offices,login_id) "
                   "values(%s,%s,%s,true,%s)", (service_world.ids["practice"], name,
                                                "super_admin" if login == "admin" else "employee", login))

    def sign_in(login):
        session = service_world.call(TOKEN, "POST", "session/password", json={"login_id": login}).json()
        return session["staff_id"], {**TOKEN, "X-Dashboard-User-ID": str(session["staff_id"]),
                                     "X-Dashboard-Session-Version": str(session["session_version"])}

    (boss, as_boss), (desk, as_desk) = sign_in("admin"), sign_in("desk1")

    def seen():
        return marks_in(service_world.call(as_desk, "GET", "lead-list").text)

    def change(**body):
        return service_world.call(as_boss, "PATCH", f"team/{desk}", json=body)

    assert seen() == set(CASES)
    # A list alone means "only these".
    changed = change(service_ids=[services[CASES["PT"]]])
    assert changed.status_code == 200 and changed.json()["all_services"] is False
    assert seen() == {"PT", "UN", "EM"}
    change(service_ids=[services[CASES["PF"]], services[CASES["PM"]]])
    assert seen() == {"PF", "PM", "PX", "UN", "EM"}
    # A service that is switched off or removed never turns "only these" into everything.
    db.execute("update case_types set is_active=false where name=%s", (CASES["PF"],))
    assert change(name="Front Desk").status_code == 200
    assert "PT" not in seen()
    listed = service_world.call(as_boss, "GET", "team").json()["services"]
    assert [s["is_active"] for s in listed if s["name"] == CASES["PF"]] == [False]
    db.execute("delete from staff_user_services")
    db.execute("delete from case_types where name=%s and not exists(select 1 from appointments a "
               "where a.case_type_id=case_types.id)", (CASES["PF"],))
    assert "PT" not in seen() and "PM" not in seen()
    assert change(all_services=False, service_ids=[]).status_code == 200  # nothing changed
    assert change(service_ids=[999_999]).status_code == 422
    assert change(all_services=True).status_code == 200 and "PT" in seen()
    assert change(all_services=False, service_ids=[]).status_code == 422
    assert service_world.call(as_boss, "PATCH", f"team/{boss}",
                              json={"service_ids": [services[CASES["PT"]]]}).status_code == 409
    limited_admin = {"name": "X", "email": "x@example.test", "role": "super_admin", "all_offices": True,
                     "service_ids": [services[CASES["PT"]]]}
    assert service_world.call(as_boss, "POST", "team", json=limited_admin).status_code == 422
    assert service_world.call(as_desk, "PATCH", f"team/{desk}", json={"all_services": True}).status_code == 403


def test_deactivating_counts_on_the_next_request_and_reactivating_needs_a_new_sign_in(team):
    assert team.call(team.as_dana, "GET", "me").status_code == 200
    assert team.call(team.as_boss, "PATCH", f"team/{team.dana}", json={"is_active": False}).status_code == 200
    assert team.call(team.as_dana, "GET", "snapshot").status_code == 401
    refused = team.google()
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "inactive")
    assert team.call(team.as_boss, "PATCH", f"team/{team.dana}", json={"is_active": True}).status_code == 200
    assert team.call(team.as_dana, "GET", "snapshot").status_code == 401  # the old session stays ended
    assert team.call(team.headers(team.google().json()), "GET", "snapshot").status_code == 200
    assert _audits(team)[-2:] == ["staff.deactivated", "staff.reactivated"]


def test_a_demoted_admin_loses_the_admin_pages_at_once(team):
    assert team.call(team.as_second, "GET", "team").status_code == 200
    assert team.call(team.as_boss, "PATCH", f"team/{team.second}", json={"role": "employee"}).status_code == 200
    assert team.call(team.as_second, "GET", "team").status_code == 403


@pytest.mark.parametrize("change,code", [
    ({"sub": "g-2"}, "other_google_account"),
    ({"email": "nobody@clinic.example"}, "not_on_team"),
    ({"email_verified": False}, "unverified"),
    ({"hosted_domain": None}, "wrong_domain"),
    ({"hosted_domain": "example.test"}, "wrong_domain"),
])
def test_google_refusals(team, change, code):
    before = team.db.execute("select count(*) as n from staff_users").fetchone()
    response = team.google(**change)
    assert response.status_code == 403 and response.json()["detail"]["code"] == code
    assert team.db.execute("select count(*) as n from staff_users").fetchone() == before


def test_google_links_once_and_an_outside_address_needs_no_workspace(team):
    outside = team.add("Helper", email="helper@example.test")
    assert team.google("g-9", " Helper@Example.test ", hosted_domain=None).status_code == 200
    row = team.db.execute("select google_sub,last_login_at from staff_users where id=%s", (outside,)).fetchone()
    assert row["google_sub"] == "g-9" and row["last_login_at"]
    # The account of one person cannot become another person's.
    team.add("Other", email="other@example.test")
    assert team.google("g-9", "other@example.test", hosted_domain=None).status_code == 403
    assert _audits(team).count("staff.google_linked") == 2  # Dana's and the helper's, first time only


def test_resetting_google_ends_the_session_and_links_the_next_account(team):
    assert team.call(team.as_boss, "POST", f"team/{team.dana}/reset-google").status_code == 200
    assert team.call(team.as_dana, "GET", "me").status_code == 401
    assert team.google("g-2").status_code == 200
    assert team.google("g-1").status_code == 403


def test_a_new_email_signs_the_old_account_out(team):
    changed = team.call(team.as_boss, "PATCH", f"team/{team.dana}", json={"email": "New.Desk@clinic.example"})
    assert changed.json()["email"] == "new.desk@clinic.example" and not changed.json()["google_linked"]
    assert team.call(team.as_dana, "GET", "me").status_code == 401
    assert team.google().json()["detail"]["code"] == "not_on_team"


def test_adding_people(team):
    dana_point = team.ids["offices"]["Dana Point"]
    person = {"name": "New Person", "email": "New@clinic.example", "office_ids": [dana_point]}
    created = team.call(team.as_boss, "POST", "team", json=person)
    assert created.status_code == 201 and created.json()["email"] == "new@clinic.example"
    assert team.call(team.as_boss, "POST", "team", json=person).status_code == 409
    for bad in ({"office_ids": []}, {"office_ids": [999_999]}, {"email": "no-address"}, {"name": "  "},
                {"role": "owner"}, {"role": "super_admin"}, {"all_offices": "yes"}, {"google_sub": "x"}):
        response = team.call(team.as_boss, "POST", "team", json={**person, "email": "b@clinic.example", **bad})
        assert response.status_code == 422, bad
    people = team.call(team.as_boss, "GET", "team").json()["people"]
    assert len(people) == 4 and [p["name"] for p in people if p["is_you"]] == ["Boss One"]
    entry = team.db.execute("select * from dashboard_audit_log where action='staff.added'").fetchone()
    assert "clinic.example" not in str(entry) and "New Person" not in str(entry)


def test_nobody_changes_their_own_access(team):
    for change in ({"role": "employee"}, {"is_active": False},
                   {"role": "employee", "all_offices": False, "office_ids": [1]}):
        assert team.call(team.as_boss, "PATCH", f"team/{team.boss}", json=change).status_code == 409
    assert team.call(team.as_boss, "POST", f"team/{team.boss}/reset-google").status_code == 409
    # Their own first Google address and name are fine: that is how the first admin moves to Google.
    assert team.call(team.as_boss, "PATCH", f"team/{team.boss}",
                     json={"email": "boss@clinic.example", "name": "Boss"}).status_code == 200
    assert team.call(team.as_boss, "GET", "me").json()["name"] == "Boss"
    assert team.call(team.as_boss, "PATCH", f"team/{team.boss}",
                     json={"email": "else@clinic.example"}).status_code == 409


@pytest.mark.parametrize("change", [{"role": "employee"}, {"is_active": False}])
def test_two_admins_removing_each_other_leave_one(team, change):
    """At the same moment, many times: without the lock both succeed and nobody is left."""
    for _ in range(12):
        start = Barrier(2)

        def remove(headers, target, start=start):
            start.wait()
            return team.call(headers, "PATCH", f"team/{target}", json=change).status_code

        sessions = [team.headers(team.password(login).json()) for login in ("admin", "boss2")]
        with ThreadPoolExecutor(2) as pool:
            codes = sorted(f.result() for f in [
                pool.submit(remove, sessions[0], team.second), pool.submit(remove, sessions[1], team.boss)])
        left = team.db.execute("select count(*) as n from staff_users where is_active and role='super_admin'"
                               ).fetchone()["n"]
        assert left == 1 and codes[0] == 200 and codes[1] in {401, 403}
        team.db.execute("update staff_users set role='super_admin',all_offices=true,is_active=true "
                        "where login_id is not null")


def test_the_last_admin_stays(team):
    # A server command is nobody's "own" change, so this rule is what stops it.
    from rpt_agent.db import transaction
    from rpt_agent.services import staff

    team.db.execute("update staff_users set role='employee' where id=%s", (team.second,))
    for change in ({"role": "employee"}, {"is_active": False}):
        with pytest.raises(staff.StaffError, match="last admin"), transaction() as conn:
            staff.change_person(conn, team.ids["practice"], team.boss, change, actor_staff_id=None,
                                from_server=True)


def test_password_sign_in_needs_a_row(team):
    assert team.password("stranger").json()["detail"]["code"] == "not_on_team"
    team.db.execute("update staff_users set is_active=false where id=%s", (team.second,))
    assert team.password("boss2").json()["detail"]["code"] == "inactive"


def test_the_database_refuses_what_the_page_refuses(team):
    import psycopg

    for sql in ("update staff_users set all_offices=false where role='super_admin'",
                "update staff_users set all_services=false where role='super_admin'",
                "update staff_users set email='Mixed@Case.test' where login_id='admin'",
                "update staff_users set login_id='staff-5' where login_id='admin'",
                "update staff_users set login_id=null where login_id='admin'",
                "update staff_users set role='owner'"):
        with pytest.raises(psycopg.errors.CheckViolation):
            team.db.execute(sql)


def _cli(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["rpt", *args])
    cli.main()


def test_first_admin_from_the_server(world, monkeypatch, capsys):  # noqa: F811
    _cli(monkeypatch, "staff-add", "--name", "First", "--role", "admin", "--login-id", "admin")
    session = world.call(TOKEN, "POST", "session/password", json={"login_id": "admin"}).json()
    assert load_staff_actor(session["staff_id"], session["session_version"]).role == "super_admin"
    # Again with an address: the same person, not a second one.
    _cli(monkeypatch, "staff-add", "--name", "First", "--role", "admin", "--login-id", "admin",
         "--email", "first@example.test")
    _cli(monkeypatch, "staff-add", "--name", "Desk", "--role", "staff", "--email", "desk@example.test",
         "--office", "dana point")
    capsys.readouterr()
    _cli(monkeypatch, "staff-list")
    listed = capsys.readouterr().out
    assert "first@example.test" not in listed and "Dana Point" in listed
    assert world.db.execute("select count(*) as n from staff_users").fetchone()["n"] == 2
    with pytest.raises(SystemExit, match="unknown office"):
        _cli(monkeypatch, "staff-add", "--name", "X", "--role", "staff", "--email", "x@example.test",
             "--office", "Atlantis")


def _access(world, staff_id):  # noqa: F811
    return world.db.execute(
        "select s.role,s.all_offices,s.all_services,s.is_active,"
        "(select count(*) from staff_user_offices o where o.staff_user_id=s.id) as offices,"
        "(select count(*) from staff_user_services v where v.staff_user_id=s.id) as services "
        "from staff_users s where s.id=%s", (staff_id,)).fetchone()


def test_staff_add_changes_only_what_it_names(world, monkeypatch, capsys):  # noqa: F811
    desk = ("staff-add", "--email", "desk@example.test")
    _cli(monkeypatch, *desk, "--name", "Desk", "--role", "staff", "--office", "Dana Point", "--service",
         CASES["PT"])
    staff_id = world.db.execute("select id from staff_users").fetchone()["id"]
    before = _access(world, staff_id)
    assert (before["all_offices"], before["all_services"], before["offices"]) == (False, False, 1)
    capsys.readouterr()

    _cli(monkeypatch, *desk, "--name", "Desk Renamed", "--role", "staff", "--login-id", "desk")
    out = capsys.readouterr().out
    assert _access(world, staff_id) == before
    assert "name changed; login ID changed" in out and "Renamed" not in out and "example" not in out
    _cli(monkeypatch, *desk)
    assert "nothing changed" in capsys.readouterr().out
    _cli(monkeypatch, *desk, "--office", "Mission Viejo")
    assert "offices Dana Point -> Mission Viejo" in capsys.readouterr().out
    assert _access(world, staff_id) == before

    # Switched off stays off, until the command says so.
    world.db.execute("update staff_users set is_active=false")
    _cli(monkeypatch, *desk, "--all-services")
    assert "services Physical Therapy -> all services" in capsys.readouterr().out
    assert not _access(world, staff_id)["is_active"]
    _cli(monkeypatch, *desk, "--activate")
    assert "access switched on" in capsys.readouterr().out and _access(world, staff_id)["is_active"]


def test_the_first_admin_is_one_command_and_one_person(world, monkeypatch, capsys):  # noqa: F811
    _cli(monkeypatch, "staff-add", "--name", "First", "--role", "admin", "--email", "first@clinic.example",
         "--login-id", "admin")
    assert "Google and the password login" in capsys.readouterr().out
    assert world.db.execute("select email,login_id from staff_users").fetchall() == [
        {"email": "first@clinic.example", "login_id": "admin"}]


@pytest.mark.parametrize("bad", [
    ["--name", "Zq" + "x" * 130], ["--name", "Zq\ud800"], ["--name", "Zq\x07"], ["--name", "\u200b"], [],
    ["--name", "Zq", "--login-id", "Zq bad id"], ["--name", "Zq", "--login-id", "staff-12"],
    ["--name", "Zq", "--email", "zq@nowhere"], ["--name", "Zq", "--email", "zq\udcff@example.test"],
    ["--name", "Zq", "--office", "Zq"], ["--name", "Zq", "--all-offices", "--office", "Dana Point"],
])
def test_staff_add_refuses_bad_input_without_repeating_it(world, monkeypatch, bad):  # noqa: F811
    email = [] if "--email" in bad else ["--email", "zq@example.test"]
    with pytest.raises(SystemExit) as refused:
        _cli(monkeypatch, "staff-add", "--role", "staff", *email, *bad)
    assert refused.value.code and "zq" not in str(refused.value).lower()
    assert world.db.execute("select count(*) as n from staff_users").fetchone()["n"] == 0


def test_a_database_refusal_is_not_repeated_either(world, monkeypatch):  # noqa: F811
    world.db.execute("alter table staff_users add constraint no_zq check (display_name<>'Zq')")
    with pytest.raises(SystemExit) as refused:
        _cli(monkeypatch, "staff-add", "--name", "Zq", "--role", "admin", "--login-id", "zqlogin")
    assert "not saved" in str(refused.value) and "zq" not in str(refused.value).lower()


BAD_TEXT = ["\x00", "A\x00B", "A\ud800", "\u200b\u200d", "\u3164", " ", "\u202e", "A\nB"]


@pytest.mark.parametrize("name", BAD_TEXT)
def test_the_team_api_refuses_unreadable_names(team, name):
    person = {"name": name, "email": "new@example.test", "all_offices": True}
    before = team.db.execute("select count(*) as n from staff_users").fetchone()
    # As JSON escapes, the way a broken client would send them.
    for method, path, body in (("POST", "team", person), ("PATCH", f"team/{team.dana}", {"name": name})):
        response = team.call({**team.as_boss, "Content-Type": "application/json"}, method, path,
                             content=json.dumps(body))
        assert response.status_code == 422, (method, response.text)
    assert team.db.execute("select count(*) as n from staff_users").fetchone() == before


@pytest.mark.parametrize("email", ["a\x00@example.test", "a\ud800@example.test", "a\u200b@example.test"])
def test_the_team_api_refuses_unreadable_addresses(team, email):
    body = json.dumps({"name": "New", "email": email, "all_offices": True})
    response = team.call({**team.as_boss, "Content-Type": "application/json"}, "POST", "team", content=body)
    assert response.status_code == 422
    for path, sign_in in (("session/google", {"sub": "x", "email": email, "email_verified": True}),
                          ("session/google", {"sub": "x\x00", "email": "dana@clinic.example", "email_verified": True}),
                          ("session/password", {"login_id": email[:5]})):
        response = team.call({**TOKEN, "Content-Type": "application/json"}, "POST", path, content=json.dumps(sign_in))
        assert response.status_code in (403, 422), (path, response.text)


@pytest.mark.parametrize("sub,status", [
    ("104738291", 200), ("!A~z-9", 200), ("x" * 255, 200), ("x" * 256, 422), ("", 422), ("a b", 422), ("a\n", 422),
    ("a\x7f", 422), ("\u00e9", 422), ("a\u200b", 422),
])
def test_a_google_account_id_is_plain_visible_ascii(team, sub, status):
    """The id is what links a person for good: two that look alike must not both be possible."""
    team.db.execute("update staff_users set google_sub=null where id=%s", (team.dana,))
    response = team.google(sub=sub)
    assert response.status_code == status, response.text


def test_a_person_with_a_closed_office_can_still_be_changed(team):
    offices = team.ids["offices"]
    dana, laguna, viejo = (offices[name] for name in ("Dana Point", "Laguna Niguel", "Mission Viejo"))

    def save(ids):
        return team.call(team.as_boss, "PATCH", f"team/{team.dana}",
                         json={"role": "employee", "all_offices": False, "office_ids": ids})

    assert save([dana, laguna]).status_code == 200
    team.db.execute("update booking_locations set is_active=false where id=any(%s)", ([dana, viejo],))
    listed = {o["id"]: o["is_active"] for o in team.call(team.as_boss, "GET", "team").json()["offices"]}
    assert listed == {laguna: True, dana: False}  # the closed one someone holds, not the other
    assert save([dana]).status_code == 200                     # keep it, drop the open one
    assert marks_in(team.call(team.as_dana, "GET", "lead-list").text) == set()
    assert save([dana, viejo]).status_code == 422              # a closed office cannot be added
    assert save([laguna]).status_code == 200                   # untick it
    assert save([dana, laguna]).status_code == 422             # and then it is gone


def test_password_sign_in_waits_for_a_switch_off_in_progress(team):
    """Read without a lock, it let the person in on the row as it was a moment before."""
    import psycopg

    with psycopg.connect(team.url) as admin, ThreadPoolExecutor(1) as pool:
        admin.execute("update staff_users set is_active=false where id=%s", (team.second,))
        waiting = pool.submit(team.password, "boss2")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not team.db.execute(
            "select 1 from pg_stat_activity where datname=current_database() and wait_event_type='Lock'"
        ).fetchone():
            time.sleep(0.02)
        admin.commit()
        response = waiting.result(10)
    assert response.status_code == 403 and response.json()["detail"]["code"] == "inactive"


def test_the_apps_connections_do_not_compile_queries(world):  # noqa: F811
    with transaction() as conn:
        assert conn.execute("show jit").fetchone()["jit"] == "off"
