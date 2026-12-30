"""
Phase 3 tests. They run entirely against `FakeGuard` — no GCP
credentials, network, or google-genai package required (its import lives
inside `VertexAIGuard.__init__`, never at module level).
"""

import pytest
from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.guards.guard_model import FakeGuard, get_guard

client = TestClient(app)


def test_fake_guard_flags_emergency_despite_uncertainty():
    """The rules flag an emergency even if the caller sounds unsure."""
    # INC-2: an uncertain description must escalate, never reassure.
    decision = FakeGuard().classify("I think my jaw might be swelling, not totally sure")
    assert decision.emergency is True
    assert decision.route == "booking"


@pytest.mark.parametrize(
    "text",
    [
        "my tooth got knocked out",
        "I knocked my front teeth out",
        "he knocked out two teeth",
        "I have a knocked-out tooth",
        "I cannot breathe",
        "I can’t breathe",
        "I can't even breathe",
        "I can barely breathe",
        "I can hardly swallow",
        "I'm having trouble breathing",
        "it is hard to swallow",
        "shortness of breath",
        "my gum won't stop bleeding",
        "the bleeding does not stop",
        "I can't stop the bleeding",
    ],
)
def test_the_rules_know_how_callers_say_an_emergency(text):
    """Common ways to say it are escalated without any model."""
    assert FakeGuard().classify(text).emergency is True


@pytest.mark.parametrize(
    "text",
    [
        "What are your office hours?",
        "I'd like to book a cleaning",
        "I can't make it on Friday",
        "I can't stop by today",
        "Do you clean teeth on Saturday?",
        "I need a filling in my back tooth",
        "I'm out of town, can we move it?",
        "The first one",
        "Do you treat bad breath?",
        "My name is Ana Lopez, born March 14, 1990",
    ],
)
def test_ordinary_requests_are_not_emergencies(text):
    """The wider rules do not send everyday calls to the clinic."""
    assert FakeGuard().classify(text).emergency is False


def test_fake_guard_routes_booking_intent():
    """The rules send a booking request to booking."""
    decision = FakeGuard().classify("I'd like to reschedule my cleaning for next week")
    assert decision.emergency is False
    assert decision.route == "booking"


def test_fake_guard_routes_faq_intent():
    """The rules send a general question to FAQ."""
    decision = FakeGuard().classify("What are your hours on Saturday?")
    assert decision.emergency is False
    assert decision.route == "faq"


def test_get_guard_falls_back_to_fake_without_project_id(monkeypatch):
    """Without a GCP project, the rule-based guard is used."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    guard = get_guard(get_settings())
    assert isinstance(guard, FakeGuard)


def test_classify_endpoint_chains_redactor_then_guard(monkeypatch):
    """The endpoint redacts the text before classifying it."""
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
