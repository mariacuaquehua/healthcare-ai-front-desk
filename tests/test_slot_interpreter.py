"""ADR-038: the intent agent decides the action on every turn; Cloud
DLP reads who is calling; the dialog's code decides. Gemini and DLP are
simulated with fake clients — the real calls are only verifiable on
GCP."""

import json
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from front_desk_agent.config import make_local_agent
from src.agents.intent_router import (
    DialogContext,
    GeminiIntentRouter,
    RuleIntentRouter,
    TurnIntent,
)
from src.booking.availability import Slot
from src.booking.consent import InMemoryConsentGate
from src.booking.identity import CloudDLPIdentityExtractor
from src.booking.interpreter import (
    RuleSlotInterpreter,
    SlotInterpretation,
    SlotPreference,
    parse_confirmation,
    parse_preference,
)
from src.booking.scheduling import FakeBookingWriter
from src.guards.guard_model import FakeGuard, GuardDecision
from src.guards.post_guard import FakePostGuard
from src.guards.redaction import FakeRedactor
from src.observability.fallbacks import DETERMINISTIC, start_turn_fallbacks
from src.rag.embedder import FakeEmbedder
from src.rag.practice_brain import InMemoryPracticeBrainWriter
from tests.booking_helpers import DEMO_CODE, dialog_of, run_turn

TZ = ZoneInfo("America/Los_Angeles")
TUE_9 = Slot(start=datetime(2026, 12, 22, 9, tzinfo=TZ), provider="hygienist")
TUE_10 = Slot(start=datetime(2026, 12, 22, 10, tzinfo=TZ), provider="hygienist")
OFFER = [TUE_9, TUE_10]
OFFERING = DialogContext(stage="offer_slots", offered=OFFER)
FAQ_GUARD = GuardDecision(route="faq", emergency=False, reason="test")
BOOKING_GUARD = GuardDecision(route="booking", emergency=False, reason="test")


class _FakeGenAIClient:
    """Answers generate_content with canned texts (dicts become JSON),
    in order; records the prompts."""

    def __init__(self, *answers):
        self.prompts = []
        self._answers = list(answers)
        self.models = self

    def generate_content(self, model, contents, **kwargs):
        self.prompts.append(contents)
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        text = json.dumps(answer) if isinstance(answer, dict) else answer
        return SimpleNamespace(text=text, usage_metadata=None)


def _gemini(*answers):
    client = _FakeGenAIClient(*answers)
    return GeminiIntentRouter(client, ["primary", "backup"]), client


# --- rules (local, CI, and the end of the model chain) ----------------


def test_preferences_from_keywords():
    """Day and time preferences are read from keywords."""
    assert parse_preference("anything on Thursday afternoon?") == SlotPreference(
        weekday=3, part_of_day="afternoon"
    )
    assert parse_preference("mornings are better") == SlotPreference(part_of_day="morning")
    assert parse_preference("something next week") == SlotPreference(later=True)
    assert parse_preference("the first one").is_empty()


def test_rule_slot_interpreter_turns_a_preference_into_a_request_for_other_times():
    """A preference that the offer does not meet asks for other
    times."""
    rules = RuleSlotInterpreter()
    assert rules.interpret("the second one", OFFER) == SlotInterpretation(action="choose", index=1)
    asked = rules.interpret("do you have anything Thursday afternoon?", OFFER)
    assert asked.action == "decline" and asked.preference == SlotPreference(
        weekday=3, part_of_day="afternoon"
    )
    assert rules.interpret("Tuesday works but in the afternoon", OFFER).action == "decline"
    assert rules.interpret("hmm", OFFER).action == "unclear"


def test_rule_router_follows_the_guard_outside_a_dialog_and_hears_exits_inside():
    """The rules follow the guard, and hear exits during a booking."""
    rules = RuleIntentRouter()
    assert rules.route("what are your hours?", FAQ_GUARD, DialogContext()).intent == "faq"
    assert (
        rules.route("I need to cancel my appointment", BOOKING_GUARD, DialogContext()).intent
        == "cancel"
    )
    booked = rules.route("I'd like to book a cleaning", BOOKING_GUARD, DialogContext())
    assert booked == TurnIntent(intent="book", appointment_reason="cleaning")
    assert (
        rules.route("[PATIENT_CODE]", FAQ_GUARD, DialogContext(stage="ask_code")).intent
        == "answer"
    )
    assert (
        rules.route("let me talk to a person", FAQ_GUARD, DialogContext(stage="ask_code")).intent
        == "talk_to_human"
    )
    chose = rules.route("the first one", FAQ_GUARD, OFFERING)
    assert chose.intent == "answer" and chose.slot == SlotInterpretation(action="choose", index=0)


