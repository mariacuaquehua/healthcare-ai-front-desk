"""
Phase 5 tests. They all run against the LangGraph agent on local
services — the Guard is still deterministic (regex + rules), so these
tests need no LLM and no GCP credentials.
"""

from fastapi.testclient import TestClient

from front_desk_agent.config import make_local_agent
from src.agents.intent_router import classify_booking_action
from src.app.config import get_settings
from src.app.main import app
from src.booking import policy
from src.booking.consent import InMemoryConsentGate
from src.booking.scheduling import FakeBookingWriter
from src.guards.guard_model import FakeGuard
from src.guards.post_guard import FakePostGuard
from src.guards.redaction import FakeRedactor
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter, ingest_document, promote_version
from tests.booking_helpers import DEMO_CODE, dialog_of, run_turn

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
    orchestrator = make_local_agent(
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
    """An emergency is escalated without searching the content."""
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "my face is puffy and I feel hot")
    assert result.route == "emergency"
    assert result.sources == []
    assert "speak with a person right away" in result.response_text.lower()


def test_faq_route_returns_grounded_answer_with_source():
    """A question is answered from the content and cites its source."""
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "what are your office hours?")
    assert result.route == "faq"
    assert result.sources == ["gs://bucket/approved/hours.txt"]
    assert "8am to 5pm" in result.response_text


class _CallState:
    """Stands in for the call session: a call without turns yet."""


def _book(orchestrator, phone="+15551234567"):
    """The four turns of a booking call for the demo patient
    (ADR-038)."""
    state = _CallState()
    results = [
        run_turn(orchestrator, text, caller_phone_number=phone, call_state=state)
        for text in (
            "I need to book an appointment for a cleaning",
            DEMO_CODE,
            "the first one",
            "yes, please",
        )
    ]
    return results, dialog_of(orchestrator, state)


def test_booking_starts_by_asking_the_reason():
    """A booking begins by asking what the visit is for, if the caller
    did not say."""
    orchestrator = _make_orchestrator_with_seeded_faq()
    state = _CallState()
    result = orchestrator.handle_turn(
        "demo-practice",
        "I need to book an appointment",
        caller_phone_number="+15551234567",
        call_state=state,
    )
    assert result.route == "booking" and result.booking_step == "ask_reason"
    assert result.booking_confirmation_id is None
    assert dialog_of(orchestrator, state) is not None  # the dialog waits for the next turn


def test_booking_without_consent_books_but_does_not_text():
    """Without SMS consent the visit is booked and no text is sent."""
    results, dialog = _book(_make_orchestrator_with_seeded_faq())
    final = results[-1]
    assert final.route == "booking" and final.booking_step == "booked"
    assert final.booking_confirmation_id is not None
    assert final.sms_sent is False
    assert "text" not in final.response_text.lower()
    assert dialog.stage == "wrap_up"  # booked, waiting for "anything else?"


def test_booking_with_consent_books_and_texts():
    """With SMS consent the visit is booked and a text is sent."""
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
    """With a real SMS provider, the caller is told a text was sent."""
    monkeypatch.setattr(policy, "SMS_DELIVERY", "provider")
    assert "texted you a confirmation" in policy.sms_sentence()


def test_booking_retry_with_same_idempotency_key_does_not_duplicate():
    """A retry returns the same confirmation, marked as a duplicate."""
    writer = FakeBookingWriter()
    first = writer.book_appointment(
        practice_id="practice-1",
        patient_id="id-1",
        patient_name="Jane Doe",
        provider="Dr. Smith",
        start_time="2026-12-15T09:00:00Z",
        duration_minutes=30,
        idempotency_key="call-abc-123",
    )
    second = writer.book_appointment(
        practice_id="practice-1",
        patient_id="id-1",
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
    """The guard only sees text that was already redacted."""
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "my ssn is 123-45-6789, what are your hours?")
    assert "123-45-6789" not in result.redacted_text


def test_turn_endpoint_roundtrip(monkeypatch):
    """A question to the turn endpoint is answered from the content."""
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
    assert body["orchestrator_backend"] == "LangGraph"
    assert "Delta Dental" in body["response_text"]


# --- Booking actions: cancel / reschedule must never create an
# appointment ---


def test_cancel_request_does_not_book_and_hands_off_to_staff():
    """A cancel request goes to staff and books nothing."""
    booking_writer = FakeBookingWriter()
    redactor = FakeRedactor()
    orchestrator = make_local_agent(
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
    """A reschedule request books nothing."""
    orchestrator = _make_orchestrator_with_seeded_faq()
    result = orchestrator.handle_turn("practice-1", "Can I reschedule my cleaning to next week?")
    assert result.route == "booking"
    assert result.booking_confirmation_id is None
    assert result.intent == "reschedule" and result.booking_step == "handoff_reschedule"


def test_classify_booking_action_variants():
    """Book, cancel and reschedule are told apart; cancel wins a tie."""
    assert classify_booking_action("I need to cancel my appointment") == "cancel"
    assert classify_booking_action("I can't make it to my appointment tomorrow") == "cancel"
    assert classify_booking_action("please call off my visit on friday") == "cancel"
    assert classify_booking_action("I'd like to move my appointment to Monday") == "reschedule"
    assert classify_booking_action("can we push back my cleaning?") == "reschedule"
    assert classify_booking_action("I need to book an appointment for a cleaning") == "book"
    # When both appear, cancel wins: never book on an ambiguous request.
    assert classify_booking_action("cancel it, or reschedule if you can") == "cancel"
