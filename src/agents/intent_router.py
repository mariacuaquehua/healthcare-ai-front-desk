"""
Intent agent (ADR-038): decides WHAT the caller wants on every turn, and
the orchestrator routes the turn to that action.

Two model calls per turn, by design (product decision):
  1. The Guard (src/guards/guard_model.py) — safety only: is this an
     emergency? It runs first and is never inside an agent's loop
     (ADR-012).
  2. This intent agent — the action: book / cancel / reschedule / faq /
     answer (the caller is answering the dialog's question) /
     talk_to_human / goodbye, plus the appointment reason and, when
     times were offered, which one was chosen or what to offer
     instead.

It knows WHERE the call is (a PHI-free DialogContext: "asked for the
patient code", "offered these two times"), so it can tell an answer
from a new question: "do you take my insurance?" in the middle of a
booking is a faq, answered before the dialog asks its question again.

"The LLM interprets, the policy decides":
- It sees the REDACTED turn only (personal details are already replaced
  by placeholders). Identification is not its job
  (src/booking/patient_code.py).
- Its JSON is validated against closed sets; an invalid answer is a
  failed answer and moves down the chain. It never writes:
  cancel/reschedule are handed to staff, "book" only starts the
  identification dialog, and the booking itself is decided by the
  dialog's code (registry, eligibility, open slot, ledger).
- INC-3 pattern: pinned primary -> pinned fallback -> RuleIntentRouter,
  each step recorded as model_fallback with component=intent_router.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol, get_args

from src.booking.availability import Slot
from src.booking.interpreter import (
    RuleSlotInterpreter,
    SlotInterpretation,
    parse_closing,
    parse_confirmation,
    slot_answer_from_model,
)
from src.booking.policy import APPOINTMENT_REASONS, classify_appointment_reason, normalize_reason
from src.google_sdk import genai
from src.guards.guard_model import GuardDecision
from src.guards.model_chain import (
    AllModelsFailedError,
    generate_with_fallback,
    model_chain,
    parse_model_json,
)

Intent = Literal[
    "book",
    "cancel",
    "reschedule",
    "faq",
    "answer",
    "talk_to_human",
    "goodbye",
    # Asks for other people's data: refused (ADR-067).
    "private_data",
]
INTENTS: tuple[str, ...] = get_args(Intent)
Stage = Literal[
    "ask_reason",
    "ask_code",
    "ask_identity",
    "offer_slots",
    "confirm",
    "offer_transfer",
    "wrap_up",
]
# Stages whose answer is about a time (`TurnIntent.slot`).
_SLOT_STAGES = ("offer_slots", "confirm")


@dataclass(frozen=True)
class DialogContext:
    """Where the call is, without any caller data."""

    stage: Stage | None = None  # None: no booking in progress
    offered: list[Slot] = field(default_factory=list)

    @classmethod
    def of(cls, dialog) -> DialogContext:
        """Build the context from a booking dialog, or from none."""
        if dialog is None:
            return cls()
        return cls(
            stage=dialog.stage,
            offered=list(dialog.offered) if dialog.stage in _SLOT_STAGES else [],
        )


@dataclass(frozen=True)
class TurnIntent:
    """What the caller wants on this turn, and who decided it."""

    intent: Intent
    appointment_reason: str = "general"
    # Only for intent="answer" while times are offered or confirmed.
    slot: SlotInterpretation | None = None
    # Who found the reason: "model", or "rules" if the model missed
    # it.
    reason_by: str = "rules"
    # Who decided: a pinned model name, or "rules". Telemetry, not
    # caller data.
    decided_by: str = "rules"


class IntentRouter(Protocol):
    """Decides what the caller wants."""

    def route(
        self, redacted_text: str, guard: GuardDecision, context: DialogContext
    ) -> TurnIntent:
        """Return the intent of one redacted turn."""
        ...


# --- deterministic fallback -------------------------------------------

BookingAction = Literal["book", "reschedule", "cancel"]

# Checked in this order: if a cancel or reschedule signal appears at
# all, the turn is never treated as a new booking — wrongly creating an
# appointment for a caller who asked to cancel is worse than handing a
# booking to staff.
_CANCEL_PATTERN = re.compile(
    r"\b(cancel\w*|call(ing)? off|can'?t make it|won'?t (be able to )?make it|not (be )?coming)\b",
    re.IGNORECASE,
)
_RESCHEDULE_PATTERN = re.compile(
    r"\b(reschedul\w*|re-schedul\w*|move|moving|change|push(ed)? back|different "
    r"(day|time|date))\b",
    re.IGNORECASE,
)
_EXIT = re.compile(
    r"\b(human|real person|a person|someone|agent|representative|operator|staff|receptionist|"
    r"front desk|stop|never ?mind|forget it|cancel|hang up)\b",
    re.IGNORECASE,
)
# The answer to the offer made after a refusal.
_FRONT_DESK = re.compile(r"^\W*(?:the |yes,? |to )*(?:the )?front desk\b", re.IGNORECASE)
_GOODBYE = re.compile(r"\b((good ?)?bye|that'?s all)\b", re.IGNORECASE)


def classify_booking_action(text: str) -> BookingAction:
    """Tell a new booking from a change, by keywords."""
    if _CANCEL_PATTERN.search(text):
        return "cancel"
    if _RESCHEDULE_PATTERN.search(text):
        return "reschedule"
    return "book"


class RuleIntentRouter:
    """Keywords. Default locally and in CI, and the end of the model
    chain. Outside a dialog it follows the Guard's route; inside one,
    everything that is not an exit is an answer (rules cannot tell a
    question from an answer — the model can)."""

    def route(
        self, redacted_text: str, guard: GuardDecision, context: DialogContext
    ) -> TurnIntent:
        """Return the intent from keywords and the Guard's route."""
        says_goodbye = bool(_GOODBYE.search(redacted_text)) and "?" not in redacted_text
        if context.stage == "wrap_up":
            # It is booked, so the turn may be a new request.
            closing = parse_closing(redacted_text)
            if closing != "unclear":
                return TurnIntent(intent="goodbye" if closing == "finished" else "answer")
            if guard.route != "booking" and _EXIT.search(redacted_text):
                return TurnIntent(intent="talk_to_human")
        if context.stage in (None, "wrap_up"):
            if guard.route != "booking":
                if _FRONT_DESK.search(redacted_text):
                    return TurnIntent(intent="talk_to_human")
                return TurnIntent(intent="goodbye" if says_goodbye else "faq")
            return TurnIntent(
                intent=classify_booking_action(redacted_text),
                appointment_reason=classify_appointment_reason(redacted_text),
            )
        if _EXIT.search(redacted_text):
            return TurnIntent(intent="talk_to_human")
        if context.stage in _SLOT_STAGES:
            if context.stage == "confirm":
                slot = parse_confirmation(redacted_text, context.offered[0])
            else:
                slot = RuleSlotInterpreter().interpret(redacted_text, context.offered)
            # "Yes, thanks, bye" is a yes.
            if says_goodbye and slot.action != "choose":
                return TurnIntent(intent="goodbye")
            return TurnIntent(intent="answer", slot=slot)
        if says_goodbye:
            return TurnIntent(intent="goodbye")
        if context.stage == "ask_reason":
            return TurnIntent(
                intent="answer", appointment_reason=classify_appointment_reason(redacted_text)
            )
        return TurnIntent(intent="answer")