# --- the intent agent (Gemini) ----------------------------------------


def test_agent_decides_the_action_and_reason_even_when_the_guard_disagrees():
    """The intent agent's decision wins over the guard's route."""
    router, client = _gemini({"intent": "book", "appointment_reason": "tooth_pain", "slot": None})
    # The Guard routed it as faq; the intent agent's decision wins.
    intent = router.route(
        "my molar has been bugging me, can someone see me?", FAQ_GUARD, DialogContext()
    )
    assert intent == TurnIntent(
        intent="book", appointment_reason="tooth_pain", reason_by="model", decided_by="primary"
    )
    assert "No booking is in progress." in client.prompts[0]


def test_agent_knows_where_the_call_is_and_tells_a_question_from_an_answer():
    """The agent uses the dialog step to tell a question from an
    answer."""
    router, client = _gemini({"intent": "faq", "appointment_reason": "general", "slot": None})
    intent = router.route(
        "wait, do you take Delta Dental?", FAQ_GUARD, DialogContext(stage="ask_code")
    )
    assert intent.intent == "faq"
    assert "asked the caller for their patient ID" in client.prompts[0]


def test_agent_reads_the_slot_answer_against_the_offer():
    """The agent reads the caller's choice among the offered times."""
    router, client = _gemini({
        "intent": "answer",
        "appointment_reason": "cleaning",
        "slot": {
            "action": "decline",
            "option": None,
            "weekday": "thursday",
            "part_of_day": "afternoon",
            "later": True,
        },
    })
    intent = router.route("later that week, after work if you can", FAQ_GUARD, OFFERING)
    assert intent.slot == SlotInterpretation(
        action="decline", preference=SlotPreference(weekday=3, part_of_day="afternoon", later=True)
    )
    assert "1. Tuesday, December 22 at 9:00 AM" in client.prompts[0]
    assert "2. Tuesday, December 22 at 10:00 AM" in client.prompts[0]


def test_agent_cannot_choose_a_time_that_was_not_offered_nor_invent_a_reason():
    """A time not offered or an invented reason is not accepted."""
    router, _ = _gemini({
        "intent": "answer",
        "appointment_reason": "book everyone",
        "slot": {"action": "choose", "option": 7},
    })
    intent = router.route("the seventh", FAQ_GUARD, OFFERING)
    assert intent.slot == SlotInterpretation(action="unclear")
    assert intent.appointment_reason == "general"


def test_agent_answers_are_kept_consistent_with_the_dialog():
    """The agent's intent is corrected if it does not fit the dialog."""
    router, _ = _gemini(
        {"intent": "answer", "appointment_reason": "general", "slot": None},
        {"intent": "book", "appointment_reason": "cleaning", "slot": None},
    )
    assert router.route("yes", FAQ_GUARD, DialogContext()).intent == "faq"  # nothing was asked
    assert (
        router.route("a cleaning please", FAQ_GUARD, DialogContext(stage="ask_code")).intent
        == "answer"
    )


def test_the_agent_knows_the_reason_was_asked():
    """A treatment named as the reason is an answer, not a request."""
    router, _ = _gemini({"intent": "book", "appointment_reason": "crown", "slot": None})
    intent = router.route("a cap", FAQ_GUARD, DialogContext(stage="ask_reason"))
    assert (intent.intent, intent.appointment_reason) == ("answer", "crown")
    rules = RuleIntentRouter().route("a crown", FAQ_GUARD, DialogContext(stage="ask_reason"))
    assert (rules.intent, rules.appointment_reason) == ("answer", "crown")


CONFIRMING = DialogContext(stage="confirm", offered=[TUE_9])


