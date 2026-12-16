"""
Phase 5 tests. They all run against FakeSchedulerOrchestrator — the Guard
is still deterministic (regex + rules), so these tests need no LLM and no
GCP credentials.
"""

from fastapi.testclient import TestClient

from src.app.config import get_settings
from src.app.main import app
from src.guards.guard_model import FakeGuard
from src.guards.redaction import FakeRedactor
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter, ingest_document, promote_version
from src.booking.consent import InMemoryConsentGate
from src.booking.scheduling import FakeBookingWriter
from src.guards.post_guard import FakePostGuard
from src.agents.scheduler_agent import FakeSchedulerOrchestrator

client = TestClient(app)


def _make_orchestrator_with_seeded_faq(consent_gate: InMemoryConsentGate | None = None):
    writer = InMemoryPracticeBrainWriter()
    embedder = FakeEmbedder()
    ingest_document(
        practice_id="practice-1",
        version_id="v1",
        source_uri="gs://bucket/approved/hours.txt",
        document_text="Our office is open Monday through Friday, 8am to 5pm.",
        embedder=embedder,
        writer=writer,
    )
    promote_version("practice-1", "v1", writer)
    redactor = FakeRedactor()
    orchestrator = FakeSchedulerOrchestrator(
        redactor=redactor,
        guard=FakeGuard(),
        embedder=embedder,
        writer=writer,
        booking_writer=FakeBookingWriter(),
        consent_gate=consent_gate or InMemoryConsentGate(),
        post_guard=FakePostGuard(redactor),
    )
    return orchestrator


def test_emergency_short_circuits_before_any_rag_lookup():
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "my face is puffy and I feel hot")
    assert result.route == "emergency"
    assert result.sources == []
    assert "connecting you" in result.response_text.lower()


def test_faq_route_returns_grounded_answer_with_source():
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "what are your office hours?")
    assert result.route == "faq"
    assert result.sources == ["gs://bucket/approved/hours.txt"]
    assert "8am to 5pm" in result.response_text


class _CallState:
    """Stands in for the call session: carries the booking dialog between turns."""

    booking_dialog = None


def _book(orchestrator, phone="+15551234567"):
    """The four turns of a booking call for the demo patient (ADR-038)."""
    state = _CallState()
    results = [
        orchestrator.handle_turn("demo-practice", text, caller_phone_number=phone, call_state=state)
        for text in ("I need to book an appointment for a cleaning", "Ana Lopez", "03/14/1990", "the first one")
    ]
    return results, state


def test_booking_starts_by_asking_who_is_calling():
    orchestrator = _make_orchestrator_with_seeded_faq()
    state = _CallState()
    result = orchestrator.handle_turn(
        "demo-practice", "I need to book an appointment for a cleaning", caller_phone_number="+15551234567",
        call_state=state,
    )
    assert result.route == "booking" and result.booking_step == "ask_name"
    assert result.booking_confirmation_id is None
    assert state.booking_dialog is not None  # the dialog waits for the next turn


def test_booking_without_consent_books_but_does_not_text():
    results, state = _book(_make_orchestrator_with_seeded_faq())
    final = results[-1]
    assert final.route == "booking" and final.booking_step == "booked"
    assert final.booking_confirmation_id is not None
    assert final.sms_sent is False
    assert "don't have permission" in final.response_text
    assert state.booking_dialog is None  # done: the call is free for the next request


def test_booking_with_consent_books_and_texts():
    consent_gate = InMemoryConsentGate()
    consent_gate.grant("+15551234567", "informational", "2026-12-01T00:00:00Z")
    final = _book(_make_orchestrator_with_seeded_faq(consent_gate=consent_gate))[0][-1]
    assert final.route == "booking"
    assert final.sms_sent is True
    # No SMS provider is connected: the caller is told the truth.
    assert final.sms_delivery == "simulated"
    assert "you won't receive one" in final.response_text
    assert "texted you" not in final.response_text


