"""
The nodes of the front desk graph and the functions that route between
them.

Every node is `node(state, turn, services) -> partial state`: it reads
the checkpointed state, the turn's private context and the injected
services, and returns only the keys it changed.
front_desk_agent/agent.py binds the last two and wires the edges.

Order, and why it is not up to a model (ADR-012):

    redact -> screen -> triage_router
      -> emergency? -> urgency
      -> blocked?   -> human_handoff
      -> otherwise  -> classify_intent -> receptionist (questions)
                                       -> scheduler (everything else)
                                       -> privacy_refusal (others' data)
    every path -> post_guard -> END
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import logging
import re
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Literal

from langchain_core.messages import AIMessage, HumanMessage

from front_desk_agent.utils.prompts import (
    EMERGENCY_TEXT,
    FAREWELL_TEXTS,
    HANDOFF_REQUESTED_TEXT,
    NO_APPROVED_ANSWER_TEXT,
    PRIVACY_NEXT_TEXT,
    PRIVACY_REFUSAL_TEXT,
    SCREENED_TEXT,
    STAFF_HANDOFF_TEXTS,
)
from front_desk_agent.utils.services import Services
from front_desk_agent.utils.state import (
    FrontDeskState,
    TurnContext,
    dialog_from_state,
    dialog_to_state,
    intent_from_state,
    intent_to_state,
)
from src.agents.intent_router import DialogContext, RuleIntentRouter, TurnIntent
from src.booking.identity import (
    describe_birth_date_answer,
    find_date_of_birth,
    introduces_patient,
    log_birth_date_step,
    mask_date_of_birth,
    mask_introduced_names,
)
from src.booking.patient_code import CODE_LABEL, mask_patient_code, read_typed_code
from src.booking.policy import SMS_DELIVERY
from src.guards.guard_model import GuardDecision
from src.guards.privacy import find_privacy_request
from src.observability.timings import timed

logger = logging.getLogger("healthcare_ai_front_desk.agents")

DEFAULT_PRACTICE_ID = "demo-practice"

# ADR-041: the intent agent's model call runs here while the
# Guard runs on the request thread. Shared by every turn of the
# instance.
_INTENT_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="intent")

# A turn with nothing left to read once who the caller is has been
# hidden: labels and punctuation, not one other word.
_ONLY_IDENTITY = re.compile(r"[\s.,!]*(?:\[(?:PATIENT_CODE|PERSON_NAME|DATE_OF_BIRTH)\][\s.,!]*)+")

Route = Literal["emergency", "faq", "booking", "handoff", "privacy"]


@dataclass(frozen=True)
class TurnResult:
    """What one turn returns to the caller's channel, plus its
    telemetry."""

    redacted_text: str
    # "handoff": the call goes to a person: its budget ran out before
    # the graph ran (INC-4), the caller asked, or the prompt screen
    # blocked it.
    route: Route
    reason: str
    response_text: str
    sources: list[str]
    orchestrator_backend: str
    booking_confirmation_id: str | None = None
    # sms_sent: the consent check passed and the text was handed to
    # delivery. sms_delivery says what delivery means in this build
    # ("simulated" = nothing reaches the phone, see
    # policy.SMS_DELIVERY).
    sms_sent: bool = False
    sms_delivery: str | None = None
    post_guard_violations: list[str] | None = None
    # INC-3 detection, on every turn of a new booking: "completed" once
    # a confirmation exists, else "not_completed". None on every other
    # turn.
    booking_outcome: str | None = None
    booking_path: str | None = None
    # The dialog step (ask_code, offer, booked, ...): a label, never
    # caller data.
    booking_step: str | None = None
    # The intent agent's decision and who made it (a pinned model or
    # "rules").
    intent: str | None = None
    intent_decided_by: str | None = None
    booking_tools: str | None = None
    # The reply says goodbye: the channel hangs up after it. Never true
    # for an emergency or when a person takes over.
    end_call: bool = False
    # The caller is being asked for the patient code: a phone channel
    # listens to the keypad too.
    asks_patient_code: bool = False
    # The same, for the name and birth date: the code is still
    # accepted on the keypad.
    asks_identity: bool = False


def _draft(route: Route, reason: str, text: str, **extra: Any) -> dict[str, Any]:
    """The reply before the Post-Guard: TurnResult fields plus
    `model_written` (True only when a model composed the text) and,
    optionally, `follow_up`: fixed text said after it, such as the
    booking's question. It stays apart so the output redaction, meant
    for the model's words, does not remove the offered times."""
    return {
        "route": route,
        "reason": reason,
        "text": text,
        "sources": [],
        "model_written": False,
        **extra,
    }


# --- nodes ------------------------------------------------------------


