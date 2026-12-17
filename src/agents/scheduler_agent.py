"""
Phase 5 — Multi-agent orchestration (Scheduler Agent).
Phase 7 adds the Post-Guard (see src/guards/post_guard.py) as the last stop
before returning any response — see _finalize() below.

Explicit design decision (see ADR-012 in the blueprint): the Guard NEVER
lives inside the LLM's tool loop. Redactor -> GuardModel run BEFORE the
orchestrating agent is invoked, deterministically and outside its decision
scope. If the Scheduler's LLM could "decide" to skip the Guard, the Guard
would stop being the last line of defense the blueprint describes
(Reception / Scheduler / Guard, as in the reference case). This mirrors
the reference case's 3-agent architecture: there is no real-time voice Reception agent
here (out of scope for this portfolio, see the PRD's "Out of Scope"), but the
Guard-before-agent order is preserved all the same — and the Post-Guard runs
AFTER the agent composes a response, with the same logic: no branch
(emergency, FAQ, booking) returns text to the caller without first going
through _finalize().

Same Fake/Real pattern as src/guards/ and src/rag/: `SchedulerOrchestrator`
is the interface; `FakeSchedulerOrchestrator` chains the existing Fake
components without calling any LLM (deterministic, for tests/CI);
`ADKSchedulerOrchestrator` uses real google-adk for the FAQ turn (composing
the answer from the retrieved chunks).

Every turn, in both (ADR-038):

    Redactor -> Guard (safety: emergency?) -> intent agent (what does the
    caller want?) -> route: faq | book | answer | cancel/reschedule |
    talk_to_human -> Post-Guard

The intent agent (src/agents/intent_router.py, Gemini on GCP, rules
locally) decides the action, knowing where the call is in a booking. The
booking itself is a multi-turn dialog (src/booking/dialog.py): identify the
caller by name + date of birth (Cloud DLP extracts them), look them up in
the patient registry, offer open times, book the one chosen. Its state
lives in the call session, passed in as `call_state`. The Guard runs on
every turn, so an emergency interrupts a booking; a question in the middle
of one is answered and the dialog picks up where it was.
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import logging
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from src.agents.intent_router import (  # noqa: F401 — classify_booking_action re-exported
    DialogContext,
    IntentRouter,
    RuleIntentRouter,
    TurnIntent,
    classify_booking_action,
)
from src.booking.availability import DemoCalendar, SlotFinder, taken_checker
from src.booking.consent import ConsentGate
from src.booking.dialog import BookingFlow
from src.booking.identity import IdentityExtractor
from src.booking.patients import PatientDirectory, demo_directory
from src.booking.policy import (  # noqa: F401 — re-exported: tests and callers import them from here
    SMS_DELIVERY,
    classify_appointment_reason,
    patient_booking_key,
)
from src.booking.scheduling import BookingWriter
from src.booking.tools import SchedulingTools
from src.guards.guard_model import GuardModel
from src.guards.post_guard import PostGuard
from src.guards.redaction import Redactor
from src.observability.cost import record_usage_from_response
from src.observability.fallbacks import DETERMINISTIC, record_fallback
from src.observability.timings import timed

# KNOWN_GAPS §16: the intent agent's model call runs here while the Guard
# runs on the request thread. Shared by every turn of the instance.
_INTENT_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=16, thread_name_prefix="intent")
from src.rag.embedder import Embedder
from src.rag.practice_brain import PracticeBrainWriter

logger = logging.getLogger("healthcare_ai_front_desk.agents")


@dataclass(frozen=True)
class TurnResult:
    redacted_text: str
    # "handoff": the call was handed to a human — before the pipeline ran
    # (INC-131 per-call budget, src/app/call_budget.py), or because the
    # intent agent heard the caller ask for a person outside a booking.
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
    # INC-123 detection: on every turn of a NEW-booking dialog, "completed"
    # (a confirmation exists, new or already booked) or "not_completed" (the
    # call is still being identified/offered times, or was handed to
    # staff). None for every other turn, cancel/reschedule included.
    # booking_path is "dialog" (ADR-038). turn_telemetry carries both, and
    # infra/monitoring.tf alerts when the per-call completion rate drops.
    booking_outcome: str | None = None
    booking_path: str | None = None
    # ADR-038: which dialog step this turn was (ask_name, offer, booked,
    # handoff_not_found, faq_detour, ...). A label, never caller data.
    booking_step: str | None = None
    # ADR-038: the intent agent's decision (book, faq, answer, ...) and who
    # made it (a pinned model, or "rules"). None on emergency/budget turns.
    intent: str | None = None
    intent_decided_by: str | None = None
    # ADR-040: how this dialog turn reached its scheduling tools ("mcp" on
    # Cloud Run, "local" otherwise). None outside the dialog.
    booking_tools: str | None = None


class CallState(Protocol):
    """What the orchestrator needs from the call session: the booking
    dialog in progress (src/app/call_session.py)."""

    booking_dialog: Any


class SchedulerOrchestrator(Protocol):
    def handle_turn(
        self,
        practice_id: str,
        caller_text: str,
        caller_phone_number: str | None = None,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = True,
        call_state: CallState | None = None,
    ) -> TurnResult: ...


_STAFF_HANDOFF_RESPONSES: dict[str, str] = {
    "cancel": (
        "I can't cancel appointments automatically yet, so I haven't changed anything on your "
        "schedule. Let me connect you with a staff member who can cancel it for you."
    ),
    "reschedule": (
        "I can't move appointments automatically yet, so I haven't changed anything on your "
        "schedule. Let me connect you with a staff member who can find you a new time."
    ),
}


def build_booking_flow(
    booking_writer: BookingWriter,
    consent_gate: ConsentGate,
    patients: PatientDirectory | None = None,
    slots: SlotFinder | None = None,
    identity: IdentityExtractor | None = None,
    tools: SchedulingTools | None = None,
) -> BookingFlow:
    """Defaults for direct construction (tests, evals): the in-memory demo
    patients, a demo calendar that sees this writer's booked slots, the
    rule-based identity extractor (no DLP) and in-process scheduling tools
    (no MCP server)."""
    return BookingFlow(
        patients=patients if patients is not None else demo_directory(),
        slots=slots if slots is not None else DemoCalendar(is_taken=taken_checker(booking_writer)),
        booking_writer=booking_writer,
        consent_gate=consent_gate,
        identity=identity,
        tools=tools,
    )


_HANDOFF_REQUESTED = "Of course. Let me connect you with a member of our team."


def _booking_branch(
    *,
    flow: BookingFlow,
    call_state: CallState | None,
    practice_id: str,
    caller_text: str,
    caller_phone_number: str | None,
    guard_reason: str,
    intent: TurnIntent,
) -> dict:
    """Routes every non-faq intent; returns _finalize()'s arguments.

    - cancel / reschedule: handed to staff, and NEVER write an appointment
      (no PMS cancel/update yet; booking for a caller who asked to cancel is
      the worst outcome). Any dialog in progress ends.
    - talk_to_human: handed to staff; ends a dialog in progress.
    - book (no dialog yet): the dialog starts by asking who is calling.
    - answer (a dialog in progress): the dialog takes it. It reads the RAW
      text only through its identity extractor — the name and birth date are
      exactly what redaction removes — and the slot choice as the intent
      agent read it.

    The appointment is written idempotently (INC-104) for the identified
    patient, and the SMS goes out only with 'informational' consent on file
    (INC-138/ADR-010) — booking and texting are independent steps."""
    dialog = getattr(call_state, "booking_dialog", None)
    reason = f"{guard_reason}; intent={intent.intent} ({intent.decided_by})"
    if intent.intent in ("cancel", "reschedule"):
        if call_state is not None:
            call_state.booking_dialog = None
        logger.info("booking_action=%s handed off to staff, no appointment written", intent.intent)
        return dict(
            route="booking",
            reason=reason,
            raw_response_text=_STAFF_HANDOFF_RESPONSES[intent.intent],
            booking_step=f"handoff_{intent.intent}",
        )
    if intent.intent == "talk_to_human":
        if dialog is None:
            return dict(route="handoff", reason=reason, raw_response_text=_HANDOFF_REQUESTED)
        reply = flow.exit()
    elif dialog is None:
        dialog, reply = flow.start(intent.appointment_reason)
    else:
        reply = flow.handle(
            dialog,
            practice_id=practice_id,
            raw_text=caller_text,
            caller_phone_number=caller_phone_number,
            slot_answer=intent.slot,
        )
    if call_state is not None:
        call_state.booking_dialog = None if reply.done else dialog
    return dict(
        route="booking",
        reason=f"{reason}; booking_step={reply.step}",
        raw_response_text=reply.text,
        booking_confirmation_id=reply.confirmation_id,
        sms_sent=reply.sms_sent,
        booking_outcome=reply.outcome,
        booking_path="dialog",
        booking_step=reply.step,
        booking_tools=flow.tools_transport,
    )


_EMERGENCY_TEXT = "I'm connecting you with a member of our clinical team right now. Please stay on the line."


def _finalize(
    *,
    post_guard: PostGuard,
    redacted_text: str,
    route: Literal["emergency", "faq", "booking", "handoff"],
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
    booking_step: str | None = None,
    intent: TurnIntent | None = None,
    booking_tools: str | None = None,
    model_written: bool = False,
) -> TurnResult:
    """Single exit point of handle_turn in both orchestrators — NO branch
    builds a TurnResult directly; all of them go through here, so it is
    impossible to return a response without passing the Post-Guard.

    `model_written` is True only when a model composed the text (the FAQ
    answer); every other branch returns fixed text the code built, and the
    Post-Guard skips its model judge for it (KNOWN_GAPS §16) — the
    deterministic checks always run."""
    with timed("post_guard"):
        decision = post_guard.review(
            raw_response_text, channel=channel, is_first_turn=is_first_turn, model_written=model_written
        )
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
        booking_step=booking_step,
        intent=intent.intent if intent else None,
        intent_decided_by=intent.decided_by if intent else None,
        booking_tools=booking_tools,
    )


class _Orchestrator:
    """The turn pipeline shared by Fake and ADK; they differ only in how a
    FAQ answer is composed (_answer_faq)."""

    _redactor: Redactor
    _guard: GuardModel
    _intent_router: IntentRouter
    _post_guard: PostGuard
    _booking_flow: BookingFlow

    def _setup(
        self,
        *,
        redactor: Redactor,
        guard: GuardModel,
        embedder: Embedder,
        writer: PracticeBrainWriter,
        booking_writer: BookingWriter,
        consent_gate: ConsentGate,
        post_guard: PostGuard,
        top_k: int,
        patients: PatientDirectory | None,
        slots: SlotFinder | None,
        intent_router: IntentRouter | None,
        identity: IdentityExtractor | None,
        tools: SchedulingTools | None = None,
        parallel_guard_and_intent: bool = True,
    ) -> None:
        self._parallel = parallel_guard_and_intent
        self._redactor = redactor
        self._guard = guard
        self._embedder = embedder
        self._writer = writer
        self._post_guard = post_guard
        self._top_k = top_k
        self._intent_router = intent_router or RuleIntentRouter()
        self._booking_flow = build_booking_flow(booking_writer, consent_gate, patients, slots, identity, tools)

    def _answer_faq(self, practice_id: str, redacted: str) -> tuple[str, list[str]]:
        raise NotImplementedError

    def handle_turn(
        self,
        practice_id: str,
        caller_text: str,
        caller_phone_number: str | None = None,
        channel: Literal["voice", "sms"] = "voice",
        is_first_turn: bool = True,
        call_state: CallState | None = None,
    ) -> TurnResult:
        with timed("redact"):
            redacted = self._redactor.redact(caller_text)
        dialog = getattr(call_state, "booking_dialog", None)
        context = DialogContext.of(dialog)

        # KNOWN_GAPS §16: with a model-backed intent agent, its call starts
        # now, in parallel with the Guard. The Guard's decision still comes
        # first in what happens next: on an emergency the intent is never
        # used (ADR-012: no agent decides around the Guard).
        try_model = getattr(self._intent_router, "try_model", None)
        early_intent = None
        if self._parallel and try_model is not None:
            early_intent = _INTENT_POOL.submit(contextvars.copy_context().run, try_model, redacted, context)
        with timed("guard"):
            decision = self._guard.classify(redacted)
        common = dict(
            post_guard=self._post_guard,
            redacted_text=redacted,
            orchestrator_backend=type(self).__name__,
            channel=channel,
            is_first_turn=is_first_turn,
        )

        # 1. Safety first, outside any agent (ADR-012). INC-117: an
        #    emergency ends any booking dialog in progress.
        if decision.emergency:
            if call_state is not None:
                call_state.booking_dialog = None
            # The parallel intent call (if any) is not awaited: an emergency
            # answer never waits for it. Its tokens may land after this
            # turn's cost is priced (a small under-count on emergencies).
            return _finalize(
                **common, route="emergency", reason=decision.reason, raw_response_text=_EMERGENCY_TEXT, sources=[]
            )

        # 2. The intent agent decides the action, knowing where the call is.
        with timed("intent"):
            if early_intent is not None:
                intent = early_intent.result() or self._intent_router.fallback_route(redacted, decision, context)
            else:
                intent = self._intent_router.route(redacted, decision, context)

        # 3. Route.
        if intent.intent == "faq":
            with timed("faq"):
                text, sources = self._answer_faq(practice_id, redacted)
            booking = {}
            if dialog is not None:
                # A question in the middle of a booking: answer it, then ask
                # the dialog's question again. The dialog state is unchanged.
                text = f"{text} {self._booking_flow.resume(dialog)}"
                booking = dict(booking_outcome="not_completed", booking_path="dialog", booking_step="faq_detour")
            return _finalize(
                **common,
                route="faq",
                reason=f"{decision.reason}; intent=faq ({intent.decided_by})",
                raw_response_text=text,
                sources=sources,
                intent=intent,
                # With sources, a model composed the answer from them; with
                # none, the reply is the fixed "no approved answer" text.
                model_written=bool(sources),
                **booking,
            )
        with timed("booking"):
            booking = _booking_branch(
                flow=self._booking_flow,
                call_state=call_state,
                practice_id=practice_id,
                caller_text=caller_text,
                caller_phone_number=caller_phone_number,
                guard_reason=decision.reason,
                intent=intent,
            )
        return _finalize(**common, sources=[], intent=intent, **booking)


class FakeSchedulerOrchestrator(_Orchestrator):
    """Chains Redactor -> GuardModel -> intent rules -> (RAG search |
    booking dialog) -> Post-Guard with no LLM involved. Deterministic: same
    input, same output — used in tests and in CI (Phase 10 eval harness)."""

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
        patients: PatientDirectory | None = None,
        slots: SlotFinder | None = None,
        intent_router: IntentRouter | None = None,
        identity: IdentityExtractor | None = None,
        tools: SchedulingTools | None = None,
    ) -> None:
        self._setup(
            redactor=redactor, guard=guard, embedder=embedder, writer=writer, booking_writer=booking_writer,
            consent_gate=consent_gate, post_guard=post_guard, top_k=top_k, patients=patients, slots=slots,
            intent_router=intent_router, identity=identity, tools=tools,
        )

    def _answer_faq(self, practice_id: str, redacted: str) -> tuple[str, list[str]]:
        [query_embedding] = self._embedder.embed([redacted])
        hits = self._writer.search(practice_id, query_embedding, self._top_k)
        if not hits:
            return "I don't have an approved answer for that yet — let me get you a human.", []
        return hits[0].chunk_text, [hit.source_uri for hit in hits]


class ADKSchedulerOrchestrator(_Orchestrator):
    """Real: the same pipeline as the Fake (Redactor -> Guard -> intent agent
    -> route -> Post-Guard), with Gemini behind the Guard and the intent
    agent (both injected), and a google.adk LlmAgent composing FAQ answers
    from the already retrieved chunks — it never invents data outside them
    (explicit instruction below).

    Until ADR-038 a Gemini booking agent called the FastMCP tools over MCP
    (ADR-033). Now the intent agent decides the action on every turn, the
    booking dialog's code decides identity, record and time, and the dialog
    calls the FastMCP tools over MCP to find times, book and text (ADR-040,
    `tools`)."""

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
        patients: PatientDirectory | None = None,  # ADR-038
        slots: SlotFinder | None = None,  # ADR-038
        intent_router: IntentRouter | None = None,  # ADR-038: Gemini decides the action
        identity: IdentityExtractor | None = None,  # ADR-038: Cloud DLP extracts name + DOB
        tools: SchedulingTools | None = None,  # ADR-040: the MCP tools on Cloud Run
        parallel_guard_and_intent: bool = True,  # KNOWN_GAPS §16
    ) -> None:
        # Deferred import: google-adk is not loaded if this class is unused
        # (see get_orchestrator() below). API verified against ADK Python 2.x:
        # LlmAgent lives in google.adk.agents and runs via Runner +
        # InMemorySessionService.
        from google.adk.agents import LlmAgent
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService

        self._setup(
            redactor=redactor, guard=guard, embedder=embedder, writer=writer, booking_writer=booking_writer,
            consent_gate=consent_gate, post_guard=post_guard, top_k=top_k, patients=patients, slots=slots,
            intent_router=intent_router, identity=identity, tools=tools,
            parallel_guard_and_intent=parallel_guard_and_intent,
        )

        # INC-123: one agent + runner per pinned model, tried in order. The
        # LlmAgent's model is fixed at construction, so the warm fallback is
        # a second, already-built runner rather than a model swap mid-turn.
        self._session_service = InMemorySessionService()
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

    def _answer_faq(self, practice_id: str, redacted: str) -> tuple[str, list[str]]:
        [query_embedding] = self._embedder.embed([redacted])
        hits = self._writer.search(practice_id, query_embedding, self._top_k)
        if not hits:
            return "I don't have an approved answer for that yet — let me get you a human.", []
        context = "\n".join(f"- {hit.chunk_text} (source: {hit.source_uri})" for hit in hits)
        prompt = f"Caller question: {redacted}\n\nApproved practice information:\n{context}"
        return self._compose_faq_answer(practice_id, prompt), [hit.source_uri for hit in hits]


def get_orchestrator(
    settings,
    redactor: Redactor,
    guard: GuardModel,
    embedder: Embedder,
    writer: PracticeBrainWriter,
    booking_writer: BookingWriter,
    consent_gate: ConsentGate,
    post_guard: PostGuard,
    patients: PatientDirectory | None = None,
    slots: SlotFinder | None = None,
    intent_router: IntentRouter | None = None,
    identity: IdentityExtractor | None = None,
    tools: SchedulingTools | None = None,
) -> SchedulerOrchestrator:
    """Factory: real only if a project_id is configured, same
    is_configured_for_gcp pattern used in get_redactor/get_guard/get_embedder/get_writer.
    `patients` and `slots` come from get_patient_directory / get_slot_finder
    (BigQuery registry on GCP, demo calendar until a real PMS schedule);
    `intent_router` from get_intent_router (Gemini on GCP); `identity` from
    get_identity_extractor (Cloud DLP on GCP); `tools` from
    get_scheduling_tools (the MCP tools when BOOKING_TOOLS_TRANSPORT=mcp)."""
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
            patients=patients,
            slots=slots,
            intent_router=intent_router,
            identity=identity,
            tools=tools,
            parallel_guard_and_intent=settings.parallel_guard_and_intent,
        )
    return FakeSchedulerOrchestrator(
        redactor, guard, embedder, writer, booking_writer, consent_gate, post_guard,
        patients=patients, slots=slots, intent_router=intent_router, identity=identity, tools=tools,
    )