def test_provider_delivery_wording_is_ready_for_a_real_integration(monkeypatch):
    import src.booking.policy as policy

    monkeypatch.setattr(policy, "SMS_DELIVERY", "provider")
    assert "texted you a confirmation" in policy.sms_sentence(sms_sent=True)


def test_booking_retry_with_same_idempotency_key_does_not_duplicate():
    writer = FakeBookingWriter()
    first = writer.book_appointment(
        practice_id="practice-1",
        patient_name="Jane Doe",
        provider="Dr. Smith",
        start_time="2026-12-15T09:00:00Z",
        duration_minutes=30,
        idempotency_key="call-abc-123",
    )
    second = writer.book_appointment(
        practice_id="practice-1",
        patient_name="Jane Doe",
        provider="Dr. Smith",
        start_time="2026-12-15T09:00:00Z",
        duration_minutes=30,
        idempotency_key="call-abc-123",
    )
    assert first.confirmation_id == second.confirmation_id
    assert first.was_duplicate_request is False
    assert second.was_duplicate_request is True


def test_redaction_runs_before_guard_classification():
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "my ssn is 123-45-6789, what are your hours?")
    assert "123-45-6789" not in result.redacted_text


def test_turn_endpoint_roundtrip(monkeypatch):
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    get_settings.cache_clear()

    client.post(
        "/rag/ingest",
        json={
            "practice_id": "practice-endpoint",
            "version_id": "v1",
            "source_uri": "gs://bucket/approved/insurance.txt",
            "document_text": "We accept Delta Dental and Cigna insurance plans.",
        },
    )
    client.post("/rag/promote", json={"practice_id": "practice-endpoint", "version_id": "v1"})

    response = client.post(
        "/agents/turn",
        json={"practice_id": "practice-endpoint", "caller_text": "which insurance do you take?"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["route"] == "faq"
    assert body["orchestrator_backend"] == "FakeSchedulerOrchestrator"
    assert "Delta Dental" in body["response_text"]


# --- Booking actions: cancel / reschedule must never create an appointment ---


def test_cancel_request_does_not_book_and_hands_off_to_staff():
    booking_writer = FakeBookingWriter()
    redactor = FakeRedactor()
    orchestrator = FakeSchedulerOrchestrator(
        redactor=redactor,
        guard=FakeGuard(),
        embedder=FakeEmbedder(),
        writer=InMemoryPracticeBrainWriter(),
        booking_writer=booking_writer,
        consent_gate=InMemoryConsentGate(),
        post_guard=FakePostGuard(redactor),
    )
    result = orchestrator.handle_turn(
        "practice-1", "I want to cancel my appointment", caller_phone_number="+15551234567"
    )
    assert result.route == "booking"
    assert result.booking_confirmation_id is None
    assert result.sms_sent is False
    assert "booked" not in result.response_text.lower()
    assert "staff" in result.response_text.lower()
    assert result.intent == "cancel" and result.booking_step == "handoff_cancel"
    assert booking_writer._by_key == {}


def test_reschedule_request_does_not_book():
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "Can I reschedule my cleaning to next week?")
    assert result.route == "booking"
    assert result.booking_confirmation_id is None
    assert result.intent == "reschedule" and result.booking_step == "handoff_reschedule"


def test_classify_booking_action_variants():
    from src.agents.scheduler_agent import classify_booking_action

    assert classify_booking_action("I need to cancel my appointment") == "cancel"
    assert classify_booking_action("I can't make it to my appointment tomorrow") == "cancel"
    assert classify_booking_action("please call off my visit on friday") == "cancel"
    assert classify_booking_action("I'd like to move my appointment to Monday") == "reschedule"
    assert classify_booking_action("can we push back my cleaning?") == "reschedule"
    assert classify_booking_action("I need to book an appointment for a cleaning") == "book"
    # When both appear, cancel wins: never book on an ambiguous request.
    assert classify_booking_action("cancel it, or reschedule if you can") == "cancel"
