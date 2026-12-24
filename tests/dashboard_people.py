"""Signed-in people for dashboard tests, without a staff_users row.

`person()` is the actor a route gets; `signed_in()` is the request headers of the dashboard server
for such a person (conftest.py answers security.load_staff_actor for them). Both default to an admin,
who sees every office and service. Tests of the sign-in itself use real rows (test_staff_integration.py)."""

from itertools import count

from rpt_agent.security import DashboardActor

SESSION_VERSION = 1
_ids = count(9_000_001)   # far from any real row's id
KNOWN: dict[int, DashboardActor] = {}


def person(user_id="staff-1", role="super_admin", *, name="", practice_id=1, all_offices=True,
           office_ids=(), all_services=True, service_ids=()) -> DashboardActor:
    staff_id = next(_ids)
    actor = KNOWN[staff_id] = DashboardActor(
        user_id, user_id, user_id, name, role, practice_id, staff_id, all_offices, tuple(office_ids),
        all_services, tuple(service_ids))
    return actor


def headers_for(actor: DashboardActor, token="x" * 32) -> dict[str, str]:
    return {"X-Dashboard-Token": token, "X-Dashboard-User-ID": str(actor.staff_id),
            "X-Dashboard-Session-Version": str(SESSION_VERSION)}


def signed_in(user_id="staff-1", name="Test Administrator", role="super_admin", *, token="x" * 32,
              **access) -> dict[str, str]:
    return headers_for(person(user_id, role, name=name, **access), token)
