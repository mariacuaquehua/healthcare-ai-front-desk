"""ADR-041: latency work — the Guard and the intent agent in
parallel, no Post-Guard model judge on fixed template text, and per-step
timings in turn_telemetry."""

import logging
import re
import threading
import time

import pytest
from fastapi.testclient import TestClient

from front_desk_agent.config import make_local_agent
from src.agents.intent_router import TurnIntent
from src.app.main import app
from src.booking.consent import InMemoryConsentGate
from src.booking.scheduling import FakeBookingWriter
from src.guards.guard_model import FakeGuard, GuardDecision
from src.guards.post_guard import FakePostGuard
from src.guards.redaction import FakeRedactor
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter
from tests.booking_helpers import DEMO_CODE, run_turn


class _CallState:
    """A call without turns yet."""


class _ModelRouter:
    """Looks like GeminiIntentRouter: has try_model (no Guard needed)
    and a rules fallback that does need the Guard's decision."""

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
        return self.try_model(redacted_text, context) or self.fallback_route(
            redacted_text, guard, context
        )


class _RecordingPostGuard(FakePostGuard):
    def __init__(self, redactor):
        super().__init__(redactor)
        self.model_written = []

    def review(self, response_text, *, channel="voice", is_first_turn=False, model_written=True):
        self.model_written.append(model_written)
        return super().review(response_text, channel=channel, is_first_turn=is_first_turn)


def _orchestrator(router=None, guard=None, post_guard=None):
    redactor = FakeRedactor()
    return make_local_agent(
        redactor,
        guard or FakeGuard(),
        FakeEmbedder(),
        InMemoryPracticeBrainWriter(),
        FakeBookingWriter(),
        InMemoryConsentGate(),
        post_guard or FakePostGuard(redactor),
        intent_router=router,
    )


def test_the_guard_and_the_intent_agent_run_at_the_same_time():
    """The guard and the intent agent run in parallel."""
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
    assert result.intent == "book" and result.booking_step == "ask_code"


def test_an_emergency_never_waits_for_the_intent_agent():
    """An emergency only the model finds is answered without waiting
    for the intent agent."""
    release = threading.Event()

    class _EmergencyGuard(FakeGuard):
        def classify(self, text):
            return GuardDecision(route="emergency", emergency=True, reason="test")

    def slow_try_model(text, context):
        release.wait(5)
        return TurnIntent(intent="book", decided_by="m")

    start = time.perf_counter()
    result = _orchestrator(_ModelRouter(slow_try_model), _EmergencyGuard()).handle_turn(
        "demo-practice", "something is very wrong with my mouth", call_state=_CallState()
    )
    elapsed = time.perf_counter() - start
    release.set()
    assert result.route == "emergency" and result.intent is None
    assert elapsed < 1.0


def test_when_every_model_fails_the_rules_get_the_guards_decision():
    """The fallback rules receive what the guard decided."""
    router = _ModelRouter(lambda text, context: None, TurnIntent(intent="faq", decided_by="rules"))
    result = _orchestrator(router).handle_turn(
        "demo-practice", "what are your hours?", call_state=_CallState()
    )
    assert result.intent_decided_by == "rules"
    assert router.fallback_calls and router.fallback_calls[0].emergency is False


def test_only_a_model_composed_answer_goes_to_the_post_guard_judge():
    """Fixed texts are never marked as written by a model."""
    redactor = FakeRedactor()
    post_guard = _RecordingPostGuard(redactor)
    orchestrator = _orchestrator(post_guard=post_guard)
    state = _CallState()
    for text in ("I'd like to book a cleaning", DEMO_CODE):
        run_turn(orchestrator, text, call_state=state)
    orchestrator.handle_turn(
        "demo-practice", "my tooth is bleeding a lot and swelling", call_state=_CallState()
    )
    # Dialog questions, the offer and the emergency text are templates.
    assert post_guard.model_written == [False] * 3


def test_turn_telemetry_reports_where_the_time_went(caplog):
    """Turn telemetry includes the time spent in each step."""
    client = TestClient(app)
    with caplog.at_level(logging.INFO):
        response = client.post(
            "/agents/turn",
            json={"practice_id": "demo-practice", "caller_text": "I'd like to book a cleaning"},
        )
    assert response.status_code == 200
    telemetry = [
        r.fields
        for r in caplog.records
        if getattr(r, "fields", {}).get("event") == "turn_telemetry"
    ]
    timings = telemetry[-1]["timings_ms"]
    assert {"redact", "guard", "intent", "booking", "post_guard"} <= set(timings)
    assert all(isinstance(value, float) and value >= 0 for value in timings.values())


class _IdentityRedactor(FakeRedactor):
    """Hides the test name, as Cloud DLP does."""

    def redact(self, text):
        for hidden, label in (
            ("Ana Lopez", "[PERSON_NAME]"),
            ("My face is swelling", "[PERSON_NAME]"),  # a mistake of the redactor
        ):
            text = text.replace(hidden, label)
        return super().redact(text)


class _CountingGuard(FakeGuard):
    def __init__(self):
        self.texts = []

    def classify(self, text):
        self.texts.append(text)
        return super().classify(text)


def _run_with_models(*turns):
    """Runs a call; returns the last result and what each model read."""
    guard, read = _CountingGuard(), []

    def try_model(text, context):
        read.append(text)
        return TurnIntent(
            intent="answer" if context.stage else "book",
            appointment_reason="cleaning",
            decided_by="m",
        )

    redactor = _IdentityRedactor()
    agent = make_local_agent(
        redactor,
        guard,
        FakeEmbedder(),
        InMemoryPracticeBrainWriter(),
        FakeBookingWriter(),
        InMemoryConsentGate(),
        FakePostGuard(redactor),
        intent_router=_ModelRouter(try_model),
    )
    state = _CallState()
    for text in turns:
        result = run_turn(agent, text, call_state=state)
    return result, guard.texts, read


def test_a_turn_with_only_the_code_calls_no_model():
    """Nothing is left to read, so the caller does not wait for a model
    (up to 19 s on GCP)."""
    result, guarded, read = _run_with_models("a cleaning", DEMO_CODE)
    assert result.booking_step == "offer" and result.intent_decided_by == "rules"
    assert guarded == read == ["a cleaning"]


@pytest.mark.parametrize("words", ["4071 8263 and my gum feels odd", "why? 40718263.", "help"])
def test_any_other_word_on_the_code_turn_is_still_read_by_the_guard(words):
    """One extra word is enough for the full safety check."""
    _, guarded, read = _run_with_models("a cleaning", words)
    assert len(guarded) == len(read) == 2
    assert guarded[-1] == re.sub(r"4071 ?8263", "[PATIENT_CODE]", words)


def test_an_emergency_hidden_by_mistake_is_still_escalated():
    """The rules read the original words, so a redactor's mistake cannot
    silence an emergency."""
    result, guarded, _ = _run_with_models("a cleaning", "My face is swelling")
    assert result.route == "emergency" and len(guarded) == 1
    assert result.redacted_text == "[PERSON_NAME]"


def test_a_hidden_name_outside_the_identity_steps_is_still_checked():
    """Only the answers to "who are you" skip the models."""
    _, guarded, _ = _run_with_models("Ana Lopez")
    assert guarded == ["[PERSON_NAME]"]
