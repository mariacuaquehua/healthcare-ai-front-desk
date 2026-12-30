"""
Phase 6 API-level tests: /consent/grant + /agents/turn with booking, no
real GCP.
"""

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.booking.consent import InMemoryConsentGate, get_consent_gate
from tests.booking_helpers import book_through_dialog

client = TestClient(app)


def test_get_consent_gate_falls_back_to_in_memory_without_project_id(monkeypatch):
    """Without a GCP project, consent is kept in memory."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()
    gate = get_consent_gate(get_settings())
    assert isinstance(gate, InMemoryConsentGate)


def test_consent_grant_then_booking_sends_sms(monkeypatch):
    """Granting consent first makes the booking send its SMS."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    grant_response = client.post(
        "/consent/grant",
        json={
            "phone_number": "+15559876543",
            "consent_type": "informational",
            "granted_at": "2026-12-10T00:00:00Z",
        },
    )
    assert grant_response.status_code == 200
    assert grant_response.json()["granted"] is True

    body = book_through_dialog(client, call_id="CA-consent-sms-1", phone="+15559876543")[-1]
    assert body["route"] == "booking"
    assert body["sms_sent"] is True
    assert body["sms_delivery"] == "simulated"  # consent passed; nothing reaches the phone
    assert body["booking_confirmation_id"] is not None


def test_booking_without_prior_consent_does_not_send_sms(monkeypatch):
    """Without consent the booking sends no SMS."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    body = book_through_dialog(client, call_id="CA-no-consent-1", phone="+15550000000")[-1]
    assert body["sms_sent"] is False
    assert body["sms_delivery"] is None
    assert body["booking_confirmation_id"] is not None
