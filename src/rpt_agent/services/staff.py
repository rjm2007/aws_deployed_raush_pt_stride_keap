"""Staff logins: who may use the dashboard, with which role, offices and services (2026-12-24).

The table (migration 062) is the only place this is decided; `security.load_staff_actor` reads it on
every request. The Team page and `rpt staff-add` both go through this module.

Every change takes one lock first (`_lock`), so two admins acting at the same moment run one after
the other: each sees the other's change before the "is there still an admin?" check. Without it two
admins could demote each other and lock the clinic out.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from psycopg.errors import UniqueViolation

ADMIN_ROLE, STAFF_ROLE = "super_admin", "employee"
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
LOGIN_ID_PATTERN = re.compile(r"^(?!staff-[0-9]+$)[a-z0-9][a-z0-9._-]{2,31}$")
# Letters to Unicode, blank on the screen (Hangul fillers).
_BLANK_LETTERS = "\u115f\u1160\u3164\uffa0"

_PEOPLE_SQL = (
    "select s.id,s.email,s.login_id,s.display_name,s.role,s.all_offices,s.all_services,s.is_active,"
    "s.google_sub is not null as google_linked,s.last_login_at,s.session_version,"
    "array(select o.booking_location_id from staff_user_offices o where o.staff_user_id=s.id "
    "order by 1) as office_ids,"
    "array(select v.case_type_id from staff_user_services v where v.staff_user_id=s.id "
    "order by 1) as service_ids from staff_users s where s.practice_id=%s "
)


class StaffError(Exception):
    def __init__(self, status_code: int, detail: str, code: str = ""):
        super().__init__(detail)
        self.status_code, self.detail, self.code = status_code, detail, code


def clean_email(value: str | None) -> str | None:
    email = (value or "").strip().lower()
    if not email:
        return None
    if len(email) > 254 or not email.isprintable() or not EMAIL_PATTERN.match(email):
        raise StaffError(422, "Enter a full email address.")
    return email


def clean_name(value: str) -> str:
    """A name people can read on the Team page: at least one letter or digit, no control characters
    or broken text (which the database refuses)."""
    name = value.strip()
    if (not 1 <= len(name) <= 120 or any(unicodedata.category(c) in ("Cc", "Cs") for c in name)
            or not any(c.isalnum() and c not in _BLANK_LETTERS for c in name)):
        raise StaffError(422, "Enter a name.")
    return name


def clean_login_id(value: str | None) -> str | None:
    login_id = (value or "").strip().lower()
    if login_id and not LOGIN_ID_PATTERN.match(login_id):
        raise StaffError(422, "A login ID has 3 to 32 letters, digits, dots, dashes or underscores.")
    return login_id or None


def _lock(conn, practice_id: int) -> None:
    conn.execute("select pg_advisory_xact_lock(hashtextextended(%s,0))", (f"staff:{practice_id}",))


def offices(conn, practice_id: int, *, also: tuple[int, ...] = ()) -> list[dict[str, Any]]:
    """The open offices, plus closed ones someone still holds (`also`)."""
    return conn.execute(
        "select id,name,is_active from booking_locations where practice_id=%s "
        "and (is_active or id=any(%s)) order by is_active desc,sort_order,lower(name)",
        (practice_id, list(also)),
    ).fetchall()


def services(conn, practice_id: int, *, also: tuple[int, ...] = ()) -> list[dict[str, Any]]:
    """The active services, plus switched-off ones someone still holds (`also`)."""
    return conn.execute(
        "select id,name,is_active from case_types where practice_id=%s and (is_active or id=any(%s)) "
        "order by is_active desc,lower(name)", (practice_id, list(also)),
    ).fetchall()


def people(conn, practice_id: int) -> list[dict[str, Any]]:
    return conn.execute(
        _PEOPLE_SQL + "order by s.is_active desc,lower(s.display_name),s.id", (practice_id,)
    ).fetchall()


def viewer(conn, actor) -> dict[str, Any]:
    """Who is signed in, for the dashboard's shell: role, offices and services as they are right now."""
    every = offices(conn, actor.practice_id)
    return {
        "staff_id": actor.staff_id, "user_id": actor.user_id, "name": actor.display_name,
        "role": actor.role, "all_offices": actor.all_offices,
        "offices": [{"id": office["id"], "name": office["name"]} for office in every if actor.scope.has_office(office["id"])],
        "all_services": actor.all_services,
        "services": [{"id": s["id"], "name": s["name"]} for s in services(conn, actor.practice_id)
                     if actor.scope.has_service(s["id"])],
    }


def _person(conn, practice_id: int, staff_id: int) -> dict[str, Any]:
    row = conn.execute(_PEOPLE_SQL + "and s.id=%s", (practice_id, staff_id)).fetchone()
    if not row:
        raise StaffError(404, "This person is not on the team list.")
    return dict(row)


def _require_admin_still(conn, practice_id: int, actor_staff_id: int | None) -> None:
    """The request was allowed before the lock; the admin may have been demoted while waiting."""
    if not conn.execute(
        "select 1 from staff_users where id=%s and practice_id=%s and is_active and role=%s",
        (actor_staff_id, practice_id, ADMIN_ROLE),
    ).fetchone():
        raise StaffError(403, "super admin access is required")