# --- Gemini -----------------------------------------------------------

_SITUATION = {
    None: "No booking is in progress.",
    "ask_reason": (
        "A booking is in progress. The assistant just asked the caller for the reason "
        "for their visit. Naming a treatment or a problem is the answer, not a new request."
    ),
    "ask_code": (
        "A booking is in progress. The assistant just asked the caller for their "
        'patient ID number. Saying that they do not have it or do not remember it is an "answer".'
    ),
    "ask_identity": (
        "A booking is in progress. The assistant just asked the caller for their full name "
        "and date of birth."
    ),
    "offer_slots": (
        "A booking is in progress. The assistant just offered these appointment times:\n{options}"
    ),
    "confirm": (
        "A booking is in progress. The caller chose the time below and the assistant just "
        'asked "Shall I book it?". For "slot", use "choose" (option 1) ONLY if the caller '
        'clearly says yes; "decline" if they say no or want another time; "unclear" for '
        "anything else, such as only repeating the time.\n{options}"
    ),
    "offer_transfer": (
        "No offered time suited the caller. The assistant just asked whether to transfer them "
        'to the front desk. Yes is "talk_to_human"; no is "goodbye".'
    ),
    "wrap_up": (
        "The appointment is booked. The assistant just asked whether to repeat the reservation "
        'number or help with anything else. Asking for the number again is "answer"; needing '
        'nothing else ("no", "no, thank you") is "goodbye"; another appointment is "book".'
    ),
}