def test_the_agent_confirms_only_the_chosen_time():
    """At the confirmation the agent sees one time, and a yes books even
    with a goodbye."""
    yes = {"action": "choose", "option": 1}
    router, client = _gemini(
        {"intent": "goodbye", "slot": yes},
        {"intent": "goodbye", "slot": None},
        {"intent": "answer", "slot": {"action": "choose", "option": 2}},
    )
    booked = router.route("yes, thanks, bye", FAQ_GUARD, CONFIRMING)
    assert booked.intent == "answer" and booked.slot.action == "choose"
    assert "Shall I book it?" in client.prompts[0]
    assert "2. " not in client.prompts[0].split("Caller's turn")[0]
    left = router.route("I have to go, bye", FAQ_GUARD, CONFIRMING)
    assert left.intent == "goodbye" and left.slot is None
    assert router.route("the other", FAQ_GUARD, CONFIRMING).slot.action == "unclear"


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("yes, please", "choose"),
        ("go ahead", "choose"),
        ("yes, Tuesday at 9", "choose"),
        ("no", "decline"),
        ("yes, but on Thursday", "decline"),
        ("could we do next week?", "decline"),
        ("wait", "decline"),
        ("the first one", "unclear"),  # the answer to the previous question
        ("hmm", "unclear"),
    ],
)
def test_the_rules_confirm_only_on_a_plain_yes(text, action):
    """Anything but a plain yes does not book."""
    assert parse_confirmation(text, TUE_9).action == action


def test_failing_agent_falls_back_to_rules_and_is_recorded():
    """If the intent agent fails, the rules decide and it is
    recorded."""
    events = start_turn_fallbacks()
    router, _ = _gemini(RuntimeError("404 model retired"), {"intent": "make coffee"})
    intent = router.route("I need to cancel my appointment", BOOKING_GUARD, DialogContext())
    assert intent == TurnIntent(intent="cancel", appointment_reason="general", decided_by="rules")
    assert [(e.component, e.to_model) for e in events] == [
        ("intent_router", "backup"),
        ("intent_router", DETERMINISTIC),
    ]


# --- identity via Cloud DLP -------------------------------------------


class _FakeDLP:
    def __init__(self, findings=None, error=None):
        self._findings = findings or []
        self._error = error
        self.requests = []

    def inspect_content(self, request):
        self.requests.append(request)
        if self._error:
            raise self._error
        findings = [
            SimpleNamespace(info_type=SimpleNamespace(name=kind), quote=quote, location=None)
            for kind, quote in self._findings
        ]
        return SimpleNamespace(result=SimpleNamespace(findings=findings))


TODAY = date(2026, 12, 16)


def test_a_birth_date_cut_short_by_dlp_is_read_from_the_whole_turn():
    """If DLP quotes only part of the date, the whole turn decides."""
    extractor = CloudDLPIdentityExtractor("p", client=_FakeDLP([("DATE", "3 14 19")]))
    assert extractor.date_of_birth("it is 3 14 19 90", TODAY) == date(1990, 3, 14)


def test_dlp_extracts_the_name_and_birth_date():
    """DLP finds the caller's name and birth date."""
    dlp = _FakeDLP([("PERSON_NAME", "Ana María López")])
    extractor = CloudDLPIdentityExtractor("p", client=dlp)
    assert extractor.full_name("uh yeah so it's Ana María López, with an accent") == (
        "ana",
        "maria lopez",
    )
    assert dlp.requests[0]["inspect_config"]["include_quote"] is True

    dob = CloudDLPIdentityExtractor("p", client=_FakeDLP([("DATE_OF_BIRTH", "03/14/1990")]))
    assert dob.date_of_birth("I was born on 03/14/1990 I think", TODAY) == date(1990, 3, 14)


def test_dlp_first_and_last_name_findings_are_combined():
    """Separate first and last names are joined into one."""
    dlp = _FakeDLP([("FIRST_NAME", "Ana"), ("LAST_NAME", "Lopez")])
    assert CloudDLPIdentityExtractor("p", client=dlp).full_name("Ana... Lopez") == ("ana", "lopez")


def test_dlp_failure_falls_back_to_rules_and_is_recorded():
    """If DLP fails, the rules read the identity and it is recorded."""
    events = start_turn_fallbacks()
    extractor = CloudDLPIdentityExtractor("p", client=_FakeDLP(error=RuntimeError("DLP 503")))
    assert extractor.full_name("Ana Lopez") == ("ana", "lopez")
    assert [(e.component, e.from_model, e.to_model) for e in events] == [
        ("identity_extractor", "cloud_dlp", DETERMINISTIC)
    ]


# --- routing inside the orchestrator ----------------------------------


class _CallState:
    """A call without turns yet."""


