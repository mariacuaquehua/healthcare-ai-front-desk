"""
Intent agent (ADR-038): decides WHAT the caller wants on every turn, and the
orchestrator routes the turn to that action.

Two model calls per turn, by design (product decision):
  1. The Guard (src/guards/guard_model.py) — safety only: is this an
     emergency? It runs first and is never inside an agent's loop (ADR-012).
  2. This intent agent — the action: book / cancel / reschedule / faq /
     answer (the caller is answering the dialog's question) /
     talk_to_human, plus the appointment reason and, when times were
     offered, which one was chosen or what to offer instead.

It knows WHERE the call is (a PHI-free DialogContext: "asked for the date
of birth", "offered these two times"), so it can tell an answer from a new
question: "do you take my insurance?" in the middle of a booking is a
faq, answered before the dialog asks its question again.

"The LLM interprets, the policy decides":
- It sees the REDACTED turn only (Cloud DLP already replaced the name and
  birth date with placeholders). Identification is not its job
  (src/booking/identity.py).
- Its JSON is validated against closed sets; an invalid answer is a failed
  answer and moves down the chain. It never writes: cancel/reschedule are
  handed to staff, "book" only starts the identification dialog, and the
  booking itself is decided by the dialog's code (registry, eligibility,
  open slot, ledger).
- INC-123 pattern: pinned primary -> pinned fallback -> RuleIntentRouter,
  each step recorded as model_fallback with component=intent_router.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from src.booking.availability import Slot
from src.booking.interpreter import RuleSlotInterpreter, SlotInterpretation, slot_answer_from_model
from src.booking.policy import APPOINTMENT_REASONS, classify_appointment_reason, normalize_reason
from src.guards.guard_model import GuardDecision

Intent = Literal["book", "cancel", "reschedule", "faq", "answer", "talk_to_human"]
INTENTS: tuple[str, ...] = ("book", "cancel", "reschedule", "faq", "answer", "talk_to_human")
Stage = Literal["ask_name", "ask_dob", "offer_slots"]


@dataclass(frozen=True)
class DialogContext:
    """Where the call is, without any caller data."""

    stage: Stage | None = None  # None: no booking in progress
    offered: list[Slot] = field(default_factory=list)

    @classmethod
    def of(cls, dialog) -> DialogContext:
        if dialog is None:
            return cls()
        return cls(stage=dialog.stage, offered=list(dialog.offered) if dialog.stage == "offer_slots" else [])


@dataclass(frozen=True)
class TurnIntent:
    intent: Intent
    appointment_reason: str = "general"
    # Only for intent="answer" while times are offered.
    slot: SlotInterpretation | None = None
    # Who decided: a pinned model name, or "rules". Telemetry, not caller data.
    decided_by: str = "rules"


class IntentRouter(Protocol):
    def route(self, redacted_text: str, guard: GuardDecision, context: DialogContext) -> TurnIntent: ...


# --- deterministic fallback ---------------------------------------------------------------

BookingAction = Literal["book", "reschedule", "cancel"]

# Checked in this order: if a cancel or reschedule signal appears at all, the
# turn is never treated as a new booking — wrongly creating an appointment
# for a caller who asked to cancel is worse than handing a booking to staff.
_CANCEL_PATTERN = re.compile(
    r"\b(cancel\w*|call(ing)? off|can'?t make it|won'?t (be able to )?make it|not (be )?coming)\b",
    re.IGNORECASE,
)
_RESCHEDULE_PATTERN = re.compile(
    r"\b(reschedul\w*|re-schedul\w*|move|moving|change|push(ed)? back|different (day|time|date))\b",
    re.IGNORECASE,
)
_EXIT = re.compile(
    r"\b(human|real person|a person|someone|agent|representative|operator|staff|receptionist|"
    r"stop|never ?mind|forget it|cancel|hang up)\b",
    re.IGNORECASE,
)


def classify_booking_action(text: str) -> BookingAction:
    if _CANCEL_PATTERN.search(text):
        return "cancel"
    if _RESCHEDULE_PATTERN.search(text):
        return "reschedule"
    return "book"


class RuleIntentRouter:
    """Keywords. Default locally and in CI, and the end of the model chain.
    Outside a dialog it follows the Guard's route; inside one, everything
    that is not an exit is an answer (rules cannot tell a question from an
    answer — the model can)."""

    def route(self, redacted_text: str, guard: GuardDecision, context: DialogContext) -> TurnIntent:
        if context.stage is None:
            if guard.route != "booking":
                return TurnIntent(intent="faq")
            return TurnIntent(
                intent=classify_booking_action(redacted_text),
                appointment_reason=classify_appointment_reason(redacted_text),
            )
        if _EXIT.search(redacted_text):
            return TurnIntent(intent="talk_to_human")
        if context.stage == "offer_slots":
            return TurnIntent(intent="answer", slot=RuleSlotInterpreter().interpret(redacted_text, context.offered))
        return TurnIntent(intent="answer")


# --- Gemini ----------------------------------------------------------------------------------

_SITUATION = {
    None: "No booking is in progress.",
    "ask_name": "A booking is in progress. The assistant just asked the caller for their first and last name.",
    "ask_dob": "A booking is in progress. The assistant just asked the caller for their date of birth.",
    "offer_slots": "A booking is in progress. The assistant just offered these appointment times:\n{options}",
}

_PROMPT = """You are the intent agent of a dental practice's AI front desk.
{situation}

