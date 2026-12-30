"""
Factory: reads CLOUD_PROVIDER and returns that cloud's adapters.

This module and `utils/providers/` are the only code of the agent that
knows which cloud it runs on. Every provider module offers the same five
functions:

    get_knowledge_base, get_composer, get_screen, get_checkpointer,
    get_session_store

    gcp + GCP_PROJECT_ID  -> gcp_adapter
    gcp, no project       -> local_adapter (no network, no cost)
    aws                   -> aws_adapter (Phase 2, not built)
"""

from __future__ import annotations

from types import ModuleType
from typing import Callable

from langgraph.checkpoint.memory import InMemorySaver

from front_desk_agent.agent import FrontDeskAgent
from front_desk_agent.utils.providers import aws_adapter, gcp_adapter, local_adapter
from front_desk_agent.utils.services import (
    AnswerComposer,
    ExtractiveComposer,
    PromptScreen,
    RuleScreen,
    Services,
)
from front_desk_agent.utils.tools import ToolScheduling, build_tools
from src.agents.intent_router import IntentRouter, RuleIntentRouter, get_intent_router
from src.app.call_session import CallSessionStore
from src.booking.availability import DemoCalendar, SlotFinder, get_slot_finder, taken_checker
from src.booking.consent import ConsentGate, get_consent_gate
from src.booking.dialog import BookingFlow
from src.booking.identity import IdentityExtractor, get_identity_extractor
from src.booking.patients import PatientDirectory, demo_directory, get_patient_directory
from src.booking.scheduling import BookingWriter
from src.booking.tools import LocalSchedulingTools, SchedulingTools, get_scheduling_tools
from src.booking.writers import get_booking_writer
from src.google_sdk import firestore
from src.guards.guard_model import GuardModel, get_guard
from src.guards.post_guard import PostGuard, get_post_guard
from src.guards.redaction import Redactor, get_redactor
from src.rag.embedder import Embedder, get_embedder
from src.rag.practice_brain import PracticeBrainWriter, as_knowledge_base


def get_provider(settings) -> ModuleType:
    """The adapter module CLOUD_PROVIDER selects. Every adapter can be
    imported without its cloud's SDK; only the chosen one needs it."""
    if settings.cloud_provider == "aws":
        return aws_adapter
    if settings.is_configured_for_gcp:
        if firestore is None:
            raise ImportError('GCP_PROJECT_ID is set: install the SDKs with ".[gcp]"')
        return gcp_adapter
    return local_adapter


def get_writer(settings) -> PracticeBrainWriter:
    """The configured cloud's store (Vertex AI Search on GCP); without
    one, an in-memory store shared by the process, so one request can
    ingest and the next one search."""
    return get_provider(settings).get_knowledge_base(settings)


_call_sessions: CallSessionStore | None = None


def get_call_sessions(settings) -> CallSessionStore:
    """Return the configured cloud's session store."""
    global _call_sessions
    if _call_sessions is None:
        _call_sessions = get_provider(settings).get_session_store(settings)
    return _call_sessions


def reset_call_sessions() -> None:
    """Forget every session (tests)."""
    global _call_sessions
    _call_sessions = None


def make_services(
    redactor: Redactor,
    guard: GuardModel,
    embedder: Embedder,
    writer: PracticeBrainWriter,
    booking_writer: BookingWriter,
    consent_gate: ConsentGate,
    post_guard: PostGuard,
    *,
    patients: PatientDirectory | None = None,
    slots: SlotFinder | None = None,
    intent_router: IntentRouter | None = None,
    identity: IdentityExtractor | None = None,
    count_lookup: Callable[[str, str], int] | None = None,
    tools: SchedulingTools | None = None,
    composer: AnswerComposer | None = None,
    screen: PromptScreen | None = None,
    parallel_guard_and_intent: bool = True,
) -> Services:
    """Services from explicit components. Whatever is left out is the
    local, deterministic implementation, which is what tests and evals
    use."""
    slots = slots or DemoCalendar(is_taken=taken_checker(booking_writer))
    scheduling = tools or LocalSchedulingTools(slots, booking_writer, consent_gate)
    front_desk_tools = build_tools(as_knowledge_base(embedder, writer), scheduling)
    flow = BookingFlow(
        patients=patients or demo_directory(),
        slots=slots,
        booking_writer=booking_writer,
        consent_gate=consent_gate,
        identity=identity,
        count_lookup=count_lookup,
        tools=ToolScheduling(scheduling, front_desk_tools.schedule_appointment),
    )
    return Services(
        redactor=redactor,
        guard=guard,
        post_guard=post_guard,
        booking_flow=flow,
        tools=front_desk_tools,
        composer=composer or ExtractiveComposer(),
        intent_router=intent_router or RuleIntentRouter(),
        screen=screen or RuleScreen(),
        parallel_guard_and_intent=parallel_guard_and_intent,
    )


def build_services(
    settings,
    *,
    redactor: Redactor | None = None,
    guard: GuardModel | None = None,
    embedder: Embedder | None = None,
    writer: PracticeBrainWriter | None = None,
    booking_writer: BookingWriter | None = None,
    consent_gate: ConsentGate | None = None,
    post_guard: PostGuard | None = None,
) -> Services:
    """Services for the configured cloud. The arguments replace single
    components (FastAPI dependency overrides)."""
    provider = get_provider(settings)
    composer, screen = provider.get_composer(settings), provider.get_screen(settings)
    redactor = redactor or get_redactor(settings)
    booking_writer = booking_writer or get_booking_writer(settings)
    consent_gate = consent_gate or get_consent_gate(settings)
    slots = get_slot_finder(settings)
    return make_services(
        redactor,
        guard or get_guard(settings),
        embedder or get_embedder(settings),
        writer or get_writer(settings),
        booking_writer,
        consent_gate,
        post_guard or get_post_guard(settings, redactor),
        patients=get_patient_directory(settings),
        slots=slots,
        intent_router=get_intent_router(settings),
        identity=get_identity_extractor(settings),
        count_lookup=lambda practice_id, phone: get_call_sessions(settings).count_patient_lookup(
            practice_id, phone
        ),
        tools=get_scheduling_tools(
            settings, LocalSchedulingTools(slots, booking_writer, consent_gate)
        ),
        composer=composer,
        screen=screen,
        parallel_guard_and_intent=settings.parallel_guard_and_intent,
    )


def build_agent(settings, **components) -> FrontDeskAgent:
    """The agent for the configured cloud, with its checkpointer."""
    services = build_services(settings, **components)
    return FrontDeskAgent(services, get_provider(settings).get_checkpointer(settings))


def make_local_agent(*components, **options) -> FrontDeskAgent:
    """An agent from explicit components with its own in-memory
    checkpointer (tests and the Launch Gate). Arguments as in
    `make_services`."""
    return FrontDeskAgent(make_services(*components, **options), InMemorySaver())
