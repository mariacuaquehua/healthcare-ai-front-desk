"""
Phase 6 API-level tests: /consent/grant + /agents/turn with booking, no
real GCP.
"""

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.booking.consent import get_consent_gate

client = TestClient(app)


def test_get_consent_gate_falls_back_to_in_memory_without_project_id(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()
    from src.booking.consent import InMemoryConsentGate

    gate = get_consent_gate(get_settings())
    assert isinstance(gate, InMemoryConsentGate)


def test_consent_grant_then_booking_sends_sms(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    grant_response = client.post(
        "/consent/grant",
        json={"phone_number": "+15559876543", "consent_type": "informational", "granted_at": "2026-12-10T00:00:00Z"},
    )
    assert grant_response.status_code == 200
    assert grant_response.json()["granted"] is True

    turn_response = client.post(
        "/agents/turn",
        json={
            "practice_id": "practice-booking-test",
            "caller_text": "I'd like to book a cleaning next week",
            "caller_phone_number": "+15559876543",
        },
    )
    assert turn_response.status_code == 200
    body = turn_response.json()
    assert body["route"] == "booking"
    assert body["sms_sent"] is True
    assert body["sms_delivery"] == "simulated"  # consent passed; nothing reaches the phone
    assert body["booking_confirmation_id"] is not None


def test_booking_without_prior_consent_does_not_send_sms(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    turn_response = client.post(
        "/agents/turn",
        json={
            "practice_id": "practice-booking-test-2",
            "caller_text": "I'd like to book a cleaning next week",
            "caller_phone_number": "+15550000000",
        },
    )
    assert turn_response.status_code == 200
    body = turn_response.json()
    assert body["sms_sent"] is False
    assert body["sms_delivery"] is None
    assert body["booking_confirmation_id"] is not None
