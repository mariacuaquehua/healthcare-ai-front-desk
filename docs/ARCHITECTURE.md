# Architecture

This file is a static snapshot for anyone reading the repository itself
(an interviewer cloning it, a reviewer without a Claude account). The
living, continuously-updated version — with the full ADR log and
Implementation Status table — is the Architecture Blueprint doc:

**<https://claude.ai/artifact/EqVkRVn3vRTLkeKEdyWVjD>**

Companion doc (Inception-phase PRD, AI-DLC methodology):
**<https://claude.ai/artifact/AKisbf6ypj6Jcw8sRvzJJf>**

## The five incidents this architecture answers

PearlDesk's business case describes five production incidents. Every
major design decision in this codebase traces back to one of them —
this is the rubric a senior reviewer should grade the architecture
against, not a generic "best practices" checklist.

| Incident | Failure mode | What closes it here |
|---|---|---|
| INC-104 | Double-booking from a retried request | Idempotency token (patient + appointment reason) claimed in the `idempotency_ledger` BigQuery table before every PMS write, so it survives restarts and is shared across instances (`src/booking/idempotency.py`, `src/booking/scheduling.py`, ADR-029). A token stuck `pending` alerts and is resolved by a person, never re-claimed. Verified on GCP, including concurrent retries |
| INC-117 | Emergency language was minimized/reassured instead of escalated | Guard Router emergency lexicon forces `route="emergency"` + Post-Guard blocks any reassurance language on the way out, no matter what generated it (`src/guards/guard_model.py`, `src/guards/post_guard.py`) |
| INC-123 | A silent model upgrade changed behavior in production | Explicit version pins (`gemini-3.8-flash`, `gemini-3.5-flash-lite`, `text-embedding-005`), never `latest` — plus a pinned fallback model per role and a `model_fallback` metric and alert, so a retired pin is visible (`src/guards/model_chain.py`, ADR-030), and tracked retirement dates, since the original `gemini-2.5-*` pins were retired (ADR-022) |
| INC-131 | Daily-batched telemetry hid a cost/latency spike until it was too late | Every turn writes one `turn_telemetry` log line with its latency and estimated cost, never aggregated first; log-based metrics alert on p95 latency, cost per turn and turn volume, and `/agents/turn` is rate limited in the app (`src/observability/cost.py`, `src/app/rate_limit.py`, `infra/monitoring.tf`, ADR-028) |
| INC-138 | An outbound SMS went out without consent (TCPA exposure, $500–$1,500/violation) | Consent gate lives inside the MCP tool itself (`send_appointment_confirmation_sms`), not in the calling agent — a compromised prompt can't talk its way around it |

## Request flow

```
caller (voice/SMS)
      │
      ▼
 Redactor (Cloud DLP)  ──strips PII/PHI──▶  Guard Router (Gemini 3.8 Flash, pinned)
      │                                           │
      │                              emergency ───┼─── faq/booking
      │                                 │          │
      │                                 ▼          ▼
      │                         escalate to   Practice Brain (RAG,     Scheduler (ADK LlmAgent,
      │                         human, NOW    BigQuery Vector Search,  Gemini 3.8 Flash, pinned)
      │                                 │      per-practice, versioned)        │
      │                                 │          │                          ▼
      │                                 │          │                  FastMCP tools:
      │                                 │          │                  book_appointment,
      │                                 │          │                  send_sms (consent-gated),
      │                                 │          │                  escalate_to_human
      │                                 ▼          ▼                          │
      └───────────────────────▶  Post-Guard (final safety/PHI review)  ◀──────┘
                                         │
                                         ▼
                                   response to caller
```

Every component above is built behind one injectable interface (a Python
`Protocol`), with two implementations selected by a settings-driven
factory function:

- a **`Fake*` implementation** — no network, no cost, deterministic — used
  by default, in every test, and in CI;
- a **`Real*` implementation** — the actual GCP/third-party client,
  imported lazily so it is never even loaded unless configured — used
  only once the relevant `Settings` fields are populated.

This is the single architectural pattern applied consistently across all
eleven build phases: `Redactor`/`CloudDLPRedactor`, `GuardModel`/
`VertexAIGuard`, `Embedder`/`VertexAIEmbedder`, `PracticeBrainWriter`/
`BigQueryPracticeBrainWriter`, `SchedulerOrchestrator`/
`ADKSchedulerOrchestrator`, `BookingWriter`/`OpenDentalBookingWriter`,
`ConsentGate`/`BigQueryConsentGate`, `PostGuard`/`VertexAIPostGuard`,
`MetricsSink`/`CloudMonitoringMetricsSink`, `LLMJudge`/`VertexAILLMJudge`.

## Technology stack

