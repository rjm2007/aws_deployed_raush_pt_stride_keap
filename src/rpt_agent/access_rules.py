"""The access rule of every dashboard route (2026-12-24).

`security.require_dashboard_auth` looks the route up here on every request and refuses one that is
missing, and tests/test_access_rules.py lists the app's routes against this table: a new route
cannot be added without saying who may use it.

- SERVICE     the dashboard server itself (service token), before anyone is signed in
- SIGNED_IN   anyone signed in: clinic-wide settings, no patient data
- OFFICES     anyone signed in, limited to their offices and services (services/staff_access.py)
- EVERYTHING  only people with every office and service: records nobody can place in one
- ADMIN       only admins (who always have every office and service)

OFFICES is a promise the route keeps in its queries; the other three are enforced in security.py.
"""

from __future__ import annotations

SERVICE, SIGNED_IN, OFFICES, EVERYTHING, ADMIN = (
    "service", "signed_in", "offices", "everything", "admin")

_D = "/api/v1/dashboard"

ACCESS_RULES: dict[tuple[str, str], str] = {
    # Sign-in and people
    ("POST", f"{_D}/session/password"): SERVICE,
    ("POST", f"{_D}/session/google"): SERVICE,
    ("GET", f"{_D}/me"): SIGNED_IN,
    ("GET", f"{_D}/team"): ADMIN,
    ("POST", f"{_D}/team"): ADMIN,
    ("PATCH", f"{_D}/team/{{staff_id}}"): ADMIN,
    ("POST", f"{_D}/team/{{staff_id}}/reset-google"): ADMIN,
    # Leads
    ("GET", f"{_D}/snapshot"): OFFICES,
    ("GET", f"{_D}/lead-list"): OFFICES,
    ("GET", f"{_D}/lead-board"): OFFICES,
    ("GET", f"{_D}/stride-patients/{{stride_id}}"): OFFICES,
    ("GET", f"{_D}/clinics"): OFFICES,
    ("POST", f"{_D}/leads"): OFFICES,
    ("GET", f"{_D}/leads/{{lead_id}}"): OFFICES,
    ("DELETE", f"{_D}/leads/{{lead_id}}"): ADMIN,
    ("POST", f"{_D}/leads/{{lead_id}}/cadence"): OFFICES,
    # Turning Do Not Contact off is an admin's decision: checked in the route.
    ("POST", f"{_D}/leads/{{lead_id}}/contact-rules"): OFFICES,
    ("POST", f"{_D}/leads/{{lead_id}}/stage"): OFFICES,
    ("POST", f"{_D}/leads/{{lead_id}}/sms"): OFFICES,
    ("PATCH", f"{_D}/leads/{{lead_id}}/outreach-events/{{event_id}}"): OFFICES,
    ("GET", f"{_D}/review/{{lead_id}}"): OFFICES,
    ("POST", f"{_D}/review/{{lead_id}}/resolve"): OFFICES,
    # Calendar
    ("GET", f"{_D}/appointment-calendar"): OFFICES,
    ("GET", f"{_D}/appointment-approvals"): OFFICES,
    ("GET", f"{_D}/appointment-slots"): OFFICES,
    ("POST", f"{_D}/appointments"): OFFICES,
    # Assistant and the SMS agent's test chat
    ("POST", f"{_D}/assistant"): OFFICES,
    ("POST", f"{_D}/assistant/stream"): OFFICES,
    ("GET", f"{_D}/sms-agent-test/options"): OFFICES,
    ("POST", f"{_D}/sms-agent-test/reply"): OFFICES,
    ("GET", f"{_D}/sms-agent-test/live/leads"): OFFICES,
    ("GET", f"{_D}/sms-agent-test/live/leads/{{lead_id}}/chat"): OFFICES,
    ("POST", f"{_D}/sms-agent-test/live/leads/{{lead_id}}/texts"): OFFICES,
    # Feeds that mix every office's patients
    ("GET", f"{_D}/stride-sync"): EVERYTHING,
    ("GET", f"{_D}/keap-sync"): EVERYTHING,
    ("GET", f"{_D}/blocked-numbers"): ADMIN,
    ("POST", f"{_D}/blocked-numbers/unblock"): ADMIN,
    ("GET", "/api/v1/keap/oauth/start"): ADMIN,
    # Clinic-wide outreach settings: everyone reads them, admins change them
    ("GET", f"{_D}/cadence-versions"): SIGNED_IN,
    ("POST", f"{_D}/cadence-versions"): ADMIN,
    ("PUT", f"{_D}/cadence-versions/{{version_id}}"): ADMIN,
    ("PATCH", f"{_D}/cadence-versions/{{version_id}}/name"): ADMIN,
    ("DELETE", f"{_D}/cadence-versions/{{version_id}}"): ADMIN,
    ("DELETE", f"{_D}/cadence-versions/{{version_id}}/permanent"): ADMIN,
    ("POST", f"{_D}/cadence-versions/{{version_id}}/activate"): ADMIN,
    ("PATCH", f"{_D}/cadence-steps/{{step_id}}"): ADMIN,
    ("POST", f"{_D}/message-templates"): ADMIN,
    ("PATCH", f"{_D}/message-templates/{{template_id}}"): ADMIN,
    ("DELETE", f"{_D}/message-templates/{{template_id}}"): ADMIN,
}