def _pick(wanted: list[int], everything: bool, known: set[int], what: str) -> list[int]:
    """The ids to store for one half of the access (offices or services)."""
    if everything:
        return []
    if not wanted:
        raise StaffError(422, f"Choose at least one {what}.")
    if not set(wanted) <= known:
        raise StaffError(422, f"One of these {what}s does not exist.")
    return sorted(set(wanted))


def _check_admin(role: str, all_offices: bool, all_services: bool) -> None:
    """Admins manage logins themselves, so a limited admin would be no limit at all."""
    if role == ADMIN_ROLE and not (all_offices and all_services):
        raise StaffError(422, "An admin always has all offices and all services.")


def _save(conn, table: str, column: str, staff_id: int, ids: list[int]) -> None:
    conn.execute(f"delete from {table} where staff_user_id=%s", (staff_id,))
    for value in ids:
        conn.execute(f"insert into {table}(staff_user_id,{column}) values(%s,%s)", (staff_id, value))


def _save_offices(conn, staff_id: int, ids: list[int]) -> None:
    _save(conn, "staff_user_offices", "booking_location_id", staff_id, ids)


def _save_services(conn, staff_id: int, ids: list[int]) -> None:
    _save(conn, "staff_user_services", "case_type_id", staff_id, ids)


def add_person(conn, practice_id: int, *, actor_staff_id: int | None, name: str, email: str | None,
               role: str, all_offices: bool, office_ids: list[int], all_services: bool = True,
               service_ids: list[int] | None = None, login_id: str | None = None,
               from_server: bool = False) -> dict[str, Any]:
    _lock(conn, practice_id)
    if not from_server:
        _require_admin_still(conn, practice_id, actor_staff_id)
    name, email, login_id = clean_name(name), clean_email(email), clean_login_id(login_id)
    if not email and not login_id:
        raise StaffError(422, "Enter a full email address.")
    _check_admin(role, all_offices, all_services)
    office_ids = _pick(office_ids, all_offices, {o["id"] for o in offices(conn, practice_id)}, "office")
    service_ids = _pick(service_ids or [], all_services,
                        {s["id"] for s in services(conn, practice_id)}, "service")
    try:
        with conn.transaction():
            row = conn.execute(
                "insert into staff_users(practice_id,email,login_id,display_name,role,all_offices,"
                "all_services) values(%s,%s,%s,%s,%s,%s,%s) returning id",
                (practice_id, email, login_id, name, role, all_offices, all_services),
            ).fetchone()
    except UniqueViolation:
        raise StaffError(409, "This person is already on the team list.") from None
    _save_offices(conn, row["id"], office_ids)
    _save_services(conn, row["id"], service_ids)
    return _person(conn, practice_id, row["id"])


def change_person(conn, practice_id: int, staff_id: int, changes: dict[str, Any], *,
                  actor_staff_id: int | None, from_server: bool = False) -> tuple[dict, dict]:
    """Apply `changes` (name, email, role, all_offices, office_ids, all_services,
    service_ids, is_active; from the server also login_id). Returns the person before and after. Refuses your own access and the last active admin."""
    _lock(conn, practice_id)
    if not from_server:
        _require_admin_still(conn, practice_id, actor_staff_id)
    before = _person(conn, practice_id, staff_id)
    role = changes.get("role", before["role"])
    all_offices = changes.get("all_offices", before["all_offices"])
    office_ids = changes.get("office_ids", before["office_ids"])
    all_services = changes.get("all_services", before["all_services"])
    service_ids = changes.get("service_ids", before["service_ids"])
    is_active = changes.get("is_active", before["is_active"])
    email = clean_email(changes["email"]) if "email" in changes else before["email"]
    name = clean_name(changes["name"]) if "name" in changes else before["display_name"]
    login_id = clean_login_id(changes.get("login_id")) or before["login_id"]
    offices_changed = all_offices != before["all_offices"] or (
        not all_offices and sorted(set(office_ids)) != list(before["office_ids"]))
    services_changed = all_services != before["all_services"] or (
        not all_services and sorted(set(service_ids)) != list(before["service_ids"]))
    access_changed = (role != before["role"] or is_active != before["is_active"]
                      or offices_changed or services_changed)
    email_changed = email != before["email"]
    if staff_id == actor_staff_id and not from_server:
        if access_changed:
            raise StaffError(409, "You cannot change your own role, offices, services or access. "
                                  "Ask another admin.")
        if email_changed and before["email"]:
            raise StaffError(409, "You cannot change your own email. Ask another admin.")
    if not email and not before["login_id"]:
        raise StaffError(422, "Enter a full email address.")
    was_admin = before["is_active"] and before["role"] == ADMIN_ROLE
    if was_admin and not (is_active and role == ADMIN_ROLE) and not conn.execute(
        "select 1 from staff_users where practice_id=%s and is_active and role=%s and id<>%s limit 1",
        (practice_id, ADMIN_ROLE, staff_id),
    ).fetchone():
        raise StaffError(409, "This is the last admin. Make someone else an admin first.")
    _check_admin(role, all_offices, all_services)
    # Only checked when they change: a clinic or service closed since then must not block a rename.
    # A closed office or switched-off service they already hold may stay ticked; it opens nothing.
    if offices_changed:
        known = {o["id"] for o in offices(conn, practice_id, also=tuple(before["office_ids"]))}
        office_ids = _pick(office_ids, all_offices, known, "office")
    if services_changed:
        known = {s["id"] for s in services(conn, practice_id, also=tuple(before["service_ids"]))}
        service_ids = _pick(service_ids, all_services, known, "service")
    # A new address is a new Google account, and whoever had the old one is signed out with it.
    new_account = email_changed and before["email"] is not None
    ends_sessions = new_account or (before["is_active"] and not is_active)
    try:
        with conn.transaction():
            conn.execute(
                "update staff_users set display_name=%s,email=%s,login_id=%s,role=%s,all_offices=%s,"
                "all_services=%s,is_active=%s,"
                "google_sub=case when %s then null else google_sub end,"
                "google_linked_at=case when %s then null else google_linked_at end,"
                "session_version=session_version+%s where id=%s",
                (name, email, login_id, role, all_offices,
                 all_services, is_active, new_account, new_account, int(ends_sessions), staff_id),
            )
    except UniqueViolation:
        raise StaffError(409, "Someone else on the team list has this email or login ID.") from None
    if offices_changed:
        _save_offices(conn, staff_id, office_ids)
    if services_changed:
        _save_services(conn, staff_id, service_ids)
    return before, _person(conn, practice_id, staff_id)