class _ScriptedRouter:
    """Plays fixed intents, records the text it was given."""

    def __init__(self, *intents):
        self.texts = []
        self._intents = list(intents)

    def route(self, redacted_text, guard, context):
        self.texts.append(redacted_text)
        return self._intents.pop(0)


def _orchestrator(router=None):
    redactor = FakeRedactor()
    return make_local_agent(
        redactor,
        FakeGuard(),
        FakeEmbedder(),
        InMemoryPracticeBrainWriter(),
        FakeBookingWriter(),
        InMemoryConsentGate(),
        FakePostGuard(redactor),
        intent_router=router,
    )


def _identified(orchestrator):
    state = _CallState()
    for text in ("I'd like to book a cleaning", DEMO_CODE):
        run_turn(orchestrator, text, call_state=state)
    assert dialog_of(orchestrator, state).stage == "offer_slots"
    return state


def test_the_intent_agent_only_ever_sees_the_redacted_turn():
    """The intent agent never receives the original text."""
    router = _ScriptedRouter(TurnIntent(intent="book", appointment_reason="cleaning"))
    result = _orchestrator(router).handle_turn(
        "demo-practice", "book me a cleaning, my number is 555-123-4567", call_state=_CallState()
    )
    assert result.booking_step == "ask_code" and result.intent == "book"
    assert "555-123-4567" not in router.texts[0]


def test_a_spoken_birth_date_is_hidden_and_the_rest_of_the_turn_is_kept():
    """The intent agent never reads a birth date the redactor missed,
    but still reads what else was said."""
    router = _ScriptedRouter(
        TurnIntent(intent="book", appointment_reason="cleaning"),
        TurnIntent(intent="answer"),
    )
    orchestrator, state = _orchestrator(router), _CallState()
    for text in ("a cleaning", "three fourteen ninety, my gum is sore"):
        result = orchestrator.handle_turn("demo-practice", text, call_state=state)
    assert result.booking_step == "ask_name"  # the date was understood
    assert router.texts[-1] == result.redacted_text == "[DATE_OF_BIRTH], my gum is sore"


def test_a_question_mid_booking_is_answered_and_the_dialog_resumes():
    """A question mid-booking is answered and the booking goes on."""
    router = _ScriptedRouter(
        TurnIntent(intent="book", decided_by="m"),
        TurnIntent(intent="faq", decided_by="m"),
        TurnIntent(intent="answer", appointment_reason="cleaning", decided_by="m"),
        TurnIntent(intent="faq", decided_by="m"),
        TurnIntent(intent="answer", decided_by="m"),
    )
    orchestrator = _orchestrator(router)
    state = _CallState()
    orchestrator.handle_turn("demo-practice", "I'd like a visit", call_state=state)
    first = orchestrator.handle_turn("demo-practice", "are you open today?", call_state=state)
    assert first.response_text.endswith("what is the reason for your visit?")
    orchestrator.handle_turn("demo-practice", "teeth polishing", call_state=state)
    assert dialog_of(orchestrator, state).reason == "cleaning"  # the agent's reading
    detour = orchestrator.handle_turn(
        "demo-practice", "wait, what are your hours?", call_state=state
    )
    assert detour.route == "faq" and detour.booking_step == "faq_detour"
    assert detour.response_text.endswith('Or say "I don\'t have it".')
    assert dialog_of(orchestrator, state).stage == "ask_code"  # unchanged
    assert run_turn(orchestrator, DEMO_CODE, call_state=state).booking_step == "offer"


def test_asking_for_a_person_outside_a_booking_is_a_handoff():
    """Asking for a person works outside a booking too."""
    router = _ScriptedRouter(TurnIntent(intent="talk_to_human", decided_by="m"))
    result = _orchestrator(router).handle_turn(
        "demo-practice", "can I talk to someone", call_state=_CallState()
    )
    assert result.route == "handoff" and result.booking_step is None


def test_reschedule_mid_booking_ends_the_dialog_without_writing():
    """A reschedule request mid-booking ends it and books nothing."""
    router = _ScriptedRouter(
        TurnIntent(intent="book", appointment_reason="cleaning"),
        TurnIntent(intent="reschedule", decided_by="m"),
    )
    orchestrator = _orchestrator(router)
    state = _CallState()
    orchestrator.handle_turn("demo-practice", "I'd like a cleaning", call_state=state)
    result = orchestrator.handle_turn(
        "demo-practice", "actually, I need to move my other visit", call_state=state
    )
    assert result.booking_step == "handoff_reschedule"
    assert dialog_of(orchestrator, state) is None
    assert result.booking_confirmation_id is None