| Layer | Technology | Why |
|---|---|---|
| Compute | Cloud Run (Docker, Python 3.12) | Scale-to-zero, per-request billing, no cluster to manage |
| Guard model | Gemini Flash (pinned `gemini-3.8-flash`, `global` location) | Fast, low-cost classification at turn-level latency |
| Scheduler model | Gemini Flash (pinned `gemini-3.8-flash`, `global` location) | Composes grounded FAQ answers from retrieved chunks only |
| Post-Guard model | Gemini Flash-Lite (pinned `gemini-3.5-flash-lite`, `global` location) | Cheapest tier for a yes/no safety review of every response |
| Orchestration | Google ADK (Agent Development Kit) | Multi-agent handoff between Guard and Scheduler with typed state |
| Knowledge | BigQuery Vector Search + `text-embedding-005` | Per-practice, versioned RAG with staging→approved promotion and instant rollback |
| Tool layer | FastMCP | Explicit tool scopes, idempotency tokens, one server per PMS integration |
| Storage | Cloud Storage | Staging/approved document flow for the Practice Brain pipeline |
| Infra | Terraform | Reproducible, auditable, portfolio-visible infrastructure-as-code |
| Security | Cloud IAM (least privilege, dataset-scoped where BigQuery supports it; private Cloud Run service), Cloud DLP, Secret Manager | No static credentials; no public invoker; PII/PHI redaction; secrets never in Terraform state |
| Observability | BigQuery (`turn_telemetry`) + Cloud Monitoring/Logging | Per-turn, not daily, so cost and latency anomalies surface immediately |

## ADR log (condensed — see the living blueprint for full alternatives-considered detail)

| # | Decision |
|---|---|
| ADR-001 | Deploy in `us-central1` (BigQuery, DLP, `text-embedding-005`); Gemini is called on the `global` location (ADR-022) |
| ADR-002 | Terraform lives in `infra/` within this same repo, not a separate infra repo |
| ADR-003 | Application Default Credentials for local dev, never a downloaded service-account key |
| ADR-004 | Explicit model version pins + documented warm fallback (INC-123) |
| ADR-005 | Per-turn telemetry in BigQuery, not a daily batch report (INC-131) |
| ADR-006 | MVP evals limited to 3 must-pass scenarios (E-01/E-24/E-25); remaining 22 + GAP-01 moved to a logged Post-MVP backlog |
| ADR-007 | Adopt AI-DLC (Inception → Construction → Operations) retroactively |
| ADR-008 | Cloud DLP connected for real redaction, gated on a confirmed GCP budget alert + quota |
| ADR-009 | VertexAIGuard (Gemini Flash) connected for the Guard Router, with fallback to FakeGuard on API failure |
| ADR-010 | Consent-gate implementation deferred until an outbound action exists (no stub-checking-nothing) |
| ADR-011 | Practice Brain versioning: new rows write `is_active=false`; promotion flips one version on, all others off, in a single write — rollback is just another promote |
| ADR-012 | Guard (Redactor + GuardModel) runs deterministically *before* the Scheduler agent, outside its tool-calling loop — not something the LLM can choose to skip |
| ADR-013 | Consent-gate lives inside the MCP tool itself, not the calling agent — same reasoning as ADR-012, one layer down |
| ADR-014 | Post-Guard is a single mandatory exit point (`_finalize()`) every route must pass through — no branch can return text directly |
| ADR-015 | Open Dental chosen as the one real PMS integration (public, documented API); gated by its own `is_configured_for_open_dental`, independent of GCP config |
| ADR-016 | Cloud Monitoring's activation gate is a standalone, explicit boolean — *not* derived from `is_configured_for_gcp` like every other Real backend — because the user had confirmed budget coverage for DLP and Vertex AI specifically, but not yet for Monitoring |
| ADR-017 | Eval harness always runs the Fake orchestrator in CI (deterministic, free, on every push); the real Vertex AI LLM judge belongs in a separate nightly job (not built yet — KNOWN_GAPS §7). Running the harness for real surfaced two genuine bugs (see `KNOWN_GAPS.md` history) |
| ADR-018 | Closed the IAM gap ADR-017 found: `bigquery.dataEditor` moved from project-scoped to dataset-scoped (`practice_brain` only); `bigquery.jobUser` stays project-scoped because BigQuery's IAM model has no dataset-scoped variant of it and it grants no row-level read access by itself |
| ADR-019 | Documentation close-out: README and `docs/` added to the repository itself |
| ADR-020 | **Written, disabled by default, never applied**: Load Balancer + Cloud Armor edge in `infra/network.tf`, behind `enable_public_edge = false`. The internal-LB-only Cloud Run ingress is not wired yet; enable it with the telephony integration, following the checklist at the top of the file |
| ADR-021 | **Proposed, not implemented**: VPC Service Controls perimeter. Needs a Google Cloud organization, which a personal project does not have |
| ADR-022 | Gemini 2.5 was retired on Vertex AI (404): pins moved to `gemini-3.8-flash` / `gemini-3.5-flash-lite` on the `global` location; retirement dates tracked by hand |
| ADR-023 | Cloud Run service is private in every environment (no `allUsers` invoker); reached with `gcloud run services proxy` |
| ADR-024 | Practice Brain writes use BigQuery load jobs, not streaming inserts, so a freshly ingested version can be promoted (`UPDATE`) immediately |
| ADR-025 | Booking branch classifies book / reschedule / cancel; reschedule and cancel never write an appointment and go to staff |
| ADR-026 | Content lives in `content/approved/<practice_id>/v<N>.md`; ingestion takes the latest version per practice by default, since re-ingesting a version duplicates its chunks |
| ADR-027 | Source-available, view-only license; no author resources in committed files |
| ADR-028 | INC-131: per-turn `turn_telemetry` log line + log-based metrics and alerts (not the BigQuery table); app-level rate limiting with a global per-instance cap in place of Cloud Armor |
| ADR-029 | INC-104: `idempotency_ledger` in BigQuery (MERGE claim + read-back), keyed by patient + appointment reason with a 30-day window; booking turns pay ~2–4 s, Firestore is the post-MVP fix |
| ADR-030 | INC-123: pinned primary → pinned fallback model → deterministic path, every step logged as `model_fallback` and alerted on |
| ADR-031 | Coverage Check moved out of the MVP; agreed design kept in the PRD's Post-MVP Roadmap |
| ADR-032 | CI (pytest, Launch Gate, terraform fmt/validate) built before remote state and WIF, which only CD needs |
| ADR-033 | FastMCP server mounted at `/mcp/`; the ADK booking agent calls its tools over MCP (loopback Streamable HTTP), caller identity in per-turn headers, never in the prompt; deterministic fallback. **Partly superseded by ADR-038**: the agent and its kill switch are gone from `/agents/turn`; the MCP tools remain |
| ADR-034 | Practice Brain ingestion reads only `approved/` in the GCS bucket; approval = copy from `staging/`; access limited to `approved/` by an IAM condition, checked by the Launch Gate |
| ADR-035 | Weekly ingest Cloud Run Job (Mondays 06:00 America/Los_Angeles, Cloud Scheduler) under the `ingestion_pipeline` account; ingests and promotes the newest approved version per practice (never an empty one), skips what is already live, capped per run; rollback = remove from `approved/` + promote the previous version; the app has no Cloud Storage access |
| ADR-036 | One session per call (`call_id`, server-issued if the client has none). INC-131: per-call budget (spend + turns, human handoff with no model call). INC-123: share of booking CALLS that completed, alerting only above a minimum number of calls (PromQL) |
| ADR-037 | Terraform state in GCS (`backend "gcs"`, bucket name in a gitignored `infra/backend.hcl`); the bucket is created once with `gcloud`, outside Terraform, so a `destroy` can never delete its own state. First step of CD |
| ADR-038 | Booking identifies the caller first: multi-turn dialog (name → DOB → BigQuery `patients` registry, hash only → offer 2 times → book via the ledger keyed by `patient_id` + reason). Two model calls per turn: the Guard (safety) and an intent agent that decides the action, reason and slot choice, knowing the dialog stage. Cloud DLP extracts name and DOB; no generative model sees them. New callers go to staff |
| ADR-039 | CD: `deploy.yml` runs after CI passes on `main`, builds the image tagged with the commit SHA and deploys the service and the job. Workload Identity Federation (no keys; only this repository on `main`); the deployer can push images and deploy these two resources only. Terraform stays manual |
| ADR-040 | The booking dialog is the MCP client: on Cloud Run it finds times, books and texts through the FastMCP tools over loopback MCP (`src/booking/tools.py`); in-process in tests. An MCP failure falls back in-process and is recorded as a `model_fallback` |
| ADR-041 | Latency: per-step `timings_ms` in `turn_telemetry`; minimal thinking on Guard, intent and Post-Guard judge; no judge on template text; Guard and intent agent in parallel (the intent is read only after the Guard, never on an emergency) |

