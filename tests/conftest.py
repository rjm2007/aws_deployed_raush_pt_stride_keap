import pytest
from dashboard_people import KNOWN

from rpt_agent import security
from rpt_agent.services import appointment_views


@pytest.fixture(autouse=True)
def _fresh_table_check():
    # appointment_views remembers which optional tables exist; each test's fake database
    # answers that question its own way.
    appointment_views._TABLES.clear()
    yield
    appointment_views._TABLES.clear()


@pytest.fixture(autouse=True)
def _test_people(monkeypatch):
    """dashboard_people.signed_in() people are known without a database; everyone else is looked up
    for real."""
    real = security.load_staff_actor
    monkeypatch.setattr(security, "load_staff_actor", lambda staff_id, version: (
        KNOWN[staff_id] if staff_id in KNOWN and version == 1 else real(staff_id, version)))