def test_next_offer_follows_the_callers_preference():
    """The next offer respects the day or time the caller asked for."""
    orchestrator = _orchestrator()  # rules
    state = _identified(orchestrator)
    first_offer = list(dialog_of(orchestrator, state).offered)
    result = orchestrator.handle_turn(
        "demo-practice", "do you have anything on a Thursday afternoon?", call_state=state
    )
    assert result.booking_step == "offer"
    offered = dialog_of(orchestrator, state).offered
    assert offered and all(s.start.weekday() == 3 and s.start.hour >= 12 for s in offered)
    assert not {s.slot_id for s in offered} & {s.slot_id for s in first_offer}


def test_later_means_after_the_times_already_offered():
    """ "Later" means after the times already offered."""
    orchestrator = _orchestrator()
    state = _identified(orchestrator)
    last_offered_day = max(s.start.date() for s in dialog_of(orchestrator, state).offered)
    orchestrator.handle_turn("demo-practice", "anything next week?", call_state=state)
    assert all(s.start.date() > last_offered_day for s in dialog_of(orchestrator, state).offered)


def test_a_preference_nothing_matches_offers_the_closest_times():
    """If no time fits the preference, the closest ones are offered."""
    saturday = SlotInterpretation(
        action="decline", preference=SlotPreference(weekday=5)
    )  # always closed
    router = _ScriptedRouter(
        TurnIntent(intent="book", appointment_reason="cleaning"),
        TurnIntent(intent="answer", slot=saturday),
    )
    orchestrator = _orchestrator(router)
    state = _identified(orchestrator)
    result = orchestrator.handle_turn("demo-practice", "a Saturday?", call_state=state)
    assert result.booking_step == "offer"
    assert "don't have openings that match" in result.response_text


@pytest.mark.parametrize(
    ("text", "found", "name"),
    [
        # The longest name is the dentist's.
        (
            "Ana Lopez, with Dr. Patricia Hernandez",
            ["Ana Lopez", "Patricia Hernandez"],
            ("ana", "lopez"),
        ),
        ("I'd like to see Dr. Patricia Hernandez", ["Patricia Hernandez"], None),
        (
            "I'm Ana Lopez, it's for my son Ben Carter",
            ["Ana Lopez", "Ben Carter"],
            ("ben", "carter"),
        ),
        ("I'm Ana Lopez, it's for my son", ["Ana Lopez"], None),
        ("I'm Ana Lopez and I need a whitening", [], ("ana", "lopez")),
    ],
)
def test_only_the_patients_name_is_taken(text, found, name):
    """Neither the dentist nor the caller who books for a relative is
    taken for the patient, and a name DLP misses is still read."""
    dlp = _FakeDLP([("PERSON_NAME", quote) for quote in found])
    assert CloudDLPIdentityExtractor("p", client=dlp).full_name(text) == name


@pytest.mark.parametrize(
    ("said", "context", "reason", "reason_by"),
    [
        ({"intent": "book"}, DialogContext(), "whitening", "rules"),
        ({"intent": "answer"}, DialogContext(stage="ask_identity"), "whitening", "rules"),
        ({"intent": "book", "appointment_reason": "crown"}, DialogContext(), "crown", "model"),
        ({"intent": "faq"}, DialogContext(), "general", "model"),
        ({"intent": "answer"}, CONFIRMING, "general", "model"),
    ],
)
def test_a_reason_the_model_misses_is_read_by_the_rules(said, context, reason, reason_by):
    """Only for a booking, and never while times are offered."""
    router, _ = _gemini(said)
    intent = router.route("I'm [PERSON_NAME] and I need a whitening", BOOKING_GUARD, context)
    assert (intent.appointment_reason, intent.reason_by) == (reason, reason_by)


@pytest.mark.parametrize(
    ("stage", "said", "intent"),
    [
        ("wrap_up", "book", "book"),  # another appointment
        ("wrap_up", "goodbye", "goodbye"),
        ("offer_transfer", "book", "answer"),
        ("ask_code", "answer", "answer"),
    ],
)
def test_the_model_knows_the_new_steps(stage, said, intent):
    """After the booking, "book" is a new request; before, it is not."""
    router, _ = _gemini({"intent": said})
    turn = router.route("some words", FAQ_GUARD, DialogContext(stage=stage))
    assert turn.intent == intent
