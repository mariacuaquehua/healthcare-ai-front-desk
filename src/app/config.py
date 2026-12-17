"""
Central application configuration.

Reads only from environment variables (the same ones infra/cloud_run.tf
injects into the Cloud Run container), so local and production behavior are
identical — no credentials or hardcoded values here.
"""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # GCP project identity (must match infra/terraform.tfvars)
    gcp_project_id: str = ""
    gcp_region: str = "us-central1"
    environment: str = "dev"

    # Resources created by Terraform (infra/) — see infra/outputs.tf
    bq_dataset: str = "practice_brain"
    gcs_practice_brain_bucket: str = ""

    # Version-pinned models (Blueprint Layer 1: version pinning).
    # Must match infra/cloud_run.tf. Gemini 2.5 was retired on Vertex AI
    # (Oct 2026); see the comment in cloud_run.tf about retirement dates.
    model_guard: str = "gemini-3.8-flash"
    model_scheduler: str = "gemini-3.8-flash"
    model_post_guard: str = "gemini-3.5-flash-lite"

    # INC-123 warm fallback (ADR-004): a second PINNED model per role, tried
    # when the primary fails (error, timeout, retired model, malformed JSON).
    # Each role falls back to the OTHER model family member already verified
    # on this deploy, so one retirement cannot take out both. Empty string =
    # no model fallback (straight to the deterministic path).
    model_guard_fallback: str = "gemini-3.5-flash-lite"
    model_scheduler_fallback: str = "gemini-3.5-flash-lite"
    model_post_guard_fallback: str = "gemini-3.8-flash"

    # Location of the Gemini models, SEPARATE from gcp_region. Current Gemini
    # models are served from the "global" endpoint (they return 404 on
    # us-central1), while BigQuery, DLP, Cloud Run and text-embedding-005
    # remain regional. Used by VertexAIGuard, VertexAIPostGuard and (via
    # GOOGLE_CLOUD_LOCATION) by the ADK LlmAgent.
    gemini_location: str = "global"

    # Latency targets (Layer 1). The p95 alert itself lives in
    # infra/monitoring.tf; these are reported in every turn_telemetry log
    # line as `over_p95_target` for quick filtering.
    latency_p50_target_ms: int = 750
    latency_p95_target_ms: int = 1450

    # INC-131: per-turn cost. JSON map model -> [input_usd_per_million_tokens,
    # output_usd_per_million_tokens], e.g.
    #   MODEL_PRICES_USD_PER_MTOK='{"gemini-3.8-flash": [0.30, 2.50]}'
    # Empty on purpose: prices change and a wrong constant in code would
    # silently skew every cost alert. Set from infra (var.model_prices_usd_per_mtok).
    # Models with tokens but no price are reported as `unpriced_models`.
    model_prices_usd_per_mtok: dict[str, list[float]] = {}

    # INC-131: app-level rate limiting on /agents/turn (the endpoint that
    # spends model budget). Token buckets, per Cloud Run INSTANCE (in memory):
    # the real ceiling is cloud_run_max_instances x these values. The global
    # bucket is the hard cost cap that does not depend on trusting the
    # caller's IP or phone number. See src/app/rate_limit.py.
    rate_limit_enabled: bool = True
    rate_limit_per_phone_per_minute: int = 20
    rate_limit_per_ip_per_minute: int = 60
    rate_limit_global_per_minute: int = 300

    # ADR-036: one session per call (call_id), src/app/call_session.py.
    # INC-131: the incident was a hold loop — many cheap turns in one call,
    # each normal to the per-turn alert. Past either cap the call is handed
    # to a human with no model call; the turn cap works even without model
    # prices. A session ends after call_session_idle_minutes with no turns
    # (not after a fixed time, so a long loop never resets its own budget).
    # In memory, per instance, like the rate limiter.
    call_budget_enabled: bool = True
    call_cost_budget_usd: float = 0.50
    call_max_turns: int = 60
    call_session_idle_minutes: int = 30

    # INC-104: the booking idempotency key is patient + appointment reason,
    # so the ledger also blocks a second booking for the same reason. After
    # this many days a completed booking no longer blocks a new one (the
    # patient's next cleaning). See src/booking/idempotency.py.
    booking_dedupe_window_days: int = 30
    # INC-104: a 'pending' ledger token older than this is no longer a write
    # in flight (a booking turn takes seconds) but a stuck one: it is logged
    # as stale_pending and alerted on. Never re-claimed automatically.
    booking_pending_stale_minutes: int = 10

    # ADR-038: the booking dialog offers open times in the practice's time
    # zone, from tomorrow up to booking_horizon_days ahead (src/booking/availability.py).
    practice_timezone: str = "America/Los_Angeles"
    booking_horizon_days: int = 14

    # ADR-040: how the booking dialog reaches its scheduling tools. "mcp" =
    # over the MCP protocol to this same app's /mcp/ (loopback; Cloud Run sets
    # it through Terraform); "local" = in-process (tests, evals, local runs).
    booking_tools_transport: Literal["local", "mcp"] = "local"

    # KNOWN_GAPS §16: the Guard, the intent agent and the Post-Guard judge
    # classify; the model's internal reasoning only adds latency. Sent as
    # thinking_config.thinking_level ("minimal", "low", ...); empty = the
    # model's default. A model that rejects it is retried without it.
    gemini_thinking_level: str = "minimal"

    # Local demo (README "Try it on your machine"): at startup, load
    # content/approved/ into the in-memory Practice Brain. Ignored on GCP.
    seed_demo_content: bool = False
    # KNOWN_GAPS §16: run the Guard and the intent agent at the same time
    # (the intent is discarded on an emergency).
    parallel_guard_and_intent: bool = True
    mcp_server_url: str = "http://127.0.0.1:8080/mcp/"
    mcp_tool_timeout_seconds: float = 10.0

    # ADR-035: the weekly ingest job (src/rag/ingest_job.py) stops after this
    # many new versions in one run — a cap on embeddings spend if a bulk copy
    # into approved/ goes wrong.
    ingest_max_versions_per_run: int = 10

    # Phase 2 (ADR-008): names of the Cloud DLP templates provisioned by
    # infra/dlp.tf. If either one is empty, get_redactor() uses the fake
    # filter (no network calls, no cost) — see src/guards/redaction.py.
    dlp_inspect_template: str = ""
    dlp_deidentify_template: str = ""

    # Phase 8: real PMS credentials (Open Dental — the only PMS in the case
    # with an open, documented API, Business Case §7.3). It is not GCP, so
    # this gate is independent of is_configured_for_gcp: a demo can have GCP
    # configured without an Open Dental test instance connected yet, or vice
    # versa.
    open_dental_developer_key: str = ""
    open_dental_customer_key: str = ""
    open_dental_base_url: str = ""

    # Phase 9 (ADR-016): unlike the other gates in this file, this one is NOT
    # derived from is_configured_for_gcp. DLP and Vertex AI turn on as soon as
    # credentials exist because budget alerts were already in place for those
    # two specific services. Cloud Monitoring had no budget alert yet, so the
    # default here must be False even with a real gcp_project_id — an
    # explicit, separate opt-in is required before emitting a single real
    # cost metric.
    enable_cloud_monitoring_metrics: bool = False

    @property
    def is_configured_for_gcp(self) -> bool:
        """
        True only if there is a real project_id. Useful in Phase 1 so /ready
        can report "ok, but GCP not configured" instead of failing hard when
        someone runs the app locally without credentials yet.
        """
        return bool(self.gcp_project_id)

    @property
    def is_configured_for_open_dental(self) -> bool:
        """True only if all three Open Dental credentials are present — see
        src/booking/opendental.py and get_booking_writer()."""
        return bool(self.open_dental_developer_key and self.open_dental_customer_key and self.open_dental_base_url)


@lru_cache
def get_settings() -> Settings:
    return Settings()