## Security & compliance posture

- **Private by default.** The Cloud Run service has no public invoker; only
  identities with `roles/run.invoker` can call it (ADR-023). App-layer auth
  is still open — see `KNOWN_GAPS.md` §6.
- **No static credentials anywhere.** ADC locally; two scoped service
  accounts in production (`app_runtime`, `ingestion_pipeline`), never a
  downloaded key.
- **Least-privilege IAM**, now including dataset-scoped (not just
  project-scoped) grants for BigQuery data-access roles — see ADR-018.
- **PII/PHI minimum-necessary**: the Redactor interface strips anything
  beyond name, callback number, DOB-when-required, and appointment
  purpose before it reaches a model prompt or a log.
- **Secrets never touch Terraform state**: containers are provisioned by
  Terraform; values are uploaded manually via `gcloud secrets versions add`.
- **Idempotent writes** close INC-104; **version-pinned models** close
  INC-123; **consent-gated outbound actions** close INC-138.
- **Cost-gated activation**: every paid GCP service's Real backend is
  wired in only after the user confirmed a budget alert/quota exists for
  that *specific* service — this was asked, and answered differently,
  for DLP, Vertex AI, and Cloud Monitoring (see ADR-016).

See [`KNOWN_GAPS.md`](KNOWN_GAPS.md) for what is explicitly not covered
by any of the above yet.