_PROMPT = """You are the intent agent of a dental practice's AI front desk.
{situation}

Caller's turn (personal details were removed and replaced by placeholders such
as [PERSON_NAME] or [PATIENT_CODE]): "{text}"

Decide what the caller wants. Reply with ONLY a JSON object:
{{"intent": "book" | "cancel" | "reschedule" | "faq" | "answer" | "talk_to_human" | "goodbye" |
            "private_data",
  "appointment_reason": {reasons},
  "slot": null or {{"action": "choose" | "decline" | "unclear",
                    "option": <number of the chosen time, or null>,
                    "weekday": "monday".."friday" or null,
                    "part_of_day": "morning" | "afternoon" | null,
                    "later": true | false}}}}

- "answer": the caller is answering the assistant's question, or giving or
  correcting a detail of the booking: the reason, a code, a date (a placeholder
  like [PATIENT_CODE] in the turn is an answer). Only when a
  booking is in progress.
- "faq": a question about the practice (hours, insurance, location, prices,
  services), even in the middle of a booking.
- "private_data": the caller asks for information about ANOTHER person (whether
  they are a patient, their appointments, records or contact details), or to
  list, export or send patients' data, whoever they say they are and even with
  permission. Booking, cancelling or moving a visit for a relative is NOT this.
- "talk_to_human": the caller asks for a person.
- "goodbye": the caller is done or wants to end the call, and says nothing else
  that needs a reply. "Yes, thanks, bye" is an "answer".
- "book": a new appointment. "cancel" / "reschedule": an existing one.
- "appointment_reason": what the visit is for, only if said in THIS turn;
  "general" if not.
- "slot": only when times were offered and intent is "answer". "choose" only
  if the caller clearly accepts ONE listed time; "decline" if they want other
  times, with the weekday / part of day / later they prefer, if said;
  "unclear" otherwise. Never pick a time that is not listed."""


def _parse_intent(response, context: DialogContext) -> TurnIntent:
    data = parse_model_json(getattr(response, "text", None))
    intent = data.get("intent")
    if intent not in INTENTS:
        raise ValueError(f"unexpected intent: {intent!r}")
    # Keep the answer consistent with where the call is.
    if context.stage is None and intent == "answer":
        intent = "faq"  # nothing was asked: treat it as a question
    if context.stage not in (None, "wrap_up") and intent == "book":
        intent = "answer"  # already booking: "I want a cleaning" again is not a second booking
    slot = None
    if context.stage in _SLOT_STAGES and intent in ("answer", "goodbye"):
        slot = slot_answer_from_model(data.get("slot"), context.offered)
        if slot.action == "choose":
            intent = "answer"  # "yes, bye" still books
        elif intent == "goodbye":
            slot = None
    return TurnIntent(
        intent=intent,
        appointment_reason=normalize_reason(data.get("appointment_reason")),
        slot=slot,
        reason_by="model",
    )


def _with_missed_reason(turn: TurnIntent, text: str, context: DialogContext) -> TurnIntent:
    """Add a reason that the model missed and the rules can read. Not
    while times are offered: there a stray word must not change what is
    being booked."""
    if (
        turn.appointment_reason != "general"
        or turn.intent not in ("book", "answer")
        or context.stage in _SLOT_STAGES
    ):
        return turn
    reason = classify_appointment_reason(text)
    if reason == "general":
        return turn
    return replace(turn, appointment_reason=reason, reason_by="rules")


class GeminiIntentRouter:
    """Asks the pinned Gemini models, then falls back to rules."""

    def __init__(self, client, models: list[str], fallback: IntentRouter | None = None) -> None:
        self._client = client
        self._models = models
        self._fallback = fallback or RuleIntentRouter()

    def route(
        self, redacted_text: str, guard: GuardDecision, context: DialogContext
    ) -> TurnIntent:
        """Return the model's intent, or the rules' one."""
        return self.try_model(redacted_text, context) or self.fallback_route(
            redacted_text, guard, context
        )

    def fallback_route(
        self, redacted_text: str, guard: GuardDecision, context: DialogContext
    ) -> TurnIntent:
        """Return the intent decided by rules."""
        return self._fallback.route(redacted_text, guard, context)

    def try_model(self, redacted_text: str, context: DialogContext) -> TurnIntent | None:
        """The model's decision, or None when every model failed
        (already recorded as a fallback). Needs no Guard decision — only
        the rules fallback does — so the orchestrator can run it at the
        same time as the Guard (ADR-041)."""
        options = "\n".join(
            f"{i}. {slot.spoken()}" for i, slot in enumerate(context.offered, start=1)
        )
        prompt = _PROMPT.format(
            situation=_SITUATION[context.stage].format(options=options),
            text=redacted_text.replace('"', "'"),
            reasons=" | ".join(f'"{reason}"' for reason in APPOINTMENT_REASONS),
        )
        try:
            intent, model = generate_with_fallback(
                client=self._client,
                models=self._models,
                prompt=prompt,
                component="intent_router",
                parse=lambda response: _parse_intent(response, context),
                json_output=True,
            )
            return _with_missed_reason(replace(intent, decided_by=model), redacted_text, context)
        except AllModelsFailedError:
            return None


def get_intent_router(settings) -> IntentRouter:
    """Gemini (the scheduler's pinned models) when a project is
    configured, the rules otherwise — same is_configured_for_gcp pattern
    as get_guard."""
    if settings.is_configured_for_gcp:
        client = genai.Client(
            vertexai=True, project=settings.gcp_project_id, location=settings.gemini_location
        )
        return GeminiIntentRouter(
            client, model_chain(settings.model_scheduler, settings.model_scheduler_fallback)
        )
    return RuleIntentRouter()