Caller's turn (personal details were removed and replaced by placeholders such
as [PERSON_NAME] or [DATE_OF_BIRTH]): "{text}"

Decide what the caller wants. Reply with ONLY a JSON object:
{{"intent": "book" | "cancel" | "reschedule" | "faq" | "answer" | "talk_to_human",
  "appointment_reason": {reasons},
  "slot": null or {{"action": "choose" | "decline" | "unclear",
                    "option": <number of the chosen time, or null>,
                    "weekday": "monday".."friday" or null,
                    "part_of_day": "morning" | "afternoon" | null,
                    "later": true | false}}}}

- "answer": the caller is answering the assistant's question (a placeholder
  like [PERSON_NAME] or [DATE_OF_BIRTH] in the turn is an answer). Only when a
  booking is in progress.
- "faq": a question about the practice (hours, insurance, location, prices,
  services), even in the middle of a booking.
- "talk_to_human": the caller asks for a person, or wants to stop.
- "book": a new appointment. "cancel" / "reschedule": an existing one.
- "appointment_reason": what the visit is for; "general" if not said.
- "slot": only when times were offered and intent is "answer". "choose" only
  if the caller clearly accepts ONE listed time; "decline" if they want other
  times, with the weekday / part of day / later they prefer, if said;
  "unclear" otherwise. Never pick a time that is not listed."""


def _parse_intent(response, context: DialogContext) -> TurnIntent:
    from src.guards.model_chain import parse_model_json

    data = parse_model_json(getattr(response, "text", None))
    intent = data.get("intent")
    if intent not in INTENTS:
        raise ValueError(f"unexpected intent: {intent!r}")
    # Keep the answer consistent with where the call is.
    if context.stage is None and intent == "answer":
        intent = "faq"  # nothing was asked: treat it as a question
    if context.stage is not None and intent == "book":
        intent = "answer"  # already booking: "I want a cleaning" again is not a second booking
    slot = None
    if context.stage == "offer_slots" and intent == "answer":
        slot = slot_answer_from_model(data.get("slot"), context.offered)
    return TurnIntent(
        intent=intent,
        appointment_reason=normalize_reason(data.get("appointment_reason")),
        slot=slot,
    )


class GeminiIntentRouter:
    def __init__(self, client, models: list[str], fallback: IntentRouter | None = None) -> None:
        self._client = client
        self._models = models
        self._fallback = fallback or RuleIntentRouter()

    def route(self, redacted_text: str, guard: GuardDecision, context: DialogContext) -> TurnIntent:
        return self.try_model(redacted_text, context) or self.fallback_route(redacted_text, guard, context)

    def fallback_route(self, redacted_text: str, guard: GuardDecision, context: DialogContext) -> TurnIntent:
        return self._fallback.route(redacted_text, guard, context)

    def try_model(self, redacted_text: str, context: DialogContext) -> TurnIntent | None:
        """The model's decision, or None when every model failed (already
        recorded as a fallback). Needs no Guard decision — only the rules
        fallback does — so the orchestrator can run it at the same time as
        the Guard (KNOWN_GAPS §16)."""
        from src.guards.model_chain import AllModelsFailed, generate_with_fallback

        options = "\n".join(f"{i}. {slot.spoken()}" for i, slot in enumerate(context.offered, start=1))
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
            return replace(intent, decided_by=model)
        except AllModelsFailed:
            return None


def get_intent_router(settings) -> IntentRouter:
    """Gemini (the scheduler's pinned models) when a project is configured,
    the rules otherwise — same is_configured_for_gcp pattern as get_guard."""
    if settings.is_configured_for_gcp:
        from google import genai  # deferred import

        from src.guards.model_chain import model_chain

        client = genai.Client(vertexai=True, project=settings.gcp_project_id, location=settings.gemini_location)
        return GeminiIntentRouter(client, model_chain(settings.model_scheduler, settings.model_scheduler_fallback))
    return RuleIntentRouter()
