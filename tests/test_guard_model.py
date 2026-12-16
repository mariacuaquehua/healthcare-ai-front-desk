"""
Phase 3 tests. They run entirely against `FakeGuard` — no GCP credentials,
network, or google-genai package required (its import lives inside
`VertexAIGuard.__init__`, never at module level).
"""

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.guards.guard_model import FakeGuard, get_guard

client = TestClient(app)


def test_fake_guard_flags_emergency_despite_uncertainty():
    # INC-117: an uncertain description must escalate, never reassure.
    decision = FakeGuard().classify("I think my jaw might be swelling, not totally sure")
    assert decision.emergency is True
    assert decision.route == "booking"


def test_fake_guard_routes_booking_intent():
    decision = FakeGuard().classify("I'd like to reschedule my cleaning for next week")
    assert decision.emergency is False
    assert decision.route == "booking"


def test_fake_guard_routes_faq_intent():
    decision = FakeGuard().classify("What are your hours on Saturday?")
    assert decision.emergency is False
    assert decision.route == "faq"


def test_get_guard_falls_back_to_fake_without_project_id(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    guard = get_guard(get_settings())
    assert isinstance(guard, FakeGuard)


def test_classify_endpoint_chains_redactor_then_guard(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    response = client.post(
        "/guards/classify",
        json={"text": "My SSN is 123-45-6789 and I need to book a cleaning"},
    )
    assert response.status_code == 200
    body = response.json()
    assert "123-45-6789" not in body["redacted_text"]
    assert body["redactor_backend"] == "FakeRedactor"
    assert body["guard_backend"] == "FakeGuard"
    assert body["route"] == "booking"
    assert body["emergency"] is False
