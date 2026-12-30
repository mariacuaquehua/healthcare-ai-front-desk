"""
Phase 2 tests (ADR-008). They run entirely against `FakeRedactor` — no
GCP credentials, network, or google-cloud-dlp package required (its
import lives inside `CloudDLPRedactor.__init__`, never at module level).
"""

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.guards.redaction import FakeRedactor, get_redactor

client = TestClient(app)


def test_fake_redactor_masks_ssn():
    """The offline redactor hides an SSN."""
    redactor = FakeRedactor()
    out = redactor.redact("The patient's SSN is 123-45-6789, please confirm.")
    assert "123-45-6789" not in out
    assert "[US_SOCIAL_SECURITY_NUMBER]" in out


def test_fake_redactor_masks_email_and_phone():
    """The offline redactor hides email addresses and phone numbers."""
    redactor = FakeRedactor()
    out = redactor.redact("Contact: jane.doe@example.com or (555) 123-4567.")
    assert "jane.doe@example.com" not in out
    assert "[EMAIL_ADDRESS]" in out
    assert "[PHONE_NUMBER]" in out


def test_fake_redactor_leaves_clean_text_untouched():
    """Text without personal data is not changed."""
    redactor = FakeRedactor()
    text = "I would like to book a dental cleaning for next week."
    assert redactor.redact(text) == text


def test_contains_sensitive_data_flags_hits_only():
    """Only text with personal data is flagged as sensitive."""
    redactor = FakeRedactor()
    assert redactor.contains_sensitive_data("my DOB is 04/12/1990") is True
    assert redactor.contains_sensitive_data("i want to book an appointment") is False


def test_get_redactor_falls_back_to_fake_without_full_gcp_config(monkeypatch):
    """Without the full DLP settings, the offline redactor is used."""
    # Without GCP_PROJECT_ID (or without both DLP templates),
    # get_redactor() must never try to build the real client: that way
    # no test or local startup accidentally triggers a call that costs
    # money.
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    monkeypatch.delenv("DLP_INSPECT_TEMPLATE", raising=False)
    monkeypatch.delenv("DLP_DEIDENTIFY_TEMPLATE", raising=False)
    get_settings.cache_clear()

    redactor = get_redactor(get_settings())
    assert isinstance(redactor, FakeRedactor)


def test_redact_endpoint_uses_fake_backend_by_default(monkeypatch):
    """The redact endpoint uses the offline redactor by default."""
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    response = client.post("/guards/redact", json={"text": "SSN: 123-45-6789"})
    assert response.status_code == 200
    body = response.json()
    assert body["backend"] == "FakeRedactor"
    assert "123-45-6789" not in body["redacted_text"]
