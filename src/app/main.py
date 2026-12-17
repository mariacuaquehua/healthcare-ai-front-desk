"""
FastAPI entry point: the full turn pipeline plus temporary validation surfaces.

The app grew phase by phase (Phases 1-9 of the development plan): health
checks and config metadata first, then the Pre-Guard (PII/PHI redaction +
Guard Router), RAG / Practice Brain, the scheduler orchestrator, consent-gated
booking, the Post-Guard, the web simulator and per-turn telemetry. Several
endpoints below are explicit *validation surfaces* — kept so each stage can be
exercised in isolation, and meant to be retired once a real voice/SMS client
consumes /agents/turn.

Design note (Phase 2): redaction is NOT implemented as generic ASGI
middleware over each request's raw body. Doing so would break JSON (a text
replacement inside a JSON string can invalidate its syntax). Instead,
`Redactor` is an injectable dependency used at the exact point where text
reaches a prompt or a log.

Scope note (Phase 3): the Guard Router does NOT check consent (INC-138) —
that rule is about outbound actions, and it lives inside the outbound tool
itself (FastMCP, Phase 6). See the docstring in src/guards/guard_model.py.
"""

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from src.app.config import Settings, get_settings
from src.guards.guard_model import GuardModel, get_guard
from src.guards.post_guard import PostGuard, get_post_guard
from src.guards.redaction import Redactor, get_redactor
from src.rag.content_source import (
    ApprovedContentSource,
    ContentNotFound,
    InvalidContentReference,
    get_content_source,
)
from src.rag.embedder import Embedder, get_embedder
from src.rag.practice_brain import PracticeBrainWriter, get_writer, ingest_document, promote_version
from src.agents.scheduler_agent import SchedulerOrchestrator, TurnResult, get_orchestrator
from src.booking.consent import ConsentGate, get_consent_gate
from src.booking.scheduling import BookingWriter, get_booking_writer
from src.app.call_session import (
    CALL_BUDGET_HANDOFF_TEXT,
    CALL_ID_PATTERN,
    CallSessionStore,
    get_call_sessions,
    new_call_id,
)
from src.app.rate_limit import TurnRateLimiter, get_turn_rate_limiter
from src.mcp_server.server import build_mcp_asgi_app
from src.observability.cost import price_turn, start_turn_usage
from src.observability.fallbacks import DETERMINISTIC, start_turn_fallbacks
from src.observability.timings import start_turn_timings
from src.observability.logging_context import configure_structured_logging, new_request_id, set_request_id
from src.observability.metrics import MetricsSink, get_metrics_sink

configure_structured_logging(level=logging.INFO)
logger = logging.getLogger("healthcare_ai_front_desk")

settings = get_settings()

# ADR-033/040: the FastMCP tool server is served by this same app at /mcp, so
# the booking dialog calls its tools over the real MCP protocol (loopback
# HTTP) without a second service. Its lifespan runs the MCP session manager.
_mcp_app = build_mcp_asgi_app()


@asynccontextmanager
async def _lifespan(app_: FastAPI):
    # Local demo only (README "Try it on your machine"): the in-memory
    # Practice Brain starts with the repository's approved content.
    if settings.seed_demo_content and not settings.is_configured_for_gcp:
        from src.rag.demo_seed import seed_demo_content

        seed_demo_content(get_embedder(settings), get_writer(settings))
    async with _mcp_app.lifespan(app_):
        yield


app = FastAPI(
    lifespan=_lifespan,
    title="Enterprise Healthcare AI Front Desk Orchestrator",
    description=(
        "Multi-agent AI front desk for dental practices: PII/PHI redaction, "
        "emergency-first Guard Router, versioned per-practice RAG (Practice "
        "Brain), consent-gated idempotent booking, and a Post-Guard safety "
        "review on every outgoing response."
    ),
    version="0.4.0",
)

_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@app.middleware("http")
async def _request_id_middleware(request: Request, call_next):
    """
    Phase 9: assigns a correlation id per request BEFORE any endpoint runs,
    so every log line of that whole turn (redaction, Guard Router, agent,
    Post-Guard) carries the same request_id — see
    src/observability/logging_context.py. It is also returned in the
    response header in case a real client (voice/SMS) needs to quote it when
    reporting a specific problem.
    """
    request_id = request.headers.get("x-request-id") or new_request_id()
    set_request_id(request_id)
    response = await call_next(request)
    response.headers["x-request-id"] = request_id
    return response


