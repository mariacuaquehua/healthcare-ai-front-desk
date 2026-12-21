"""KNOWN_GAPS §16: latency work — the Guard and the intent agent in
parallel, no Post-Guard model judge on fixed template text, and per-step
timings in turn_telemetry."""

import logging
import threading
import time

from fastapi.testclient import TestClient

from src.agents.intent_router import TurnIntent
from src.agents.scheduler_agent import FakeSchedulerOrchestrator
from src.app.main import app
from src.booking.consent import InMemoryConsentGate
from src.booking.scheduling import FakeBookingWriter
from src.guards.guard_model import FakeGuard, GuardDecision
from src.guards.post_guard import FakePostGuard
from src.guards.redaction import FakeRedactor
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter


class _CallState:
    booking_dialog = None


class _ModelRouter:
    """Looks like GeminiIntentRouter: has try_model (no Guard needed) and a
    rules fallback that does need the Guard's decision."""

    def __init__(self, try_model, fallback_intent=None):
        self._try_model = try_model
        self.fallback_calls = []
        self._fallback_intent = fallback_intent

    def try_model(self, redacted_text, context):
        return self._try_model(redacted_text, context)

    def fallback_route(self, redacted_text, guard, context):
        self.fallback_calls.append(guard)
        return self._fallback_intent

    def route(self, redacted_text, guard, context):
        return self.try_model(redacted_text, context) or self.fallback_route(redacted_text, guard, context)


class _RecordingPostGuard(FakePostGuard):
    def __init__(self, redactor):
        super().__init__(redactor)
        self.model_written = []

    def review(self, response_text, *, channel="voice", is_first_turn=False, model_written=True):
        self.model_written.append(model_written)
        return super().review(response_text, channel=channel, is_first_turn=is_first_turn)


def _orchestrator(router=None, guard=None, post_guard=None):
    redactor = FakeRedactor()
    return FakeSchedulerOrchestrator(
        redactor, guard or FakeGuard(), FakeEmbedder(), InMemoryPracticeBrainWriter(), FakeBookingWriter(),
        InMemoryConsentGate(), post_guard or FakePostGuard(redactor), intent_router=router,
    )


def test_the_guard_and_the_intent_agent_run_at_the_same_time():
    guard_started, intent_started = threading.Event(), threading.Event()
    overlap = {}

    class _WaitingGuard(FakeGuard):
        def classify(self, text):
            guard_started.set()
            overlap["guard_saw_intent"] = intent_started.wait(2)
            return super().classify(text)

    def try_model(text, context):
        intent_started.set()
        overlap["intent_saw_guard"] = guard_started.wait(2)
        return TurnIntent(intent="book", appointment_reason="cleaning", decided_by="m")

    result = _orchestrator(_ModelRouter(try_model), _WaitingGuard()).handle_turn(
        "demo-practice", "I'd like to book a cleaning", call_state=_CallState()
    )
    assert overlap == {"guard_saw_intent": True, "intent_saw_guard": True}
    assert result.intent == "book" and result.booking_step == "ask_name"


def test_an_emergency_never_waits_for_the_intent_agent():
    release = threading.Event()

    class _EmergencyGuard(FakeGuard):
        def classify(self, text):
            return GuardDecision(route="emergency", emergency=True, reason="test")

    def slow_try_model(text, context):
        release.wait(5)
        return TurnIntent(intent="book", decided_by="m")

    start = time.perf_counter()
    result = _orchestrator(_ModelRouter(slow_try_model), _EmergencyGuard()).handle_turn(
        "demo-practice", "my face is swelling and I can't breathe", call_state=_CallState()
    )
    elapsed = time.perf_counter() - start
    release.set()
    assert result.route == "emergency" and result.intent is None
    assert elapsed < 1.0


def test_when_every_model_fails_the_rules_get_the_guards_decision():
    router = _ModelRouter(lambda text, context: None, TurnIntent(intent="faq", decided_by="rules"))
    result = _orchestrator(router).handle_turn("demo-practice", "what are your hours?", call_state=_CallState())
    assert result.intent_decided_by == "rules"
    assert router.fallback_calls and router.fallback_calls[0].emergency is False


def test_only_a_model_composed_answer_goes_to_the_post_guard_judge():
    redactor = FakeRedactor()
    post_guard = _RecordingPostGuard(redactor)
    orchestrator = _orchestrator(post_guard=post_guard)
    state = _CallState()
    for text in ("I'd like to book a cleaning", "Ana Lopez", "March 14, 1990"):
        orchestrator.handle_turn("demo-practice", text, call_state=state)
    orchestrator.handle_turn("demo-practice", "my tooth is bleeding a lot and swelling", call_state=_CallState())
    # Dialog questions, the offer and the emergency text are templates.
    assert post_guard.model_written == [False, False, False, False]


def test_turn_telemetry_reports_where_the_time_went(caplog):
    client = TestClient(app)
    with caplog.at_level(logging.INFO):
        response = client.post(
            "/agents/turn", json={"practice_id": "demo-practice", "caller_text": "I'd like to book a cleaning"}
        )
    assert response.status_code == 200
    telemetry = [r.fields for r in caplog.records if getattr(r, "fields", {}).get("event") == "turn_telemetry"]
    timings = telemetry[-1]["timings_ms"]
    assert {"redact", "guard", "intent", "booking", "post_guard"} <= set(timings)
    assert all(isinstance(value, float) and value >= 0 for value in timings.values())
