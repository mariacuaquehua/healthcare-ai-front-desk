"""ADR-051: the booking uses whatever the caller says, in any order, and
asks only for what is missing. The intent agent is played by a script;
the real one is only verifiable on GCP."""

import logging
import re
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver

from front_desk_agent import agent as agent_module
from front_desk_agent.agent import FrontDeskAgent
from front_desk_agent.config import make_services
from front_desk_agent.utils.state import TurnContext
from src.agents.intent_router import TurnIntent
from src.booking.consent import InMemoryConsentGate
from src.booking.interpreter import SlotInterpretation
from src.booking.scheduling import FakeBookingWriter
from src.guards.guard_model import FakeGuard
from src.guards.post_guard import FakePostGuard
from src.guards.redaction import FakeRedactor
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter
from tests.booking_helpers import DEMO_CODE, dialog_of, run_turn, without_random_ids

FIRST = SlotInterpretation(action="choose", index=0)


class _Redactor(FakeRedactor):
    """Hides the test name, as Cloud DLP does. The dates are left to the
    app."""

    def redact(self, text):
        """Replace the name with its label."""
        return super().redact(text.replace("Ana Lopez", "[PERSON_NAME]"))


class _CallState:
    """A call without turns yet."""


class _Saver(InMemorySaver):
    """Keeps a copy of everything that was stored."""

    def __init__(self):
        super().__init__()
        self.stored = []

    def put(self, config, checkpoint, metadata, new_versions):
        self.stored.append(repr(checkpoint["channel_values"]))
        return super().put(config, checkpoint, metadata, new_versions)

    def put_writes(self, config, writes, task_id, task_path=""):
        self.stored.append(repr(writes))
        return super().put_writes(config, writes, task_id, task_path)


class _Call:
    """One call whose intents are given by the test, turn by turn."""

    def __init__(self):
        self.state, self.saver, self.read = _CallState(), _Saver(), []
        self.writer = FakeBookingWriter()
        self._next = None
        redactor = _Redactor()
        self._agent = FrontDeskAgent(
            make_services(
                redactor,
                FakeGuard(),
                FakeEmbedder(),
                InMemoryPracticeBrainWriter(),
                self.writer,
                InMemoryConsentGate(),
                FakePostGuard(redactor),
                intent_router=self,
            ),
            self.saver,
        )

    def route(self, redacted_text, guard, context):
        """Stand in for the intent agent."""
        self.read.append(redacted_text)
        return self._next

    def say(self, text, intent="answer", reason="general", **said):
        """Run one turn; `said` holds the other TurnIntent fields."""
        self._next = TurnIntent(intent=intent, appointment_reason=reason, **said)
        return run_turn(self._agent, text, call_state=self.state)

    @property
    def dialog(self):
        """The booking in progress."""
        return dialog_of(self._agent, self.state)


@pytest.mark.parametrize(
    ("turns", "steps"),
    [
        ([("a cleaning", "cleaning"), (DEMO_CODE, "general")], ["ask_code", "offer"]),
        (
            [("a visit", "general"), ("a cleaning", "cleaning"), (DEMO_CODE, "general")],
            ["ask_reason", "ask_code", "offer"],
        ),
        (
            [("a visit", "general"), (DEMO_CODE, "general")],
            ["ask_reason", "offer"],
        ),
    ],
)
def test_only_what_is_missing_is_asked(turns, steps, caplog):
    """Nothing already given is asked again, and the code reaches no
    storage, log or model."""
    call = _Call()
    with caplog.at_level(logging.INFO):
        results = [
            call.say(text, "answer" if i else "book", reason)
            for i, (text, reason) in enumerate(turns)
        ]
    assert [result.booking_step for result in results] == steps
    fields = [getattr(record, "fields", {}) for record in caplog.records]
    seen = f"{call.saver.stored} {call.read} {caplog.text} {fields} {results}"
    assert DEMO_CODE not in without_random_ids(seen)


@pytest.mark.parametrize(
    ("before", "step"),
    [
        ([], "ask_code"),
        ([(DEMO_CODE, {})], "offer"),
        ([(DEMO_CODE, {}), ("the first one", {"slot": FIRST})], "offer"),
    ],
)
def test_the_reason_can_be_corrected_at_any_step(before, step):
    """A new reason is kept and the booking goes on from there; times
    already offered are offered again for it."""
    call = _Call()
    call.say("a cleaning", "book", "cleaning")
    for text, said in before:
        call.say(text, **said)
    result = call.say("Actually, it's for a filling", reason="filling")
    assert result.booking_step == step
    assert call.dialog.reason == "filling"
    if step == "offer":
        assert "a filling" in result.response_text
        assert call.dialog.offer_rounds == 1
    assert call.writer._by_key == {}