def reset_google(conn, practice_id: int, staff_id: int, *, actor_staff_id: int | None) -> dict[str, Any]:
    """Forget the linked Google account (the next sign-in with the email links again) and end the
    person's open sessions."""
    _lock(conn, practice_id)
    _require_admin_still(conn, practice_id, actor_staff_id)
    if staff_id == actor_staff_id:
        raise StaffError(409, "You cannot reset your own Google link. Ask another admin.")
    _person(conn, practice_id, staff_id)
    conn.execute(
        "update staff_users set google_sub=null,google_linked_at=null,"
        "session_version=session_version+1 where id=%s", (staff_id,),
    )
    return _person(conn, practice_id, staff_id)


# --- signing in --------------------------------------------------------------------------------

NOT_ON_TEAM = "This account has no access to the dashboard. Ask an admin to add you."
INACTIVE = "This login has been switched off. Ask an admin."
UNVERIFIED = "Google has not verified this email address, so it cannot be used here."
WRONG_DOMAIN = "Sign in with your clinic Google account, not a personal one with the same address."
OTHER_ACCOUNT = "This email was linked to a different Google account. Ask an admin to reset it."


def _signed_in(conn, staff_id: int) -> dict[str, Any]:
    return conn.execute(
        "update staff_users set last_login_at=now() where id=%s "
        "returning id,session_version,display_name,login_id", (staff_id,),
    ).fetchone()


def _active(row) -> None:
    if not row:
        raise StaffError(403, NOT_ON_TEAM, "not_on_team")
    if not row["is_active"]:
        raise StaffError(403, INACTIVE, "inactive")


def password_sign_in(conn, login_id: str) -> dict[str, Any]:
    """The dashboard server has checked the password of `login_id`; is that person on the team?"""
    row = conn.execute(
        "select id,is_active from staff_users where login_id=%s for update", (clean_login_id(login_id),)
    ).fetchone()
    _active(row)
    return _signed_in(conn, row["id"])


def google_sign_in(conn, *, sub: str, email: str, email_verified: bool, hosted_domain: str | None,
                   workspace_domain: str) -> tuple[dict[str, Any], bool]:
    """The dashboard server has validated Google's ID token; may this account in? Returns the
    session and whether this sign-in linked the account."""
    if not email_verified:
        raise StaffError(403, UNVERIFIED, "unverified")
    email = clean_email(email) or ""
    row = conn.execute(
        "select id,practice_id,is_active,google_sub from staff_users where email=%s for update",
        (email,),
    ).fetchone()
    _active(row)
    # Anyone can make a personal Google account on somebody's work address; only an account the
    # Workspace itself manages carries the hosted domain.
    workspace_domain = workspace_domain.strip().lower()
    if (workspace_domain and email.endswith(f"@{workspace_domain}")
            and (hosted_domain or "").strip().lower() != workspace_domain):
        raise StaffError(403, WRONG_DOMAIN, "wrong_domain")
    if row["google_sub"] is not None:
        if row["google_sub"] != sub:
            raise StaffError(403, OTHER_ACCOUNT, "other_google_account")
        return _signed_in(conn, row["id"]), False
    try:
        with conn.transaction():
            conn.execute("update staff_users set google_sub=%s,google_linked_at=now() where id=%s",
                         (sub, row["id"]))
    except UniqueViolation:
        # This Google account already belongs to another person on the list.
        raise StaffError(403, OTHER_ACCOUNT, "other_google_account") from None
    return _signed_in(conn, row["id"]), True