def _metrics_sink_dependency(current_settings: Settings = Depends(get_settings)) -> MetricsSink:
    return get_metrics_sink(current_settings)


def _rate_limiter_dependency(current_settings: Settings = Depends(get_settings)) -> TurnRateLimiter:
    return get_turn_rate_limiter(current_settings)


def _client_ip(request: Request) -> str:
    """First hop of X-Forwarded-For (set by Cloud Run's frontend), else the
    socket peer. The header can be spoofed by the caller, which is why the
    rate limiter also has a global bucket that trusts nothing."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _redactor_dependency(current_settings: Settings = Depends(get_settings)) -> Redactor:
    return get_redactor(current_settings)


def _guard_dependency(current_settings: Settings = Depends(get_settings)) -> GuardModel:
    return get_guard(current_settings)


def _embedder_dependency(current_settings: Settings = Depends(get_settings)) -> Embedder:
    return get_embedder(current_settings)


def _writer_dependency(current_settings: Settings = Depends(get_settings)) -> PracticeBrainWriter:
    return get_writer(current_settings)


def _booking_writer_dependency(current_settings: Settings = Depends(get_settings)) -> BookingWriter:
    return get_booking_writer(current_settings)


def _consent_gate_dependency(current_settings: Settings = Depends(get_settings)) -> ConsentGate:
    return get_consent_gate(current_settings)


def _post_guard_dependency(
    current_settings: Settings = Depends(get_settings),
    redactor: Redactor = Depends(_redactor_dependency),
) -> PostGuard:
    return get_post_guard(current_settings, redactor)


def _orchestrator_dependency(
    current_settings: Settings = Depends(get_settings),
    redactor: Redactor = Depends(_redactor_dependency),
    guard: GuardModel = Depends(_guard_dependency),
    embedder: Embedder = Depends(_embedder_dependency),
    writer: PracticeBrainWriter = Depends(_writer_dependency),
    booking_writer: BookingWriter = Depends(_booking_writer_dependency),
    consent_gate: ConsentGate = Depends(_consent_gate_dependency),
    post_guard: PostGuard = Depends(_post_guard_dependency),
) -> SchedulerOrchestrator:
    from src.agents.intent_router import get_intent_router
    from src.booking.availability import get_slot_finder
    from src.booking.identity import get_identity_extractor
    from src.booking.patients import get_patient_directory
    from src.booking.tools import LocalSchedulingTools, get_scheduling_tools

    slots = get_slot_finder(current_settings)
    return get_orchestrator(
        current_settings, redactor, guard, embedder, writer, booking_writer, consent_gate, post_guard,
        patients=get_patient_directory(current_settings),
        slots=slots,
        intent_router=get_intent_router(current_settings),
        identity=get_identity_extractor(current_settings),
        # ADR-040: on Cloud Run the dialog reaches these through /mcp/ below.
        tools=get_scheduling_tools(current_settings, LocalSchedulingTools(slots, booking_writer, consent_gate)),
    )


# Health endpoints are /health and /ready, NOT the Kubernetes-style /healthz
# and /readyz: Cloud Run's frontend reserves URL paths ending in "z", so
# /healthz returns 404 from outside the container. The old paths stay as
# hidden aliases so an image can roll out while the startup probe still
# points at /healthz; remove them once no deployed revision depends on them.


@app.get("/health", tags=["ops"])
@app.get("/healthz", include_in_schema=False)  # deprecated alias, see note above
def health() -> dict:
    """
    Liveness check: returns 200 if the process is up, without touching GCP.
    Used by the Cloud Run startup_probe (infra/cloud_run.tf).
    """
    return {"status": "ok"}


@app.get("/ready", tags=["ops"])
@app.get("/readyz", include_in_schema=False)  # deprecated alias, see note above
def ready() -> dict:
    """
    Readiness check: reports whether the minimum configuration to operate
    against GCP is present. Makes no network calls — it only validates that
    the required environment variables exist.
    """
    ready = settings.is_configured_for_gcp
    return {
        "status": "ready" if ready else "not_configured",
        "gcp_project_id_set": ready,
        "environment": settings.environment,
    }


@app.get("/", tags=["ops"])
def root() -> dict:
    """Basic metadata: useful to confirm which model versions are pinned."""
    return {
        "service": "healthcare-ai-front-desk",
        "environment": settings.environment,
        "region": settings.gcp_region,
        "model_guard": settings.model_guard,
        "model_scheduler": settings.model_scheduler,
    }


class RedactRequest(BaseModel):
    text: str


class RedactResponse(BaseModel):
    redacted_text: str
    backend: str


@app.post("/guards/redact", tags=["guards"])
def redact(body: RedactRequest, redactor: Redactor = Depends(_redactor_dependency)) -> RedactResponse:
    """
    Phase 2 validation surface (ADR-008): confirms that `get_redactor()`
    picks the right backend for the configuration, and that redaction works
    end to end. Temporary — retired once a real client consumes the full
    pipeline instead of calling this over HTTP.
    """
    return RedactResponse(
        redacted_text=redactor.redact(body.text),
        backend=type(redactor).__name__,
    )


class PreGuardResponse(BaseModel):
    redacted_text: str
    redactor_backend: str
    route: str
    emergency: bool
    reason: str
    guard_backend: str


@app.post("/guards/classify", tags=["guards"])
def classify(
    body: RedactRequest,
    redactor: Redactor = Depends(_redactor_dependency),
    guard: GuardModel = Depends(_guard_dependency),
) -> PreGuardResponse:
    """
    Phase 3 validation surface (full Pre-Guard): chains Redactor (Phase 2) →
    Guard Router (Phase 3), exactly the order of the blueprint's "System
    Overview" diagram. Temporary — the Scheduler Agent (Phase 5) consumes
    this same pipeline internally.
    """
    redacted = redactor.redact(body.text)
    decision = guard.classify(redacted)
    return PreGuardResponse(
        redacted_text=redacted,
        redactor_backend=type(redactor).__name__,
        route=decision.route,
        emergency=decision.emergency,
        reason=decision.reason,
        guard_backend=type(guard).__name__,
    )


class IngestRequest(BaseModel):
    practice_id: str
    version_id: str
    source_uri: str
    document_text: str


class IngestResponse(BaseModel):
    chunks_written: int
    embedder_backend: str
    writer_backend: str


@app.post("/rag/ingest", tags=["rag"])
def ingest(
    body: IngestRequest,
    embedder: Embedder = Depends(_embedder_dependency),
    writer: PracticeBrainWriter = Depends(_writer_dependency),
) -> IngestResponse:
    """
    Phase 4 validation surface: chunking → embeddings → write, with
    is_active=False (see `promote_version` below). The caller supplies the
    document text, so this path BYPASSES the approval flow — the production
    path is /rag/ingest-approved (ADR-034), which reads only approved
    content. Kept for local experiments; see KNOWN_GAPS §13.
    """
    rows = ingest_document(
        practice_id=body.practice_id,
        version_id=body.version_id,
        source_uri=body.source_uri,
        document_text=body.document_text,
        embedder=embedder,
        writer=writer,
    )
    return IngestResponse(
        chunks_written=len(rows),
        embedder_backend=type(embedder).__name__,
        writer_backend=type(writer).__name__,
    )


class IngestApprovedRequest(BaseModel):
    practice_id: str
    version_id: str


class IngestApprovedResponse(IngestResponse):
    source_uri: str
    content_source_backend: str


def _content_source_dependency() -> ApprovedContentSource:
    # ADR-035: on GCP the app's service account has NO access to the bucket —
    # ingestion runs as the weekly ingest job under its own identity. Say so
    # plainly instead of failing with a storage 403 deep in the request.
    if settings.is_configured_for_gcp:
        raise HTTPException(
            status_code=409,
            detail=(
                "On GCP, approved content is ingested by the ingest job (ADR-035), not by the app. "
                "Run it on demand: gcloud run jobs execute <app>-ingest-<env> --region <region>"
            ),
        )
    return get_content_source(settings)


@app.post("/rag/ingest-approved", tags=["rag"])
def ingest_approved(
    body: IngestApprovedRequest,
    source: ApprovedContentSource = Depends(_content_source_dependency),
    embedder: Embedder = Depends(_embedder_dependency),
    writer: PracticeBrainWriter = Depends(_writer_dependency),
) -> IngestApprovedResponse:
    """
    ADR-034 (Blueprint Layer 2): ingests an APPROVED document from the
    repository's content/approved/ — local development only. The caller
    names only the practice and version, never the text. On GCP this
    endpoint answers 409: the weekly ingest job (ADR-035, src/rag/ingest_job.py)
    is the only path from the bucket's approved/ into the Practice Brain,
    and the app has no access to the bucket at all. The version is written
    inactive; /rag/promote activates it.
    """
    try:
        document = source.read(body.practice_id, body.version_id)
    except InvalidContentReference as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ContentNotFound as exc:
        raise HTTPException(status_code=404, detail=f"no approved document at {exc}") from exc

    rows = ingest_document(
        practice_id=document.practice_id,
        version_id=document.version_id,
        source_uri=document.source_uri,
        document_text=document.text,
        embedder=embedder,
        writer=writer,
    )
    logger.info(
        "approved_content_ingested",
        extra={
            "fields": {
                "event": "approved_content_ingested",
                "practice_id": document.practice_id,
                "version_id": document.version_id,
                "source_uri": document.source_uri,
                "chunks_written": len(rows),
            }
        },
    )
    return IngestApprovedResponse(
        chunks_written=len(rows),
        embedder_backend=type(embedder).__name__,
        writer_backend=type(writer).__name__,
        source_uri=document.source_uri,
        content_source_backend=type(source).__name__,
    )


class PromoteRequest(BaseModel):
    practice_id: str
    version_id: str


@app.post("/rag/promote", tags=["rag"])
def promote(body: PromoteRequest, writer: PracticeBrainWriter = Depends(_writer_dependency)) -> dict:
    """Activates `version_id` and deactivates every other version of the same
    practice_id. Calling it again with an earlier version IS the rollback —
    there is no separate rollback operation."""
    promote_version(body.practice_id, body.version_id, writer)
    return {"practice_id": body.practice_id, "active_version_id": body.version_id}


class QueryRequest(BaseModel):
    practice_id: str
    query_text: str
    top_k: int = 5


class SearchHitResponse(BaseModel):
    chunk_id: str
    chunk_text: str
    source_uri: str
    distance: float


class QueryResponse(BaseModel):
    hits: list[SearchHitResponse]
    embedder_backend: str
    writer_backend: str


@app.post("/rag/query", tags=["rag"])
def query(
    body: QueryRequest,
    embedder: Embedder = Depends(_embedder_dependency),
    writer: PracticeBrainWriter = Depends(_writer_dependency),
) -> QueryResponse:
    """Embeds `query_text` and searches the `top_k` nearest active chunks for
    that `practice_id`. Fake backend: in-memory cosine over whatever was
    ingested in this same process. Real backend: `VECTOR_SEARCH` over
    BigQuery (see `build_vector_search_sql` in src/rag/practice_brain.py)."""
    [query_embedding] = embedder.embed([body.query_text])
    hits = writer.search(body.practice_id, query_embedding, body.top_k)
    return QueryResponse(
        hits=[SearchHitResponse(**hit.__dict__) for hit in hits],
        embedder_backend=type(embedder).__name__,
        writer_backend=type(writer).__name__,
    )


class TurnRequest(BaseModel):
    practice_id: str
    caller_text: str
    caller_phone_number: str | None = None
    channel: str = "voice"
    is_first_turn: bool = True
    # ADR-036: the call this turn belongs to. A telephony client sends its
    # own call identifier (e.g. the call SID) on every turn. Without one,
    # omit it on the first turn and send back the call_id the response
    # returns. Only letters, digits, - and _ (8-128): never free text.
    call_id: str | None = Field(default=None, pattern=CALL_ID_PATTERN)


class TurnResponse(BaseModel):
    redacted_text: str
    route: str
    reason: str
    response_text: str
    sources: list[str]
    orchestrator_backend: str
    booking_confirmation_id: str | None = None
    sms_sent: bool = False
    # "simulated" while no SMS provider is connected: sms_sent=true then means
    # the consent check passed, NOT that a text reached the phone.
    sms_delivery: str | None = None
    post_guard_violations: list[str] | None = None
    booking_outcome: str | None = None
    booking_path: str | None = None
    # ADR-038: the booking dialog step this turn was (ask_name, offer, booked, ...).
    booking_step: str | None = None
    # ADR-038: what the intent agent decided (book, faq, answer, ...) and who
    # decided it (a pinned model, or "rules" when the model chain failed).
    intent: str | None = None
    intent_decided_by: str | None = None
    # ADR-036: send it back on the next turn of the same call.
    call_id: str


def _call_sessions_dependency() -> CallSessionStore:
    return get_call_sessions(settings)


def _budget_handoff_result(cap: str) -> TurnResult:
    """No redaction, no Guard, no model: a fixed human handoff. Safe for an
    emergency too — a person takes over the call."""
    return TurnResult(
        redacted_text="",
        route="handoff",
        reason=f"call_budget_exceeded: {cap}",
        response_text=CALL_BUDGET_HANDOFF_TEXT,
        sources=[],
        orchestrator_backend="CallSession",
    )


@app.post("/agents/turn", tags=["agents"])
def turn(
    body: TurnRequest,
    request: Request,
    orchestrator: SchedulerOrchestrator = Depends(_orchestrator_dependency),
    metrics: MetricsSink = Depends(_metrics_sink_dependency),
    rate_limiter: TurnRateLimiter = Depends(_rate_limiter_dependency),
    call_sessions: CallSessionStore = Depends(_call_sessions_dependency),
    current_settings: Settings = Depends(get_settings),
) -> TurnResponse:
    """
    Phase 5: single entry point for one conversation turn. Chains the whole
    pipeline (Redactor -> Guard Router -> RAG/Practice Brain or booking)
    behind a single call, instead of the client orchestrating
    /guards/classify + /rag/query by hand like the Phase 2-4 validation
    surfaces did (which still exist for the same reason as before: they are
    retired once a real voice/SMS client consumes this endpoint).

    Phase 9: every turn is measured individually (INC-131 — aggregated daily
    telemetry is what hid the original cost spike), and three known
    incident signals are counted: escalated emergencies (INC-117), SMS
    blocked for lack of consent (INC-138, approximated here as booking +
    phone present + sms_sent false — the exact detail lives in ConsentGate,
    not here) and Post-Guard violations by type.

    INC-131 (gap closure): every turn is rate limited before it can spend
    model budget (src/app/rate_limit.py), carries a per-turn cost estimate
    (src/observability/cost.py), and emits one `turn_telemetry` structured
    log line that the log-based metrics and alerts in infra/monitoring.tf
    read. Logs need no opt-in, unlike the Cloud Monitoring sink (ADR-016).
    """
    if current_settings.rate_limit_enabled:
        allowed, limit_name, retry_after = rate_limiter.check(
            client_ip=_client_ip(request), phone_number=body.caller_phone_number
        )
        if not allowed:
            # No phone/IP in the log line: they are PHI/PII (minimum necessary).
            logger.warning(
                "turn rate limited",
                extra={"fields": {"event": "turn_rate_limited", "limit": limit_name}},
            )
            raise HTTPException(
                status_code=429,
                detail=f"Too many requests ({limit_name} limit). Try again shortly.",
                headers={"Retry-After": str(max(1, int(retry_after + 0.999)))},
            )

    # ADR-036: every turn belongs to a call session.
    call_id = body.call_id or new_call_id()
    session, is_new_call = call_sessions.open(body.practice_id, call_id)
    # INC-131: per-call budget, checked BEFORE any model spend. Check and
    # count are one atomic step, so parallel turns of one call cannot all
    # slip past the cap.
    if current_settings.call_budget_enabled:
        budget_cap_hit = call_sessions.admit_turn(
            session, current_settings.call_cost_budget_usd, current_settings.call_max_turns
        )
    else:
        budget_cap_hit = call_sessions.admit_turn(session, float("inf"), 2**62)

    usage = start_turn_usage()
    fallbacks = start_turn_fallbacks()  # INC-123
    timings = start_turn_timings()  # KNOWN_GAPS §16: where the turn's time went
    start = time.perf_counter()
    if budget_cap_hit:
        # call_ref, never the call id, phone or caller text (minimum necessary).
        logger.warning(
            "call budget exceeded",
            extra={"fields": {
                "event": "call_budget_exceeded",
                "practice_id": body.practice_id,
                "call_ref": session.ref,
                "cap": budget_cap_hit,
            }},
        )
        result = _budget_handoff_result(budget_cap_hit)
        session.booking_dialog = None  # a person takes over the whole call
    else:
        result = orchestrator.handle_turn(
            body.practice_id,
            body.caller_text,
            body.caller_phone_number,
            channel=body.channel,
            # The session knows whether the call already had a turn.
            is_first_turn=body.is_first_turn and is_new_call,
            # ADR-038: the booking dialog in progress lives in the session.
            call_state=session,
        )
    latency_ms = (time.perf_counter() - start) * 1000
    cost = price_turn(usage, current_settings.model_prices_usd_per_mtok)
    if not budget_cap_hit:
        call_sessions.record_cost(session, cost.est_cost_usd)

    # INC-123: per CALL, once each: first booking attempt, first completion.
    for milestone in call_sessions.record_booking(session, result.booking_outcome):
        logger.info(
            "call booking milestone",
            extra={"fields": {
                "event": "call_booking_milestone",
                "practice_id": body.practice_id,
                "call_ref": session.ref,
                "milestone": milestone,
                "booking_path": result.booking_path,
            }},
        )

    metrics.record_turn(
        route=result.route,
        latency_ms=latency_ms,
        backend=result.orchestrator_backend,
        channel=body.channel,
        est_cost_usd=cost.est_cost_usd,
    )
    for fallback in fallbacks:
        metrics.record_model_fallback(from_model=fallback.from_model, to_model=fallback.to_model)
    logger.info(
        "turn_telemetry",
        extra={
            "fields": {
                "event": "turn_telemetry",
                "practice_id": body.practice_id,
                "route": result.route,
                "channel": body.channel,
                "backend": result.orchestrator_backend,
                "latency_ms": round(latency_ms, 1),
                # Per step, ms (redact, guard, intent, faq, booking.*, mcp.*,
                # model.<component>, post_guard). Steps overlap: the intent
                # runs in parallel with the guard, and model.* / mcp.* /
                # booking.* are inside their step.
                "timings_ms": dict(timings),
                "over_p95_target": latency_ms > current_settings.latency_p95_target_ms,
                "est_cost_usd": cost.est_cost_usd,
                "input_tokens": cost.input_tokens,
                "output_tokens": cost.output_tokens,
                "model_calls": cost.model_calls,
                "cost_estimated": cost.estimated,
                "unpriced_models": cost.unpriced_models,
                "model_fallbacks": len(fallbacks),
                "degraded_to_rules": sorted({f.component for f in fallbacks if f.to_model == DETERMINISTIC}),
                "sms_delivery": result.sms_delivery,
                # Success metrics (docs/SUCCESS_METRICS.md): an FAQ turn with
                # 0 sources had no approved answer and was handed to a human.
                "sources_count": len(result.sources),
                # INC-123: this turn's booking result (debugging); the alert
                # reads the per-call call_booking_milestone lines.
                "booking_outcome": result.booking_outcome,
                "booking_path": result.booking_path,
                # ADR-038: dialog step label (e.g. handoff_not_found), never caller data.
                "booking_step": result.booking_step,
                # ADR-040: "mcp" when the dialog used the MCP tools.
                "booking_tools": result.booking_tools,
                "intent": result.intent,
                "intent_decided_by": result.intent_decided_by,
                # ADR-036: the call this turn belongs to, and its running totals.
                "call_ref": session.ref,
                "call_turns": session.turns,
                "call_spent_usd": round(session.spent_usd, 6),
                "call_budget_exceeded": budget_cap_hit,
                "call_booking_completed": session.booking_completed,
            }
        },
    )
    if result.route == "emergency":
        metrics.record_emergency_escalation()
    # Only a NEW booking tries to text; the other dialog turns (ask_name,
    # offer, ...) send nothing, so they are not consent blocks.
    if result.booking_step == "booked" and body.caller_phone_number and not result.sms_sent:
        metrics.record_consent_blocked()
    for violation in result.post_guard_violations or []:
        metrics.record_post_guard_violation(violation)

    return TurnResponse(**result.__dict__, call_id=call_id)


class PostGuardReviewRequest(BaseModel):
    response_text: str
    channel: str = "voice"
    is_first_turn: bool = False


class PostGuardReviewResponse(BaseModel):
    approved: bool
    final_text: str
    violations: list[str]
    backend: str


@app.post("/guards/post_review", tags=["guards"])
def post_review(
    body: PostGuardReviewRequest,
    post_guard: PostGuard = Depends(_post_guard_dependency),
) -> PostGuardReviewResponse:
    """
    Phase 7 validation surface: reviews an ALREADY composed response text
    (not caller input) against the Post-Guard, in isolation — useful to test
    clinical language / disclosure / SMS degradation without going through
    the whole /agents/turn.
    """
    decision = post_guard.review(body.response_text, channel=body.channel, is_first_turn=body.is_first_turn)
    return PostGuardReviewResponse(**decision.__dict__)


class GrantConsentRequest(BaseModel):
    phone_number: str
    consent_type: str = "informational"
    granted_at: str


@app.post("/consent/grant", tags=["agents"])
def grant_consent(
    body: GrantConsentRequest,
    consent_gate: ConsentGate = Depends(_consent_gate_dependency),
) -> dict:
    """
    Phase 6 validation surface: records consent for tests/demos. Temporary,
    like the other validation surfaces — in production this is fed by the
    real consent capture in the PMS (Business Case §4), never by a direct
    POST.
    """
    if not hasattr(consent_gate, "grant"):
        return {"granted": False, "reason": "backend_does_not_support_manual_grant (BigQuery-backed in production)"}
    consent_gate.grant(body.phone_number, body.consent_type, body.granted_at)
    return {"granted": True, "phone_number": body.phone_number, "consent_type": body.consent_type}


@app.get("/simulator", response_class=HTMLResponse, tags=["simulator"])
def simulator(request: Request):
    """
    Phase 8: web simulator. A standalone HTML page (Jinja2 + plain JS fetch,
    no build step or frontend framework) that calls /agents/turn and
    /consent/grant like any other client — it demonstrates the full pipeline
    end to end without real telephony. Each message is one turn of the
    page's current call (ADR-036 call_id), so the multi-turn booking dialog
    (ADR-038) runs end to end; the page names the fictional demo patient.
    """
    return _templates.TemplateResponse(request=request, name="simulator.html", context={"app_name": app.title})


@app.get("/metrics/debug", tags=["observability"])
def metrics_debug(metrics: MetricsSink = Depends(_metrics_sink_dependency)) -> dict:
    """
    Phase 9: temporary validation surface, same reason as the others — in
    production this is viewed in Cloud Monitoring, not through a GET. It
    only works with the Fake (in-memory) backend; with
    CloudMonitoringMetricsSink active there is nothing to inspect here
    because every point already went to the real API, so that is reported
    explicitly instead of failing or returning misleading empty lists.
    """
    if not hasattr(metrics, "turns"):
        return {"backend": type(metrics).__name__, "note": "real backend — see Cloud Monitoring, not this endpoint"}
    return {
        "backend": type(metrics).__name__,
        "turns": metrics.turns,
        "emergency_escalations": metrics.emergency_escalations,
        "model_fallbacks": metrics.model_fallbacks,
        "consent_blocked_count": metrics.consent_blocked_count,
        "post_guard_violations": metrics.post_guard_violations,
    }


# ADR-033: MCP endpoint (Streamable HTTP) at /mcp/. Mounted last so it never
# shadows a route above. Not rate limited by the /agents/turn limiter: it is
# called from inside a turn that already passed it.
app.mount("/mcp", _mcp_app)