def test_a_question_does_not_lose_the_keypad():
    """After a question in the middle, the code is asked for again and
    the phone still listens to the keys."""
    call = _Call()
    call.say("a cleaning", "book", "cleaning")
    detour = call.say("What are your hours?", "faq")
    assert detour.booking_step == "faq_detour" and detour.asks_patient_code
    assert "patient ID on the keypad" in detour.response_text
    assert call.say(DEMO_CODE).booking_step == "offer"


def test_a_name_and_birth_date_said_anyway_reach_no_model():
    """Callers used to other systems may say them; they are hidden, and
    the code is still needed."""
    call = _Call()
    text = "I'm Ana Lopez, born March 14, 1990, and I need a whitening"
    assert call.say(text, "book", "whitening").booking_step == "ask_code"
    seen = without_random_ids(f"{call.read} {call.saver.stored}")
    assert "Lopez" not in seen and "1990" not in seen
    assert "whitening" in call.read[0]


@pytest.mark.parametrize(
    "answers",
    [
        ["Ana Lopez, March 14, 1990"],
        ["Ana Lopez", "March fourteenth nineteen ninety"],
        ["it's 3/14/1990", "my name is Ana Lopez"],
        ["Ana Lopez", DEMO_CODE],
    ],
)
def test_the_name_and_birth_date_are_used_and_then_forgotten(answers, caplog):
    """Rule 4: they find the record, but reach no storage, log, model or
    reply, not even while one of them is still missing."""
    call = _Call()
    with caplog.at_level(logging.INFO):
        results = [call.say("a cleaning", "book", "cleaning"), call.say("I don't have it")]
        results += [call.say(answer) for answer in answers]
    assert results[-1].booking_step == "offer"
    fields = [getattr(record, "fields", {}) for record in caplog.records]
    seen = f"{call.saver.stored} {call.read} {caplog.text} {fields} {results}"
    seen = without_random_ids(seen).lower().replace("for example, march 14, 1990", "")
    for secret in ("ana", "lopez", "1990", "3/14", "fourteenth", "ninety", DEMO_CODE):
        assert not re.search(rf"\b{secret}\b", seen), secret
    assert agent_module._CALLERS._by_thread.get(call.state.thread_id) is None


def test_a_turn_on_an_instance_that_did_not_hear_the_name_asks_for_it(monkeypatch):
    """The name is only in the memory of the instance that heard it."""
    call = _Call()
    call.say("a cleaning", "book", "cleaning")
    call.say("I don't have it")
    assert call.say("Ana Lopez").booking_step == "ask_birth_date"
    monkeypatch.setattr(agent_module, "_CALLERS", agent_module._CallerMemory())
    assert call.say("March 14, 1990").booking_step == "ask_name"
    assert call.say("Ana Lopez").booking_step == "offer"


def test_what_a_caller_said_is_kept_ten_minutes_at_most(monkeypatch):
    """Whoever hangs up in the middle is forgotten."""
    memory = agent_module._CallerMemory()
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(agent_module.time, "monotonic", lambda: clock.now)
    memory.keep("call", TurnContext(caller_name=("ana", "lopez")))
    clock.now += 601
    assert memory.take("call").caller_name is None


@pytest.mark.parametrize(
    ("answer", "looks_like", "understood"),
    [
        ("March 14, 1990", "full_date", True),
        ("March the fourteenth", "partial_or_impossible_date", False),
        ("catorce de no recuerdo", "no_date", False),
    ],
)
def test_the_birth_date_step_is_logged_without_the_date(answer, looks_like, understood, caplog):
    """The logs tell what kind of answer arrived, in counts only."""
    call = _Call()
    call.say("a cleaning", "book", "cleaning")
    with caplog.at_level(logging.INFO):
        call.say("I don't have it")
        call.say(answer)
    lines = [getattr(record, "fields", {}) for record in caplog.records]
    steps = [line for line in lines if line.get("event") == "birth_date_step"]
    assert [line["step"] for line in steps][:3] == ["asked", "answered", "read"]
    assert steps[1]["looks_like"] == looks_like and steps[2]["understood"] is understood
