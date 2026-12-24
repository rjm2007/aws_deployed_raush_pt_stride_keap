import hashlib
import hmac
import json
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from dashboard_people import signed_in
from fastapi import HTTPException
from starlette.requests import Request

from rpt_agent import security
from rpt_agent.config import get_settings
from rpt_agent.security import sign_slot, verify_slot


def dashboard_request(*, token="x" * 32, user_id="7", version="3", path="/api/v1/dashboard/snapshot",
                      extra=()) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": path,
        "route": SimpleNamespace(path=path),
        "headers": [
            (b"x-dashboard-token", token.encode()),
            (b"x-dashboard-user-id", user_id.encode()),
            (b"x-dashboard-session-version", version.encode()),
            *extra,
        ],
    })


@pytest.fixture
def staff_row(monkeypatch):
    """The staff_users row the fake database returns for id 7, session 3 (None = no active row)."""
    row = {"id": 7, "practice_id": 1, "login_id": None, "display_name": "Alex Morgan",
           "role": "employee", "all_offices": False, "office_ids": [2],
           "all_services": False, "service_ids": [5]}

    class Connection:
        def execute(self, sql, params):
            assert "s.is_active" in sql and "s.session_version=%s" in sql
            found = params == (7, 3) and row
            return SimpleNamespace(fetchone=lambda: found or None)

    @contextmanager
    def fake_transaction():
        yield Connection()

    monkeypatch.setenv("DASHBOARD_API_TOKEN", "x" * 32)
    monkeypatch.setattr(security, "transaction", fake_transaction)
    get_settings.cache_clear()
    yield row
    get_settings.cache_clear()


def test_slot_token_round_trip(monkeypatch):
    monkeypatch.setenv("SLOT_TOKEN_SECRET", "test-secret-that-is-long")
    get_settings.cache_clear()
    token = sign_slot('{"lead_id":"lead-1"}', int(time.time()) + 60)
    payload, expires = verify_slot(token)
    assert payload == '{"lead_id":"lead-1"}'
    assert expires > time.time()


def test_slot_token_tamper_and_expiry(monkeypatch):
    monkeypatch.setenv("SLOT_TOKEN_SECRET", "test-secret-that-is-long")
    get_settings.cache_clear()
    token = sign_slot("payload", int(time.time()) - 1)
    with pytest.raises(ValueError, match="invalid or expired"):
        verify_slot(token)
    valid = sign_slot("payload", int(time.time()) + 60)
    tamper_at = len(valid) // 2
    tampered = valid[:tamper_at] + ("A" if valid[tamper_at] != "A" else "B") + valid[tamper_at + 1:]
    with pytest.raises(ValueError, match="invalid or expired"):
        verify_slot(tampered)


def test_vapi_hmac_authentication(monkeypatch):
    from fastapi.testclient import TestClient

    import rpt_agent.api as api_module

    monkeypatch.setenv("VAPI_WEBHOOK_SECRET", "unused-bearer")
    monkeypatch.setenv("VAPI_HMAC_SECRET", "hmac-secret")
    get_settings.cache_clear()
    payload = {"message": {"toolCallList": [{"id": "x", "name": "unknown", "arguments": {}}]}}
    body = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = str(int(time.time()))
    signature = hmac.new(b"hmac-secret", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    response = TestClient(api_module.app).post(
        "/api/v1/vapi/tools", content=body,
        headers={"Content-Type": "application/json", "X-Vapi-Timestamp": timestamp,
                 "X-Vapi-Signature": signature},
    )
    assert response.status_code == 200


def test_dashboard_auth_takes_role_and_offices_from_the_database_only(staff_row):
    actor = security.require_dashboard_auth(dashboard_request(extra=[
        (b"x-dashboard-user-role", b"super_admin"), (b"x-dashboard-user-name", b"Someone%20Else"),
        (b"x-dashboard-offices", b"1,2,3")]))
    assert (actor.user_id, actor.display_name, actor.role) == ("staff-7", "Alex Morgan", "employee")
    assert (actor.scope.all_offices, actor.scope.office_ids) == (False, (2,))
    assert (actor.scope.all_services, actor.scope.service_ids) == (False, (5,))


def test_a_password_login_keeps_its_old_id(staff_row):
    # Leads they own and the audit log already carry it.
    staff_row["login_id"] = "alex.1"
    assert security.require_dashboard_auth(dashboard_request()).user_id == "alex.1"


@pytest.mark.parametrize("changed", [
    {"user_id": "8"}, {"version": "2"}, {"user_id": ""}, {"version": ""}, {"user_id": "admin"},
    {"user_id": "-7"}, {"user_id": "7 or 1=1"}, {"user_id": "9" * 30}, {"user_id": "0"},
])
def test_dashboard_auth_refuses_an_unknown_ended_or_malformed_session(staff_row, changed):
    with pytest.raises(HTTPException) as exc:
        security.require_dashboard_auth(dashboard_request(**changed))
    assert exc.value.status_code == 401


def test_a_route_without_an_access_rule_is_closed(staff_row):
    staff_row.update(role="super_admin", all_offices=True, all_services=True)
    with pytest.raises(HTTPException) as exc:
        security.require_dashboard_auth(dashboard_request(path="/api/v1/dashboard/new-page"))
    assert exc.value.status_code == 403


def test_an_actor_without_access_filled_in_sees_nothing():
    scope = security.DashboardActor("someone", "someone").scope
    assert scope.limited and scope.leads("l").startswith("(false and ") and not scope.has_office(1) and not scope.has_service(1)


def test_dashboard_auth_rejects_identity_without_valid_proxy_token(staff_row):
    with pytest.raises(HTTPException) as exc:
        security.require_dashboard_auth(dashboard_request(token="wrong"))
    assert exc.value.status_code == 401


def test_employee_gets_403_from_admin_api(monkeypatch):
    from fastapi.testclient import TestClient

    import rpt_agent.api as api_module

    monkeypatch.setenv("DASHBOARD_API_TOKEN", "x" * 32)
    get_settings.cache_clear()
    try:
        response = TestClient(api_module.app).delete(
            "/api/v1/dashboard/leads/00000000-0000-4000-8000-000000000001",
            headers=signed_in("sarah", "Sarah Johnson", "employee"),
        )
        assert response.status_code == 403
    finally:
        get_settings.cache_clear()