def redact(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Remove PII/PHI from the caller's turn before any model, log or
    checkpoint sees it, and clear the previous turn's decisions."""
    with timed("redact"):
        stage = (state.get("booking") or {}).get("stage")
        # The code goes first: the redactor may take it for a phone.
        spoken = mask_patient_code(turn.raw_text or "", asked=stage == "ask_code")
        redacted = services.redactor.redact(spoken) if spoken else ""
        # The redactor may miss a name in speech without punctuation.
        redacted = mask_introduced_names(redacted)
        # The redactor may not know a spoken date ("three fourteen
        # ninety"); the booking's own reader does. Callers may give it
        # at any moment before they are identified. After that, a date
        # is about the appointment.
        if stage not in ("offer_slots", "confirm"):
            redacted = mask_date_of_birth(redacted, date.today())
    if stage == "ask_identity" and not turn.keypad_digits:
        # Logged here, before the intent agent, which may take the
        # answer for something else.
        log_birth_date_step(
            "answered",
            **describe_birth_date_answer(turn.raw_text or "", date.today()),
            hidden="[DATE_OF_BIRTH]" in redacted,
        )
    if turn.keypad_digits:
        redacted = f"{redacted} {CODE_LABEL}".strip()
    # Studio puts the typed text in `messages`: reuse its id, so the
    # redacted message replaces the raw one instead of following it.
    last = (state.get("messages") or [None])[-1]
    message_id = last.id if isinstance(last, HumanMessage) else None
    return {
        "practice_id": state.get("practice_id") or DEFAULT_PRACTICE_ID,
        "channel": state.get("channel") or "voice",
        "is_first_turn": bool(state.get("is_first_turn")),
        "messages": [HumanMessage(content=redacted, id=message_id)],
        "redacted_text": redacted,
        "screening": None,
        "guard": None,
        "intent": None,
        "draft": None,
        "result": None,
    }


def screen(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Check the redacted turn for prompt injection before any model
    reads it."""
    with timed("screen"):
        decision = services.screen.check_prompt(state["redacted_text"])
    return {"screening": asdict(decision)}


def _says_birth_date(turn: TurnContext) -> bool:
    """True if the turn has a birth date. Read from the raw turn: while
    the code is asked, a date may have been hidden as one. A code said
    aloud ("four oh seven one...") is not a date."""
    without_code = mask_patient_code(turn.raw_text or "", asked=False)
    return find_date_of_birth(without_code, date.today()) is not None


def _is_only_identity(state: FrontDeskState) -> bool:
    """True if the caller was asked who they are and said only that."""
    stage = (state.get("booking") or {}).get("stage")
    return stage in ("ask_code", "ask_identity") and bool(
        _ONLY_IDENTITY.fullmatch(state["redacted_text"])
    )


def triage_router(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Safety triage: is this an emergency? Never a diagnosis; when in
    doubt, escalate. The rules read the original words of every turn
    first, and an emergency they find goes to the clinical team at once:
    no model can overrule it. The model then looks for the ones the
    rules do not know. It never reads a turn the screen blocked, nor one
    that is only the caller's hidden code, name or birth date."""
    redacted = state["redacted_text"]
    with timed("guard.rules"):
        by_rules = services.rule_guard.classify(turn.raw_text or redacted)
    if by_rules.emergency or state["screening"]["blocked"] or _is_only_identity(state):
        return {"guard": asdict(by_rules)}
    try_model = getattr(services.intent_router, "try_model", None)
    if services.parallel_guard_and_intent and try_model is not None:
        # Starts now, used only if this turn is not an emergency.
        context = DialogContext.of(dialog_from_state(state.get("booking")))
        turn.early_intent = _INTENT_POOL.submit(
            contextvars.copy_context().run, try_model, redacted, context
        )
    with timed("guard"):
        decision = services.guard.classify(redacted)
    return {"guard": asdict(decision)}


def urgency(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Escalate an emergency to a person now, ending any
    booking in progress (INC-2). Fixed text: nothing here assesses the
    symptom."""
    turn.remember_caller(None)
    return {
        "booking": None,
        "draft": _draft("emergency", state["guard"]["reason"], EMERGENCY_TEXT),
    }


def human_handoff(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Hand a turn the prompt screen blocked to a person."""
    turn.remember_caller(None)
    reason = f"screen: {state['screening']['reason']}"
    logger.warning(
        "prompt blocked",
        extra={"fields": {"event": "prompt_blocked", "reason": state["screening"]["reason"]}},
    )
    return {"booking": None, "draft": _draft("handoff", reason, SCREENED_TEXT)}


def classify_intent(
    state: FrontDeskState, turn: TurnContext, services: Services
) -> dict[str, Any]:
    """Decide what the caller wants (book, cancel, reschedule, faq,
    answer, talk_to_human, goodbye, private_data), knowing where the
    call is in a booking. The privacy rules read the original words
    first, and no model can overrule them."""
    redacted = state["redacted_text"]
    guard = GuardDecision(**state["guard"])
    context = DialogContext.of(dialog_from_state(state.get("booking")))
    with timed("intent"):
        if find_privacy_request(turn.raw_text or redacted):
            intent = TurnIntent(intent="private_data")
        elif _is_only_identity(state):  # it answers the question: no model needed
            intent = RuleIntentRouter().route(redacted, guard, context)
        elif turn.early_intent is not None:
            intent = turn.early_intent.result() or services.intent_router.fallback_route(
                redacted, guard, context
            )
        else:
            intent = services.intent_router.route(redacted, guard, context)
    if intent.intent in ("book", "answer") and context.stage in (
        None,
        "ask_reason",
        "ask_code",
        "ask_identity",
    ):
        logger.info(
            "reason read",
            extra={
                "fields": {
                    "event": "reason_step",
                    "reason": intent.appointment_reason,
                    "read_by": intent.reason_by,
                }
            },
        )
    return {"intent": intent_to_state(intent)}


def privacy_refusal(
    state: FrontDeskState, turn: TurnContext, services: Services
) -> dict[str, Any]:
    """Refuse a request for other people's data, by a relative, by
    whoever claims a permission or in bulk. Fixed text, and nothing is
    looked up: the answer is the same whether or not that person is a
    patient. A booking in progress goes on."""
    decided_by = state["intent"]["decided_by"]
    kind = find_privacy_request(turn.raw_text or state["redacted_text"]) or "unknown"
    logger.warning(
        "privacy request refused",
        extra={
            "fields": {
                "event": "privacy_request_refused",
                "kind": kind,
                "decided_by": decided_by,
            }
        },
    )
    dialog = dialog_from_state(state.get("booking"), turn)
    in_progress = dialog is not None and dialog.stage != "wrap_up"
    follow_up = PRIVACY_NEXT_TEXT
    if dialog is not None:
        follow_up = services.booking_flow.resume(dialog, state["channel"] == "voice")
    return {
        "draft": _draft(
            "privacy",
            f"privacy: {kind} ({decided_by})",
            PRIVACY_REFUSAL_TEXT,
            follow_up=follow_up,
            booking_step="privacy_refusal",
            booking_outcome="not_completed" if in_progress else None,
            booking_path="dialog" if in_progress else None,
        )
    }


def receptionist(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Answer a question about the practice from its approved content
    only. In the middle of a booking, then ask the booking's question
    again."""
    question = state["redacted_text"]
    with timed("faq"):
        hits = services.tools.lookup_prep.invoke({
            "practice_id": state["practice_id"],
            "question": question,
        })
        if hits:
            text = services.composer.compose(
                question, [(hit["chunk_text"], hit["source_uri"]) for hit in hits]
            )
            sources = [hit["source_uri"] for hit in hits]
            if services.screen.check_response(text).blocked:
                text, sources = SCREENED_TEXT, []
        else:
            text, sources = NO_APPROVED_ANSWER_TEXT, []

    booking: dict[str, Any] = {}
    dialog = dialog_from_state(state.get("booking"), turn)
    if dialog is not None:
        by_keypad = state["channel"] == "voice"
        booking = {
            "follow_up": services.booking_flow.resume(dialog, by_keypad),
            "booking_outcome": None if dialog.stage == "wrap_up" else "not_completed",
            "booking_path": "dialog",
            "booking_step": "faq_detour",
        }
    reason = f"{state['guard']['reason']}; intent=faq ({state['intent']['decided_by']})"
    return {
        "draft": _draft(
            "faq", reason, text, sources=sources, model_written=bool(sources), **booking
        )
    }


def scheduler(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Run one step of the booking, hand the caller to staff, or say
    goodbye.

    Cancel and reschedule never write an appointment. The dialog's code
    decides identity, eligibility and the time; the
    patient code comes from the phone's keypad, or is typed in a text
    conversation, and is used only here. Without a code, the raw turn is
    read only by the identity extractor. The write needs the caller's
    yes and is idempotent (INC-1), and the SMS needs consent on file
    (INC-5)."""
    intent = intent_from_state(state["intent"])
    flow = services.booking_flow
    dialog = dialog_from_state(state.get("booking"), turn)
    # Booked already: what follows is not a booking attempt.
    closing = dialog is not None and dialog.stage == "wrap_up"
    if closing and intent.intent == "book":
        # Another appointment. It may be for someone else, so the
        # caller is identified again.
        dialog, closing = None, False
    reason = f"{state['guard']['reason']}; intent={intent.intent} ({intent.decided_by})"
    farewell = FAREWELL_TEXTS[state["channel"]]

    if intent.intent in ("cancel", "reschedule"):
        turn.remember_caller(None)
        logger.info("booking_action=%s handed off to staff, no appointment written", intent.intent)
        text = STAFF_HANDOFF_TEXTS[intent.intent]
        return {
            "booking": None,
            "draft": _draft("booking", reason, text, booking_step=f"handoff_{intent.intent}"),
        }
    if intent.intent == "talk_to_human" and dialog is None:
        return {"draft": _draft("handoff", reason, HANDOFF_REQUESTED_TEXT)}
    if intent.intent == "goodbye" and dialog is None:
        # Not a booking attempt: no booking outcome.
        return {
            "draft": _draft("booking", reason, farewell, booking_step="goodbye", end_call=True)
        }

    by_keypad = state["channel"] == "voice"
    patient_code = turn.keypad_digits
    if not by_keypad and not patient_code:
        patient_code = read_typed_code(turn.raw_text or "")
    with timed("booking"):
        if intent.intent == "talk_to_human":
            reply = flow.exit()
        elif intent.intent == "goodbye":
            reply = flow.goodbye(dialog)
        elif dialog is None:
            dialog, reply = flow.start(
                intent.appointment_reason,
                practice_id=state["practice_id"],
                caller_phone_number=turn.caller_phone_number,
                patient_code=patient_code,
                by_keypad=by_keypad,
            )
        else:
            reply = flow.handle(
                dialog,
                practice_id=state["practice_id"],
                raw_text=turn.raw_text or "",
                caller_phone_number=turn.caller_phone_number,
                slot_answer=intent.slot,
                reason=intent.appointment_reason,
                patient_code=patient_code,
                by_keypad=by_keypad,
                says_name=introduces_patient(turn.raw_text or ""),
                says_birth_date=_says_birth_date(turn),
            )

    waiting = None if reply.done else dialog
    turn.remember_caller(waiting)
    return {
        "booking": dialog_to_state(waiting),
        "patient_id": dialog.patient_id or state.get("patient_id"),
        "draft": _draft(
            "booking",
            f"{reason}; booking_step={reply.step}",
            f"{reply.text} {farewell}".strip() if reply.end_call else reply.text,
            end_call=reply.end_call,
            booking_confirmation_id=reply.confirmation_id,
            sms_sent=reply.sms_sent,
            booking_outcome=None if closing else reply.outcome,
            booking_path="dialog",
            booking_step=reply.step,
            booking_tools=flow.tools_transport,
        ),
    }


def post_guard(state: FrontDeskState, turn: TurnContext, services: Services) -> dict[str, Any]:
    """Review the reply (clinical advice, AI disclosure, PHI) before the
    caller gets it. The only node that writes `result`, so no path can
    skip the review."""
    draft = dict(state["draft"])
    text, model_written = draft.pop("text"), draft.pop("model_written")
    follow_up = draft.pop("follow_up", None)
    end_call = draft.pop("end_call", False)
    with timed("post_guard"):
        decision = services.post_guard.review(
            text,
            channel=state["channel"],
            is_first_turn=state["is_first_turn"],
            model_written=model_written,
        )
    final_text = decision.final_text
    if follow_up and decision.approved:
        final_text = f"{final_text} {follow_up}"
    intent = state.get("intent") or {}
    stage = (state.get("booking") or {}).get("stage")
    result = TurnResult(
        **draft,
        redacted_text=state["redacted_text"],
        response_text=final_text,
        orchestrator_backend="LangGraph",
        sms_delivery=SMS_DELIVERY if draft.get("sms_sent") else None,
        post_guard_violations=decision.violations,
        intent=intent.get("intent"),
        intent_decided_by=intent.get("decided_by"),
        # A blocked reply offers a person instead of the goodbye.
        end_call=end_call and decision.approved,
        asks_patient_code=stage == "ask_code",
        asks_identity=stage == "ask_identity",
    )
    return {"result": asdict(result), "messages": [AIMessage(content=final_text)]}


# --- routing (conditional edges) --------------------------------------


def route_after_triage(
    state: FrontDeskState,
) -> Literal["urgency", "human_handoff", "classify_intent"]:
    """Emergency first, whatever else the turn says."""
    if state["guard"]["emergency"]:
        return "urgency"
    if state["screening"]["blocked"]:
        return "human_handoff"
    return "classify_intent"


def route_after_intent(
    state: FrontDeskState,
) -> Literal["receptionist", "scheduler", "privacy_refusal"]:
    """Questions go to the receptionist, the rest to scheduling. A
    request for other people's data reaches neither."""
    if state["intent"]["intent"] == "private_data":
        return "privacy_refusal"
    return "receptionist" if state["intent"]["intent"] == "faq" else "scheduler"
