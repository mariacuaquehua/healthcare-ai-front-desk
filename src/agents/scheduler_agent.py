"""
Phase 5 — Multi-agent orchestration (Scheduler Agent).
Phase 7 adds the Post-Guard (see src/guards/post_guard.py) as the last stop
before returning any response — see _finalize() below.

Explicit design decision (see ADR-012 in the blueprint): the Guard NEVER
lives inside the LLM's tool loop. Redactor -> GuardModel run BEFORE the
orchestrating agent is invoked, deterministically and outside its decision
scope. If the Scheduler's LLM could "decide" to skip the Guard, the Guard
would stop being the last line of defense the blueprint describes
(Reception / Scheduler / Guard, Phase 0 of the PearlDesk case). This mirrors
the case's 3-agent architecture: there is no real-time voice Reception agent
here (out of scope for this portfolio, see the PRD's "Out of Scope"), but the
Guard-before-agent order is preserved all the same — and the Post-Guard runs
AFTER the agent composes a response, with the same logic: no branch
(emergency, FAQ, booking) returns text to the caller without first going
through _finalize().

Same Fake/Real pattern as src/guards/ and src/rag/: `SchedulerOrchestrator`
is the interface; `FakeSchedulerOrchestrator` chains the existing Fake
components without calling any LLM (deterministic, for tests/CI);
`ADKSchedulerOrchestrator` uses real google-adk for the FAQ turn (composing
the answer from the retrieved chunks) and keeps real booking as an explicit
stub until Phase 8 (real PMS).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Literal, Protocol

from src.booking.consent import ConsentGate
from src.booking.policy import (  # noqa: F401 — re-exported: tests and callers import them from here
    SMS_DELIVERY,
    book_for_caller,
    booking_idempotency_key,
    booking_response_text,
    classify_appointment_reason,
)
from src.booking.scheduling import BookingWriter
from src.guards.guard_model import GuardModel
from src.guards.post_guard import PostGuard
from src.guards.redaction import Redactor
from src.observability.cost import record_usage_from_response
from src.observability.fallbacks import DETERMINISTIC, record_fallback
from src.rag.embedder import Embedder
from src.rag.practice_brain import PracticeBrainWriter

logger = logging.getLogger("healthcare_ai_front_desk.agents")


@dataclass(frozen=True)
class TurnResult:
    redacted_text: str
    # "handoff": the call was handed to a human before the pipeline ran
    # (INC-131 per-call budget, src/app/call_budget.py).
    route: Literal["emergency", "faq", "booking", "handoff"]
    reason: str
    response_text: str
    sources: list[str]
    orchestrator_backend: str
    booking_confirmation_id: str | None = None
    # sms_sent: the confirmation SMS passed the consent check and was handed
    # to delivery. sms_delivery says what delivery means in this build
    # ("simulated" = nothing reaches the phone, see policy.SMS_DELIVERY).
    sms_sent: bool = False
    sms_delivery: str | None = None
    post_guard_violations: list[str] | None = None
    # INC-123 detection: for a NEW-booking attempt, "completed" (a
    # confirmation exists, new or already booked) or "not_completed"
    # (handed to staff, need callback, unavailable, in progress). None for
    # every other turn, cancel/reschedule included. booking_path says who
    # booked: "mcp_agent" or "deterministic". turn_telemetry carries both, and
    # infra/monitoring.tf alerts when the completion rate drops.
    booking_outcome: str | None = None
    booking_path: str | None = None


def _booking_outcome(action: str, confirmation_id: str | None) -> str | None:
    if action != "book":
        return None
    return "completed" if confirmation_id else "not_completed"


class SchedulerOrchestrator(Protocol):
    def handle_turn(
        self,
        practice_id: str,
        caller_text: str,
        caller_phone_number: str | None = None,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = True,
    ) -> TurnResult: ...


BookingAction = Literal["book", "reschedule", "cancel"]

# The Guard's "booking" route covers schedule, reschedule AND cancel, so the
# booking branch must tell them apart before writing anything. Checked in
# this order: if a cancel or reschedule signal appears at all, the turn is
# never treated as a new booking — wrongly creating an appointment for a
# caller who asked to cancel is worse than handing a booking request to staff.
_CANCEL_PATTERN = re.compile(
    r"\b(cancel\w*|call(ing)? off|can'?t make it|won'?t (be able to )?make it|not (be )?coming)\b",
    re.IGNORECASE,
)
_RESCHEDULE_PATTERN = re.compile(
    r"\b(reschedul\w*|re-schedul\w*|move|moving|change|push(ed)? back|different (day|time|date))\b",
    re.IGNORECASE,
)


def classify_booking_action(text: str) -> BookingAction:
    if _CANCEL_PATTERN.search(text):
        return "cancel"
    if _RESCHEDULE_PATTERN.search(text):
        return "reschedule"
    return "book"


_STAFF_HANDOFF_RESPONSES: dict[BookingAction, str] = {
    "cancel": (
        "I can't cancel appointments automatically yet, so I haven't changed anything on your "
        "schedule. Let me connect you with a staff member who can cancel it for you."
    ),
    "reschedule": (
        "I can't move appointments automatically yet, so I haven't changed anything on your "
        "schedule. Let me connect you with a staff member who can find you a new time."
    ),
}


def _handle_booking(
    *,
    practice_id: str,
    caller_text: str,
    caller_phone_number: str | None,
    booking_writer: BookingWriter,
    consent_gate: ConsentGate,
) -> tuple[str, str | None, bool, BookingAction]:
    """Booking-branch logic shared by Fake and ADK.

    Cancel and reschedule requests are handed off to staff and NEVER write an
    appointment: there is no PMS cancel/update integration yet, and creating a
    booking for a caller who asked to cancel is the worst possible outcome.

    A new booking is written idempotently (INC-104) and, only if there is
    'informational' consent on file for that number, the confirmation is sent
    by SMS (INC-138/ADR-010) — the appointment is written even if the SMS
    cannot be sent; they are two independent steps."""
    action = classify_booking_action(caller_text)
    if action != "book":
        logger.info("booking_action=%s handed off to staff, no appointment written", action)
        return _STAFF_HANDOFF_RESPONSES[action], None, False, action
    response_text, confirmation_id, sms_sent = _deterministic_book(
        practice_id=practice_id,
        caller_text=caller_text,
        caller_phone_number=caller_phone_number,
        booking_writer=booking_writer,
        consent_gate=consent_gate,
    )
    return response_text, confirmation_id, sms_sent, action


def _deterministic_book(
    *,
    practice_id: str,
    caller_text: str,
    caller_phone_number: str | None,
    booking_writer: BookingWriter,
    consent_gate: ConsentGate,
) -> tuple[str, str | None, bool]:
    """A new booking without any model: keyword reason, ledger-backed write,
    consent-gated SMS. Used by the Fake orchestrator and as the ADK booking
    agent's last fallback — safe to run after a failed agent attempt because
    the same patient + reason maps to the same idempotency key (ADR-029)."""
    outcome = book_for_caller(
        practice_id=practice_id,
        caller_phone_number=caller_phone_number,
        reason=classify_appointment_reason(caller_text),
        booking_writer=booking_writer,
    )
    sms_sent = bool(
        outcome.status == "booked"
        and caller_phone_number
        and consent_gate.has_consent(caller_phone_number, consent_type="informational")
    )
    return booking_response_text(outcome, sms_sent), outcome.confirmation_id, sms_sent


def _finalize(
    *,
    post_guard: PostGuard,
    redacted_text: str,
    route: Literal["emergency", "faq", "booking"],
    reason: str,
    raw_response_text: str,
    sources: list[str],
    orchestrator_backend: str,
    channel: Literal["voice", "sms"],
    is_first_turn: bool,
    booking_confirmation_id: str | None = None,
    sms_sent: bool = False,
    booking_outcome: str | None = None,
    booking_path: str | None = None,
) -> TurnResult:
    """Single exit point of handle_turn in both orchestrators — NO branch
    builds a TurnResult directly; all of them go through here, so it is
    impossible to return a response without passing the Post-Guard."""
    decision = post_guard.review(raw_response_text, channel=channel, is_first_turn=is_first_turn)
    return TurnResult(
        redacted_text=redacted_text,
        route=route,
        reason=reason,
        response_text=decision.final_text,
        sources=sources,
        orchestrator_backend=orchestrator_backend,
        booking_confirmation_id=booking_confirmation_id,
        sms_sent=sms_sent,
        sms_delivery=SMS_DELIVERY if sms_sent else None,
        post_guard_violations=decision.violations,
        booking_outcome=booking_outcome,
        booking_path=booking_path,
    )


class FakeSchedulerOrchestrator:
    """Chains Redactor -> GuardModel -> (RAG search | booking stub) ->
    Post-Guard with no LLM involved. Deterministic: same input, same output —
    used in tests and in CI (Phase 10 eval harness)."""

    def __init__(
        self,
        redactor: Redactor,
        guard: GuardModel,
        embedder: Embedder,
        writer: PracticeBrainWriter,
        booking_writer: BookingWriter,
        consent_gate: ConsentGate,
        post_guard: PostGuard,
        top_k: int = 3,
    ) -> None:
        self._redactor = redactor
        self._guard = guard
        self._embedder = embedder
        self._writer = writer
        self._booking_writer = booking_writer
        self._consent_gate = consent_gate
        self._post_guard = post_guard
        self._top_k = top_k

    def handle_turn(
        self,
        practice_id: str,
        caller_text: str,
        caller_phone_number: str | None = None,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = True,
    ) -> TurnResult:
        redacted = self._redactor.redact(caller_text)
        decision = self._guard.classify(redacted)

        if decision.emergency:
            return _finalize(
                post_guard=self._post_guard,
                redacted_text=redacted,
                route="emergency",
                reason=decision.reason,
                raw_response_text=(
                    "I'm connecting you with a member of our clinical team right now. "
                    "Please stay on the line."
                ),
                sources=[],
                orchestrator_backend=type(self).__name__,
                channel=channel,
                is_first_turn=is_first_turn,
            )

        if decision.route == "booking":
            response_text, confirmation_id, sms_sent, action = _handle_booking(
                practice_id=practice_id,
                caller_text=redacted,
                caller_phone_number=caller_phone_number,
                booking_writer=self._booking_writer,
                consent_gate=self._consent_gate,
            )
            return _finalize(
                post_guard=self._post_guard,
                redacted_text=redacted,
                route="booking",
                reason=f"{decision.reason}; booking_action={action}",
                raw_response_text=response_text,
                sources=[],
                orchestrator_backend=type(self).__name__,
                channel=channel,
                is_first_turn=is_first_turn,
                booking_confirmation_id=confirmation_id,
                sms_sent=sms_sent,
                booking_outcome=_booking_outcome(action, confirmation_id),
                booking_path="deterministic" if action == "book" else None,
            )

        [query_embedding] = self._embedder.embed([redacted])
        hits = self._writer.search(practice_id, query_embedding, self._top_k)
        if not hits:
            response_text = "I don't have an approved answer for that yet — let me get you a human."
        else:
            response_text = hits[0].chunk_text
        return _finalize(
            post_guard=self._post_guard,
            redacted_text=redacted,
            route="faq",
            reason=decision.reason,
            raw_response_text=response_text,
            sources=[hit.source_uri for hit in hits],
            orchestrator_backend=type(self).__name__,
            channel=channel,
            is_first_turn=is_first_turn,
        )


class ADKSchedulerOrchestrator:
    """Real: Redactor -> GuardModel run just as deterministically as in
    FakeSchedulerOrchestrator (see the module docstring — the Guard never
    enters the agent loop). Two google.adk LlmAgents run after it:

    - FAQ: composes an answer from the already retrieved chunks — it never
      invents data outside them (explicit instruction below).
    - Booking (ADR-033): a new-booking request goes to an agent whose tools
      are the FastMCP server's, reached over the MCP protocol (McpToolset,
      Streamable HTTP on loopback). The deterministic gates still run first:
      emergencies, cancel/reschedule (ADR-025) and missing callback numbers
      never reach the agent. Consent and idempotency are enforced inside the
      tools. The caller hears a sentence built from the TOOL RESULTS, not
      the model's prose. If the agent fails, the deterministic path books
      instead — safe, because the same patient + reason is the same ledger
      key (ADR-029), so it cannot double-book.

    The Post-Guard runs the same way for all three branches, via _finalize()."""

    _BOOKING_INSTRUCTION = (
        "You schedule dental appointments for the caller. The caller's identity "
        "is handled by the tools: never ask for, repeat or mention phone numbers "
        "or personal details. Steps: (1) call book_appointment exactly once, "
        "with the appointment_reason that best matches the caller's request "
        "('general' if none fits). (2) If its status is 'booked', call "
        "send_appointment_confirmation_sms with the returned confirmation_id. "
        "(3) If its status is in_progress, unavailable, need_callback or "
        "missing_call_context, call escalate_to_human with a short reason. Then "
        "reply with the single word DONE. Never give clinical advice."
    )

    # Same value in Runner(app_name=...) and create_session_sync(app_name=...):
    # if they differ, ADK cannot find the session.
    _APP_NAME = "healthcare_ai_front_desk"

    _INSTRUCTION = (
        "You are the front-desk assistant for a healthcare practice. Answer the "
        "caller's question using ONLY the approved practice information given to "
        "you below. If the information doesn't answer the question, say you don't "
        "know and offer to connect them with staff. Never give clinical advice."
    )

    def __init__(
        self,
        redactor: Redactor,
        guard: GuardModel,
        embedder: Embedder,
        writer: PracticeBrainWriter,
        booking_writer: BookingWriter,
        consent_gate: ConsentGate,
        post_guard: PostGuard,
        model: str = "gemini-3.8-flash",  # overridden in production by settings.model_scheduler
        top_k: int = 3,
        fallback_model: str | None = None,  # INC-123, settings.model_scheduler_fallback
        mcp_server_url: str | None = None,  # ADR-033; None = no booking agent (deterministic booking)
    ) -> None:
        # Deferred import: google-adk is not loaded if this class is unused
        # (see get_orchestrator() below). API verified against ADK Python 2.x:
        # LlmAgent lives in google.adk.agents and runs via Runner +
        # InMemorySessionService.
        from google.adk.agents import LlmAgent
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService

        self._redactor = redactor
        self._guard = guard
        self._embedder = embedder
        self._writer = writer
        self._booking_writer = booking_writer
        self._consent_gate = consent_gate
        self._post_guard = post_guard
        self._top_k = top_k

        # INC-123: one agent + runner per pinned model, tried in order. The
        # LlmAgent's model is fixed at construction, so the warm fallback is
        # a second, already-built runner rather than a model swap mid-turn.
        self._session_service = InMemorySessionService()
        self._mcp_server_url = mcp_server_url
        self._models = [model] + ([fallback_model] if fallback_model and fallback_model != model else [])
        self._runners: list[tuple[str, object]] = []
        for model_name in self._models:
            agent = LlmAgent(
                name="faq_responder",
                model=model_name,
                description="Answers approved practice FAQs from retrieved context.",
                instruction=self._INSTRUCTION,
            )
            runner = Runner(agent=agent, app_name=self._APP_NAME, session_service=self._session_service)
            self._runners.append((model_name, runner))

    async def _run_booking_agent_async(
        self, model_name: str, practice_id: str, caller_phone_number: str, caller_text: str
    ) -> tuple[dict, bool]:
        """One booking-agent run over MCP. Returns (book_appointment's
        structured result, whether the SMS tool reported sent). Raises if the
        model never produced a usable book_appointment result, so the caller
        moves down the fallback chain.

        The toolset, agent and runner are built PER TURN and closed at the
        end: the caller's identity travels as static headers on this turn's
        MCP connection only (never in the prompt), and no MCP session is
        shared between callers or event loops."""
        import uuid

        from google.adk.agents import LlmAgent
        from google.adk.runners import Runner
        from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
        from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
        from google.genai import types

        from src.mcp_server.server import CALLER_PHONE_HEADER, PRACTICE_HEADER

        toolset = McpToolset(
            connection_params=StreamableHTTPConnectionParams(
                url=self._mcp_server_url,
                headers={PRACTICE_HEADER: practice_id, CALLER_PHONE_HEADER: caller_phone_number},
                timeout=5.0,
            ),
            tool_filter=["book_appointment", "send_appointment_confirmation_sms", "escalate_to_human"],
        )
        try:
            agent = LlmAgent(
                name="booking_agent",
                model=model_name,
                description="Books appointments through the practice's MCP tools.",
                instruction=self._BOOKING_INSTRUCTION,
                tools=[toolset],
            )
            runner = Runner(agent=agent, app_name=self._APP_NAME, session_service=self._session_service)
            session_id = f"booking-{uuid.uuid4()}"
            await self._session_service.create_session(
                app_name=self._APP_NAME, user_id=practice_id, session_id=session_id
            )
            message = types.Content(role="user", parts=[types.Part(text=f"Caller request: {caller_text}")])

            booking: dict | None = None
            sms_sent = False
            async for event in runner.run_async(user_id=practice_id, session_id=session_id, new_message=message):
                if getattr(event, "usage_metadata", None) is not None:
                    record_usage_from_response(model_name, event, prompt_text=caller_text, output_text="")
                for response in event.get_function_responses() or []:
                    payload = (response.response or {}).get("structuredContent") or {}
                    if response.name == "book_appointment" and payload.get("status"):
                        booking = payload
                    elif response.name == "send_appointment_confirmation_sms":
                        sms_sent = bool(payload.get("sent"))
            if booking is None:
                raise ValueError("booking agent produced no book_appointment result")
            return booking, sms_sent
        finally:
            try:
                await toolset.close()
            except Exception:  # noqa: BLE001 — closing must never fail the turn
                logger.warning("Could not close the MCP toolset cleanly", exc_info=True)

    def _book_with_agent(
        self, practice_id: str, caller_phone_number: str, caller_text: str
    ) -> tuple[str, str | None, bool, str]:
        """ADR-033 + ADR-030: booking agent on the pinned primary, then on the
        pinned fallback, then the deterministic path. Every step down is a
        recorded model_fallback (component=booking_agent). Returns (text,
        confirmation_id, sms_sent, path) — path is who actually booked:
        "mcp_agent" or "deterministic"."""
        import asyncio

        from src.booking.policy import BookingOutcome

        for index, model_name in enumerate(self._models):
            try:
                booking, sms_sent = asyncio.run(
                    self._run_booking_agent_async(model_name, practice_id, caller_phone_number, caller_text)
                )
                if booking["status"] not in ("booked", "already_booked", "in_progress", "unavailable", "need_callback"):
                    raise ValueError(f"unusable booking status: {booking['status']}")
                outcome = BookingOutcome(
                    status=booking["status"], reason=booking.get("reason", "general"),
                    confirmation_id=booking.get("confirmation_id"),
                )
                return booking_response_text(outcome, sms_sent), outcome.confirmation_id, sms_sent, "mcp_agent"
            except Exception as exc:  # noqa: BLE001 — any failure moves down the chain
                next_model = self._models[index + 1] if index + 1 < len(self._models) else DETERMINISTIC
                record_fallback(component="booking_agent", from_model=model_name, to_model=next_model, error=exc)
        text, confirmation_id, sms_sent = _deterministic_book(
            practice_id=practice_id,
            caller_text=caller_text,
            caller_phone_number=caller_phone_number,
            booking_writer=self._booking_writer,
            consent_gate=self._consent_gate,
        )
        return text, confirmation_id, sms_sent, "deterministic"

    def _run_faq_agent(self, model_name: str, runner, practice_id: str, prompt: str) -> str:
        """One ADK run. Raises on error or on an empty final answer, so the
        caller moves to the next model."""
        # NOTE: simplified synchronous call for this validation surface —
        # ADK's real Runner is asynchronous (run_async); production should
        # use that path instead of this wrapper. API verified against
        # google-adk 2.16.1.
        import uuid

        from google.genai import types

        # A NEW session per turn, never session_id=practice_id: a session
        # shared per practice would mix one patient's history into the
        # context of the next patient's answer (a PHI leak) and grow
        # without bound. Each turn is already independent (see the
        # simulator); real multi-turn needs a per-call id.
        session_id = f"turn-{uuid.uuid4()}"
        self._session_service.create_session_sync(app_name=self._APP_NAME, user_id=practice_id, session_id=session_id)
        message = types.Content(role="user", parts=[types.Part(text=prompt)])

        response_text = ""
        for event in runner.run(user_id=practice_id, session_id=session_id, new_message=message):
            # INC-131: ADK events carry the model's usage_metadata.
            if getattr(event, "usage_metadata", None) is not None:
                record_usage_from_response(model_name, event, prompt_text=prompt, output_text="")
            # event.content is a types.Content, not a str: extract the text
            # of the final response before handing it to the Post-Guard.
            if event.is_final_response() and event.content and event.content.parts:
                text = "".join(part.text or "" for part in event.content.parts).strip()
                if text:
                    response_text = text
        if not response_text:
            raise ValueError("ADK run produced no final response text")
        return response_text

    def _compose_faq_answer(self, practice_id: str, prompt: str) -> str:
        """INC-123: pinned primary -> pinned fallback -> static staff handoff.
        Every step down is recorded; a failure never turns into a 500."""
        for index, (model_name, runner) in enumerate(self._runners):
            try:
                return self._run_faq_agent(model_name, runner, practice_id, prompt)
            except Exception as exc:  # noqa: BLE001 — any failure moves down the chain
                next_model = self._runners[index + 1][0] if index + 1 < len(self._runners) else DETERMINISTIC
                record_fallback(component="scheduler", from_model=model_name, to_model=next_model, error=exc)
        return "Let me get you a human for that."

    def handle_turn(
        self,
        practice_id: str,
        caller_text: str,
        caller_phone_number: str | None = None,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = True,
    ) -> TurnResult:
        redacted = self._redactor.redact(caller_text)
        decision = self._guard.classify(redacted)

        if decision.emergency:
            return _finalize(
                post_guard=self._post_guard,
                redacted_text=redacted,
                route="emergency",
                reason=decision.reason,
                raw_response_text=(
                    "I'm connecting you with a member of our clinical team right now. "
                    "Please stay on the line."
                ),
                sources=[],
                orchestrator_backend=type(self).__name__,
                channel=channel,
                is_first_turn=is_first_turn,
            )

        if decision.route == "booking":
            action = classify_booking_action(redacted)
            if action == "book" and caller_phone_number and self._mcp_server_url:
                # ADR-033: only a new booking WITH a callback number reaches
                # the MCP booking agent; every other case stays deterministic.
                response_text, confirmation_id, sms_sent, booking_path = self._book_with_agent(
                    practice_id, caller_phone_number, redacted
                )
            else:
                response_text, confirmation_id, sms_sent, action = _handle_booking(
                    practice_id=practice_id,
                    caller_text=redacted,
                    caller_phone_number=caller_phone_number,
                    booking_writer=self._booking_writer,
                    consent_gate=self._consent_gate,
                )
                booking_path = "deterministic"
            return _finalize(
                post_guard=self._post_guard,
                redacted_text=redacted,
                route="booking",
                reason=f"{decision.reason}; booking_action={action}; booking_path={booking_path}",
                raw_response_text=response_text,
                sources=[],
                orchestrator_backend=type(self).__name__,
                channel=channel,
                is_first_turn=is_first_turn,
                booking_confirmation_id=confirmation_id,
                sms_sent=sms_sent,
                booking_outcome=_booking_outcome(action, confirmation_id),
                booking_path=booking_path if action == "book" else None,
            )

        [query_embedding] = self._embedder.embed([redacted])
        hits = self._writer.search(practice_id, query_embedding, self._top_k)
        if not hits:
            response_text = "I don't have an approved answer for that yet — let me get you a human."
            sources: list[str] = []
        else:
            context = "\n".join(f"- {hit.chunk_text} (source: {hit.source_uri})" for hit in hits)
            prompt = f"Caller question: {redacted}\n\nApproved practice information:\n{context}"
            response_text = self._compose_faq_answer(practice_id, prompt)
            sources = [hit.source_uri for hit in hits]

        return _finalize(
            post_guard=self._post_guard,
            redacted_text=redacted,
            route="faq",
            reason=decision.reason,
            raw_response_text=response_text,
            sources=sources,
            orchestrator_backend=type(self).__name__,
            channel=channel,
            is_first_turn=is_first_turn,
        )


def get_orchestrator(
    settings,
    redactor: Redactor,
    guard: GuardModel,
    embedder: Embedder,
    writer: PracticeBrainWriter,
    booking_writer: BookingWriter,
    consent_gate: ConsentGate,
    post_guard: PostGuard,
) -> SchedulerOrchestrator:
    """Factory: real only if a project_id is configured, same
    is_configured_for_gcp pattern used in get_redactor/get_guard/get_embedder/get_writer."""
    if settings.is_configured_for_gcp:
        return ADKSchedulerOrchestrator(
            redactor,
            guard,
            embedder,
            writer,
            booking_writer,
            consent_gate,
            post_guard,
            model=settings.model_scheduler,  # MODEL_SCHEDULER pin, not the constructor default
            fallback_model=settings.model_scheduler_fallback,
            mcp_server_url=settings.mcp_server_url if settings.booking_agent_enabled else None,
        )
    return FakeSchedulerOrchestrator(redactor, guard, embedder, writer, booking_writer, consent_gate, post_guard)
