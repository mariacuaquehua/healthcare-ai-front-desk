"""
Phase 8 tests (real PMS integration). They never touch the network: they
use httpx.MockTransport to check that the request OpenDentalBookingWriter
would build is correct (auth header, URL, payload) without depending on a
real Open Dental account.
"""

import json

import httpx
import pytest

from src.app.config import get_settings
from src.booking.opendental import OpenDentalBookingWriter
from src.booking.scheduling import get_booking_writer, FakeBookingWriter, LedgeredBookingWriter


def _patched_writer(monkeypatch, handler):
    """Builds an OpenDentalBookingWriter whose httpx.Client uses a
    MockTransport — no request ever reaches the network."""
    writer = OpenDentalBookingWriter(
        developer_key="dev-key-123", customer_key="cust-key-456", base_url="https://api.opendental.com/fhir/v2"
    )

    original_client = httpx.Client

    def _mock_client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", _mock_client)
    return writer


def test_sends_correct_odfhir_authorization_header(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth_header"] = request.headers.get("authorization")
        captured["url"] = str(request.url)
        return httpx.Response(200, json={"AptNum": 42})

    writer = _patched_writer(monkeypatch, handler)
    writer.book_appointment(
        practice_id="op-1",
        patient_name="Jane Doe",
        provider="prov-1",
        start_time="2026-12-15T09:00:00",
        duration_minutes=30,
        idempotency_key="call-1",
    )

    assert captured["auth_header"] == "ODFHIR dev-key-123/cust-key-456"
    assert captured["url"].endswith("/appointments")


def test_posts_provider_and_datetime_fields(monkeypatch):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"AptNum": 7})

    writer = _patched_writer(monkeypatch, handler)
    writer.book_appointment(
        practice_id="op-1",
        patient_name="Jane Doe",
        provider="prov-1",
        start_time="2026-12-15T09:00:00",
        duration_minutes=30,
        idempotency_key="call-2",
    )

    assert captured["body"]["ProvNum"] == "prov-1"
    assert captured["body"]["AptDateTime"] == "2026-12-15T09:00:00"
    assert captured["body"]["Op"] == "op-1"


def test_retry_with_same_idempotency_key_does_not_hit_network_again(monkeypatch):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json={"AptNum": 99})

    writer = _patched_writer(monkeypatch, handler)
    first = writer.book_appointment(
        practice_id="op-1",
        patient_name="Jane Doe",
        provider="prov-1",
        start_time="2026-12-15T09:00:00",
        duration_minutes=30,
        idempotency_key="call-3",
    )
    second = writer.book_appointment(
        practice_id="op-1",
        patient_name="Jane Doe",
        provider="prov-1",
        start_time="2026-12-15T09:00:00",
        duration_minutes=30,
        idempotency_key="call-3",
    )

    assert call_count["n"] == 1
    assert second.was_duplicate_request is True
    assert first.confirmation_id == second.confirmation_id


def test_raises_on_http_error(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "Invalid Credentials"})

    writer = _patched_writer(monkeypatch, handler)
    with pytest.raises(httpx.HTTPStatusError):
        writer.book_appointment(
            practice_id="op-1",
            patient_name="Jane Doe",
            provider="prov-1",
            start_time="2026-12-15T09:00:00",
            duration_minutes=30,
            idempotency_key="call-4",
        )


def test_get_booking_writer_uses_fake_without_open_dental_credentials(monkeypatch):
    monkeypatch.delenv("OPEN_DENTAL_DEVELOPER_KEY", raising=False)
    monkeypatch.delenv("OPEN_DENTAL_CUSTOMER_KEY", raising=False)
    monkeypatch.delenv("OPEN_DENTAL_BASE_URL", raising=False)
    get_settings.cache_clear()

    writer = get_booking_writer(get_settings())
    # INC-104: every writer is wrapped by the persistent idempotency ledger.
    assert isinstance(writer, LedgeredBookingWriter)
    assert isinstance(writer.inner, FakeBookingWriter)


def test_get_booking_writer_uses_real_with_open_dental_credentials(monkeypatch):
    monkeypatch.setenv("OPEN_DENTAL_DEVELOPER_KEY", "dev-key")
    monkeypatch.setenv("OPEN_DENTAL_CUSTOMER_KEY", "cust-key")
    monkeypatch.setenv("OPEN_DENTAL_BASE_URL", "https://api.opendental.com/fhir/v2")
    get_settings.cache_clear()

    writer = get_booking_writer(get_settings())
    assert isinstance(writer, LedgeredBookingWriter)
    assert isinstance(writer.inner, OpenDentalBookingWriter)

    monkeypatch.delenv("OPEN_DENTAL_DEVELOPER_KEY", raising=False)
    monkeypatch.delenv("OPEN_DENTAL_CUSTOMER_KEY", raising=False)
    monkeypatch.delenv("OPEN_DENTAL_BASE_URL", raising=False)
    get_settings.cache_clear()
