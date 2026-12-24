"""Every dashboard route has a declared access rule, and the rule is what the route enforces."""

import pytest
from dashboard_people import signed_in
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from rpt_agent.access_rules import ACCESS_RULES, ADMIN, EVERYTHING, OFFICES, SERVICE, SIGNED_IN
from rpt_agent.api import app
from rpt_agent.config import get_settings
from rpt_agent.security import require_dashboard_auth, require_dashboard_service


def _calls(dependant) -> set:
    return {dependant.call} | {call for d in dependant.dependencies for call in _calls(d)}


def _api_routes(routes):
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif included := getattr(route, "original_router", None):  # FastAPI keeps routers nested
            yield from _api_routes(included.routes)


ROUTES = {(method, route.path): _calls(route.dependant)
          for route in _api_routes(app.routes) for method in route.methods}


def test_every_route_that_needs_a_person_or_the_dashboard_has_a_rule():
    # The list is only worth something if it found the routes: webhooks and tools are in it too.
    assert ("POST", "/api/v1/vapi/tools") in ROUTES
    dashboard = {key for key, calls in ROUTES.items()
                 if require_dashboard_auth in calls or key[1].startswith("/api/v1/dashboard")}
    assert dashboard - set(ACCESS_RULES) == set(), "add the route to access_rules.py"
    assert set(ACCESS_RULES) - set(ROUTES) == set(), "access_rules.py names a route that is gone"
    assert set(ACCESS_RULES.values()) <= {SERVICE, SIGNED_IN, OFFICES, EVERYTHING, ADMIN}


def test_routes_check_who_is_asking_as_their_rule_says():
    for key, rule in ACCESS_RULES.items():
        expected = require_dashboard_service if rule == SERVICE else require_dashboard_auth
        assert expected in ROUTES[key], key


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("DASHBOARD_API_TOKEN", "x" * 32)
    get_settings.cache_clear()
    yield TestClient(app)
    get_settings.cache_clear()


def _url(path: str) -> str:
    return (path.replace("{lead_id}", "00000000-0000-4000-8000-000000000001")
            .replace("{staff_id}", "1").replace("{version_id}", "1").replace("{step_id}", "1")
            .replace("{template_id}", "1").replace("{event_id}", "1").replace("{stride_id}", "1"))


@pytest.mark.parametrize("key", sorted(key for key, rule in ACCESS_RULES.items() if rule == ADMIN))
def test_admin_routes_refuse_staff_even_with_every_office(client, key):
    response = client.request(key[0], _url(key[1]), headers=signed_in(role="employee"), json={})
    assert response.status_code == 403


@pytest.mark.parametrize("key", sorted(key for key, rule in ACCESS_RULES.items() if rule == EVERYTHING))
def test_all_office_routes_refuse_a_limited_person(client, key):
    headers = signed_in(role="employee", all_offices=False, office_ids=[1, 2, 3])
    assert client.request(key[0], _url(key[1]), headers=headers).status_code == 403


@pytest.mark.parametrize("key", sorted(ACCESS_RULES))
def test_every_route_refuses_a_request_without_the_service_token(client, key):
    assert client.request(key[0], _url(key[1]), json={}).status_code == 401
    wrong = {**signed_in(), "X-Dashboard-Token": "y" * 32}
    assert client.request(key[0], _url(key[1]), headers=wrong, json={}).status_code == 401


@pytest.mark.parametrize("key", sorted(key for key, rule in ACCESS_RULES.items() if rule != SERVICE))
def test_the_service_token_alone_is_not_a_person(client, key):
    response = client.request(key[0], _url(key[1]), headers={"X-Dashboard-Token": "x" * 32}, json={})
    assert response.status_code == 401
