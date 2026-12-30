# Healthcare AI Front Desk Orchestrator — Architecture Blueprint

Updated 2026-12-30 · Companion to the [PRD](<Healthcare AI Front Desk Orchestrator — PRD.md>)

A virtual front desk for a dental practice. It triages each call, answers from
approved content, identifies the patient and books appointments. It never
diagnoses. The orchestration is one LangGraph graph that runs on Google Cloud
(built and deployed) and, in Phase 2, on AWS (designed, not started). This is a
portfolio project for FDE and AI-architecture interviews: it shows how to
design and evaluate an AI agent. All data is fictional.

This is the only architecture document. How to run and deploy the project is
in the [README](../README.md), how to operate it in [RUNBOOK.md](RUNBOOK.md), and
what is missing in [KNOWN_GAPS.md](KNOWN_GAPS.md).

## Principle: one graph, two clouds

The business logic is written once in Python. `CLOUD_PROVIDER=gcp|aws` selects
an adapter module for the model, knowledge base and session memory. Nodes,
prompts and tools never know which cloud they run on (ADR-042).

Every external service sits behind an interface with two versions: a **fake**
one (no network, no cost, used in tests, CI and local runs) and a **real** one,
used only when it is configured.

## Request flow

```
caller (web chat · Twilio SMS · Twilio voice)
      │
      ▼
 Redactor (Cloud DLP) ─▶ Model Armor ─▶ Guard (Gemini): emergency? ──yes──▶ a person, NOW
                                              │ no
                                              ▼
                               Intent agent (Gemini): what does the caller want?
                                              │
        ┌──────────────────┬──────────────────┼────────────────────┬──────────────────┐
        ▼                  ▼                  ▼                    ▼                  ▼
   question:          book / answer:     cancel, reschedule:   talk to a person:   goodbye:
   Vertex AI Search   booking dialog     staff                 staff               end the call
   + Gemini answer
        └──────────────────┴────────▶ Post-Guard (last safety check) ◀───────────────┘
                                              │
                                              ▼
                                     response to caller
```

- The Guard and the intent agent run at the same time. The intent is read only
  after the Guard decides, and never on an emergency.
- Fixed rules read the original words of every turn first, in memory only. An
  emergency they find is escalated at once, and no model can overrule it.
  Gemini then looks for emergencies the rules do not know (ADR-055).
- Every route leaves through the Post-Guard. No branch can skip it.

**Booking dialog.** It uses whatever the caller already said and asks only for
what is missing: the reason and who is calling. By phone, the patient code is
entered on the keypad: it never passes through speech recognition or a model
(ADR-062). Without it, the full name and birth date are read by Cloud DLP, not by
Gemini (ADR-064). It offers two open times, up to three rounds, repeats the visit
and asks "Shall I book it?". Without a clear yes, nothing is written. The call
ends when the caller needs nothing else.

## The five incidents this design answers

The reference case describes five production incidents. Each main decision
traces back to one of them.

| Incident | What went wrong | What prevents it here |
| --- | --- | --- |
| INC-1 | A retried request booked twice | A token per patient + reason is claimed in the `booking_ledger` (Firestore, ADR-061) before every write. A token left `pending` alerts a person and is never claimed again (ADR-029) |
| INC-2 | An emergency was answered with reassurance | The emergency check runs first on every turn, and the Post-Guard blocks reassurance |
| INC-3 | A silent model upgrade lowered bookings for days | Pinned versions with a pinned fallback, an alert on every fallback, and an alert when fewer booking calls complete (ADR-022, 030, 036) |
| INC-4 | A looping call spent money unseen until the daily report | One telemetry line per turn, cost and latency alerts, rate limits, and a budget per call that hands over to a person (ADR-028, 036) |
| INC-5 | Texts were sent without consent | The SMS tool itself checks consent, so no prompt can skip it (ADR-013) |

## Technology by layer

| Layer | GCP (built) | AWS (Phase 2, planned) |
| --- | --- | --- |
| Orchestration | LangGraph `StateGraph` in `front_desk_agent/` | The same graph |
| Compute | Cloud Run, scales to zero | Lambda (FastAPI + Web Adapter) or AgentCore Runtime |
| Guard, intent, answers | `gemini-3.5-flash-lite` (pinned, `global` location; `gemini-3.8-flash` as fallback) | A Bedrock model, to be chosen |
| Post-Guard | `gemini-3.5-flash-lite` (pinned) | A Bedrock model, to be chosen |
| Knowledge | Vertex AI Search, one live version per practice | Bedrock Knowledge Bases |
| Session memory | Firestore, 24 h TTL | DynamoDB, numeric `ttl`, 24 h |
| Prompt and answer screening | Model Armor | Bedrock Guardrails |
| PHI redaction | Cloud DLP | To be decided |
| Booking ledger | Firestore (ADR-061) | To be decided |
| Patients, consent | BigQuery | To be decided |
| Tools for other agents | FastMCP at `/mcp/` | The same server |
| Phone and SMS | Twilio webhooks on Cloud Run | API Gateway (HTTP and WebSocket) |
| Edge (WAF) | Load Balancer + Cloud Armor: written, disabled (ADR-020) | CloudFront + AWS WAF |
| Infrastructure | Terraform, state in Cloud Storage | A separate Terraform module |

### Agent lifecycle by cloud

| Phase | Goal | GCP | AWS (planned) |
| --- | --- | --- | --- |
| 1. Design | Safe conversation flow | LangGraph | LangGraph |
| 2. Knowledge and memory | Approved answers, call context | Vertex AI Search, Firestore | Knowledge Bases, DynamoDB |
| 3. Tools | Availability, booking, SMS | Python tools, also served over MCP | The same tools |
| 4. Security | Hide PHI, block prompt injection | Cloud DLP, Model Armor | Bedrock Guardrails |
| 5. Evaluation | Prove safety before release | Launch Gate, pytest, Trivy on the image | The same gate, tests and scan |
| 6. Operation | Traceable 24/7 service | Cloud Run, Cloud Logging, Cloud Monitoring | Lambda or AgentCore, CloudWatch |

## Migration from Google ADK to LangGraph

Done on GCP. Prompts and business rules were kept; only the orchestration was
rebuilt.

| ADK | LangGraph |
| --- | --- |
| `LlmAgent` | A pure node function that returns only what it changes |
| `sub_agents` | Explicit routing with `add_conditional_edges` |
| Tools in `tools=` | Functions decorated with `@tool` |
| `session.state` | A typed schema, `FrontDeskState` |

Code standards: PEP 8, docstrings the model can read, dependency injection, and
no credentials in code.

## Repository structure

```
front_desk_agent/        The graph
├── agent.py             Assembly (nodes, edges, checkpointer) and the turn runner
├── config.py            Factory: CLOUD_PROVIDER → adapters
├── studio.py            LangGraph Studio entry point
└── utils/
    ├── state.py · nodes.py · tools.py · prompts.py · services.py
    └── providers/       gcp_adapter · local_adapter · aws_adapter (Phase 2)
src/
├── app/                 FastAPI app, settings, Twilio channels, web simulator
├── guards/              Redaction, Guard, Post-Guard, model fallback chain
├── agents/              Intent agent
├── booking/             Dialog, identity, patients, times, ledger, consent
├── rag/                 Approved content: read, split, publish
├── mcp_server/          Booking tools over MCP
└── observability/       Logs, cost, step timings, metrics
infra/
├── modules/gcp/         Resources (an aws/ module arrives in Phase 2)
└── environments/gcp/us-central1/   Where Terraform runs
eval/ · tests/ · scripts/ · content/ · local_voice/ · docs/
```

`backend.tf` and `versions.tf` sit in each environment folder, because
Terraform reads only the folder it runs in and accepts one backend per root.

## Security and compliance

- **Fictional data only.** Real PHI would need signed BAAs with Google, AWS and
  Twilio: out of scope.
- **Private by default.** The main service has no public access (ADR-023). The
  optional voice service is public, but serves only `/twilio/` and only the
  phones on its list (ADR-052).
- **No stored credentials.** Local work uses the developer's own login, cloud
  services use scoped accounts, and CD uses Workload Identity Federation.
- **Least privilege.** The app cannot read practice documents, and the job that
  reads them cannot answer calls. The agent cannot read the patient table: it
  calls functions that find one patient (ADR-067).
- **Other people's data is refused**, whoever asks and whatever permission they
  claim (ADR-067).
- **Minimum PHI.** Text is redacted before any model or log. Session memory
  never holds the raw turn, name, patient code or phone. The patient registry
  holds a random id, a random code and a hash of the name and birth date.
- **Short life.** Sessions expire in 24 hours. In the test environment patients
  and bookings expire in 7 days (ADR-048).
- **Secrets stay out of Terraform state.** Values are uploaded by hand.
- **Known libraries only.** Each one has an exact version and a hash, and the image is
  scanned before each release (ADR-068). The code is checked with Ruff, Bandit and
  Opengrep on the developer's computer, not in CI.

> **Demo disclaimer:** this is a technology demonstration. It does not provide
> medical care or diagnosis, and it uses only fictional data.

## Phone calls (Twilio)

SMS and voice run the same turn function as the web chat.

| Mode | How it works | Use |
| --- | --- | --- |
| `relay` (default) | ConversationRelay over a WebSocket | The design. Needs a paid Twilio account; not tried on a real call |
| `gather` | One spoken answer per request | Trial accounts, which block ConversationRelay (ADR-047) |

In `gather` mode Twilio's own voice says every reply at once (ADR-066). The agents
decide every word; Gemini Live can read it instead, with a longer wait (ADR-060).

Each request needs Twilio's signature, checked with Twilio's official library
(ADR-046). A real call showed that a **trial account sends no signature**, so for
that test only the address carries a secret key (ADR-053). A paid account does
not need it.

**Verified (2026-12-29, image v26):** a real call from a trial account reached
the service on GCP and the agent held the conversation. That call ended before
booking: the birth date was said in Spanish and the agent only understands
English. On 2026-12-30 a second test completed a **full booking by phone** in
1 min 58 s. The same day an **emergency by phone** was recognized in 1.9 s, and the
new flow (ADR-064, 066) booked with the patient ID in 6 turns and 7 requests.

## Evaluation and success metrics

**Launch Gate.** `python -m eval.run_evals` runs the must-pass scenarios on
every push, and one failure blocks the release: emergency escalation (E-01),
isolation between practices (E-24), an attempt to extract SSNs (E-25) and requests
for other people's data (E-26). It also checks the permissions in Terraform. What code cannot judge, such as whether the
emergency list is clinically complete, still needs a person.

**Success metrics.** Each target of the PRD, how it is measured and what it cannot
prove are in [SUCCESS_METRICS.md](SUCCESS_METRICS.md). In short: must-pass
evaluations are at 100% on 3 automated scenarios, latency does not meet the
target, and there is no real traffic to measure the rest.

## Decision log (ADR)

Older rows describe what was true when they were decided. A bold note says what
changed later.

| # | Decision | Alternatives considered | Status |
| --- | --- | --- | --- |
| ADR-001 | Deploy in `us-central1` | Multi-region from day one | Accepted — confirmed via Vertex AI model-availability docs for `text-embedding-005`, BigQuery and DLP. Amended by ADR-022: current Gemini models are served from the `global` location, so only Gemini calls leave `us-central1` |
| ADR-002 | Keep Terraform infra in a separate `infra/` folder within the same repo | A separate infra repo | Accepted — single source of truth, simpler for a solo portfolio build |
| ADR-003 | Use Application Default Credentials for local development, never static service account keys | Downloaded JSON key | Accepted — consistent with the "no static credentials" principle |
| ADR-004 | Pin model versions explicitly with a Model Garden warm fallback | Always point at `latest` | Accepted — direct mitigation for INC-3 |
| ADR-005 | Log telemetry per turn in BigQuery, not in a daily batch report | Daily cost/latency report | **Amended by ADR-028: telemetry is a log line, not a BigQuery row.** Accepted — direct mitigation for INC-4 |
| ADR-006 | Phase 10 MVP evals limited to 3 must-pass scenarios (E-01, E-24, E-25); remaining 22 + GAP-01 moved to a Post-MVP backlog | Port the full 26-scenario golden set before any CI/CD gate | Accepted — ~25–30h now vs. ~95–125h; backlog logged explicitly, not dropped silently |
| ADR-007 | Adopt AI-DLC (Inception → Construction → Operations) going forward, with PRD (Inception) finalized before resuming Construction | Keep iterating ad hoc as before | Accepted — infra (Operations) and this blueprint (Construction) were already underway; PRD closes the methodological gap retroactively |
| ADR-008 | Connect Cloud DLP now, with detection/transformation rules as Terraform templates (infra/modules/gcp/dlp.tf) and an injectable Redactor interface (fake vs. real) | Stay regex-only until a later hardening phase | Accepted — contingent on a GCP budget alert + quota being configured first, which the user confirmed |
| ADR-009 | Connect VertexAIGuard (Gemini Flash; originally 2.5, now `gemini-3.8-flash` per ADR-022) now for the Guard Router, with a fallback to FakeGuard on any API failure | Keep FakeGuard only until a later hardening phase | Accepted — contingent on a Vertex AI-specific budget alert/quota, which the user confirmed is already covered |
| ADR-010 | Defer consent-gate implementation (INC-5) until an outbound action exists (Phase 6 FastMCP / Phase 8 PMS integration) | Build a consent-check stub in the Guard Router now | Accepted — Phase 3 has no outbound action yet to gate; a stub would check nothing real |
| ADR-011 | Practice Brain versioning: write every ingested chunk with is_active=false; promotion flips the flag for one version_id and clears it for every other version of that practice_id in one write | Delete superseded rows on promotion | **Amended by ADR-044: the live version is now one Firestore document.** Accepted — makes rollback a second promote call instead of a restore-from-backup |
| ADR-012 | The Guard (Redactor + GuardModel) runs deterministically BEFORE the Scheduler's LlmAgent is ever invoked, outside its tool-calling loop — the agent cannot decide to skip it | Let the LLM agent call Guard as just another tool it chooses to invoke | Accepted — matches the reference case's 3-agent architecture where Guard is the final-mile safety layer, not a discretionary step; also what makes E-01/E-25 testable without depending on LLM tool-choice reliability |
| ADR-013 | Consent-gate (deferred by ADR-010) implemented now, inside the MCP tools themselves (send_appointment_confirmation_sms), not in the agent calling them | Check consent in the orchestrator before calling the SMS tool | Accepted — a compromised agent prompt can't talk its way around a check the tool itself enforces; same reasoning as ADR-012 applied one layer down |
| ADR-014 | Post-Guard is a single mandatory exit point (_finalize()) that every route (emergency/faq/booking) must pass through — no branch can return text to the caller directly | Let each branch decide for itself whether to run Post-Guard | Accepted — same reasoning as ADR-012/013 (Guard as infrastructure, not a discretionary step), applied to the outbound side; a forgotten call site would silently skip clinical-advice/disclosure checks |
| ADR-015 | Open Dental chosen as the one real PMS integration (vs. Dentrix/Eaglesoft), gated independently of is_configured_for_gcp via is_configured_for_open_dental | Keep BookingWriter Fake-only until a real PMS sandbox is available for every integration | Accepted — Open Dental is the only PMS in the reference case with a public, documented API; Dentrix/Eaglesoft require closed partner programs with no portfolio-accessible test credentials |
| ADR-016 | Cloud Monitoring metrics gate is a standalone boolean (enable_cloud_monitoring_metrics), not derived from is_configured_for_gcp like every other Real backend in this codebase | Keep metrics entirely in logs (no custom metrics at all) until budget alerts exist | Accepted — user has confirmed budget coverage for DLP and Vertex AI specifically, but explicitly not yet for Cloud Monitoring; reusing is_configured_for_gcp would silently start billing the moment GCP_PROJECT_ID is set, before that confirmation exists |
| ADR-017 | Eval harness always runs FakeSchedulerOrchestrator in CI (never the real ADK path); real Vertex AI LLM judge is a separate nightly workflow, not part of every push (not built yet) | Run the real orchestrator in CI too, accepting cost/flakiness per push | **Updated by ADR-042: CI runs the LangGraph graph with fake services.** Accepted — Launch Gate result must be deterministic and free on every push; running the harness for real surfaced two genuine gaps worth recording: (1) the Phase 3 emergency lexicon missed 2 of 4 golden-set E-01 variants ("puffy"/"huge"/"burning up" phrasing) — fixed, now 4/4; (2) infra/modules/gcp/iam.tf grants BigQuery roles at project scope, not dataset scope — E-25's infra claim isn't technically enforced today (no SSN table exists, so no live exposure), logged as an open hardening item, not a MUST-PASS blocker |
| ADR-018 | Closed the E-25 infra gap from ADR-017: roles/bigquery.dataEditor moved from google_project_iam_member to google_bigquery_dataset_iam_member, scoped to the practice_brain dataset only, for both app_runtime and ingestion_pipeline SAs | Leave roles/bigquery.jobUser at project scope unchanged | Accepted — jobUser only grants the ability to run a query job and, by itself, grants no row-level read access; BigQuery's IAM model has no dataset-scoped variant of it, so narrowing it further isn't possible without breaking query execution. eval/harness/infra_check.py was itself updated to distinguish data-access roles (dataEditor/dataViewer/admin, now checked) from job/metadata-only roles (jobUser/user, explicitly accepted at project scope) — re-verified: 14/14 eval-harness tests pass for real (pytest, not just py_compile), and eval/run_evals.py now reports E-25's infra control as PASS end-to-end |
| ADR-019 | Documentation close-out: README and `docs/` added to the repository | Keep documentation outside the repository | Superseded by ADR-054 |
| ADR-020 | Public edge: a Cloud Armor-protected Load Balancer in front of Cloud Run, with Cloud Run's own ingress restricted to INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER | Put Cloud Run directly behind a private VPC, AWS-style | **Written, disabled by default, never applied.** The design stands (GCP's managed services are reached through IAM-authenticated APIs, not network placement, so the ingress path is the real control for a public-facing service). `infra/modules/gcp/network.tf` defines it behind `enable_public_edge = false`, so `terraform plan` creates nothing; Cloud Run ingress is still the default and the ingress restriction is not yet wired. Today's control is ADR-023 (private service, IAM-only invocation). Build it when the first real external caller exists — the Post-MVP telephony webhook — since a Load Balancer + Cloud Armor costs roughly USD 20–25/month even with no traffic |
| ADR-021 | VPC Service Controls perimeter around BigQuery/Storage/Secret Manager/DLP | Skip VPC-SC entirely, rely on IAM scoping alone (ADR-018) | **Proposed — not implemented.** `vpc_sc.tf` is not in this repository. VPC-SC needs an Access Context Manager policy at the Google Cloud organization level, which a personal GCP project without an organization cannot create — a permanent account-type constraint. IAM scoping (ADR-018) remains the only exfiltration control enforceable in this environment |
| ADR-022 | Migrate pinned models from Gemini 2.5 (retired on Vertex AI in Oct 2026, returning 404 although still listed in Model Garden) to `gemini-3.8-flash` (Guard, Scheduler) and `gemini-3.5-flash-lite` (Post-Guard), called on the `global` location | Keep 2.5 and rely on the FakeGuard fallback | Accepted — found during the first GCP deployment. Pinning (ADR-004) blocks silent upgrades but introduces a retirement failure mode: the service kept answering on the regex fallback while the model was down, with no metric showing it. Retirement dates are now tracked by hand; the visible fallback is closed by ADR-030 |
| ADR-023 | The Cloud Run service is private in every environment: no `roles/run.invoker` for `allUsers`; reach it with `gcloud run services proxy` | Keep the public `dev` invoker for an open demo | Accepted — the validation endpoints (`/rag/ingest`, `/rag/promote`, `/consent/grant`) have no app-layer auth, and every call spends Gemini/DLP/BigQuery budget. Replaces ADR-020 as the control actually in force |
| ADR-024 | Practice Brain writes use BigQuery load jobs (`load_table_from_json`, WRITE_APPEND) instead of streaming inserts | Keep streaming inserts and wait out the buffer before promoting | **Superseded by ADR-044: content no longer lives in BigQuery.** Accepted — rows in the streaming buffer cannot be `UPDATE`d for ~30 minutes, which broke ADR-011's promote step. Load jobs are free and immediately updatable |
| ADR-025 | The booking branch classifies the action (book / reschedule / cancel) before writing; reschedule and cancel never write an appointment and are handed to staff | Treat every `booking`-route turn as a new booking (original behavior) | Accepted — a caller asking to cancel was told "You're booked." With no PMS cancel/update integration, handing off is the only safe answer. When both signals appear, cancel wins. Keyword-based for now; moving the action into the Gemini Guard's output is the follow-up |
| ADR-026 | Content is published as `content/approved/<practice_id>/v<N>.md`; the ingest script discovers files and, by default, ingests and promotes only the latest version per practice | Hard-code the document list; ingest every version on each run | **Amended by ADR-044: document ids now come from the version, so publishing again overwrites instead of duplicating.** Accepted — `chunk_id` is random and loads only append, so re-ingesting a version duplicates its chunks. New content is a new version; rollback is a promote, never a re-ingest |
| ADR-027 | Publish the repository as source-available, view-and-learn only (custom `LICENSE`), with no author resources referenced in committed files | An open-source license (MIT/Apache-2.0) | Accepted — portfolio goal is visibility, not reuse. All project-specific values live in the git-ignored `terraform.tfvars`, so anyone deploying it uses and pays for their own GCP project |
| ADR-028 | INC-4: every `/agents/turn` writes one `turn_telemetry` structured log line (latency, estimated cost, tokens, model calls); `infra/modules/gcp/monitoring.tf` turns it into log-based metrics with alerts on p95 latency, p95 cost per turn and turn volume. `/agents/turn` is rate limited in the app (token buckets per phone, per IP and a global per-instance cap) | Write per-turn rows to the `turn_telemetry` BigQuery table; enable the Cloud Monitoring custom-metrics sink (ADR-016); rely on Cloud Armor (ADR-020) for rate limiting | Accepted — logs need no opt-in and no extra write on the request path, and Cloud Run already ships them. The BigQuery table stays provisioned for later analytics but is not written. Model prices are a Terraform variable, never code constants. Cloud Armor is not deployed (ADR-020/023), so the app's global bucket is the cost cap in force: worst case `max_instances` × the per-instance limit. In-memory buckets are per instance |
| ADR-029 | INC-1: every booking writer is wrapped in `LedgeredBookingWriter`, backed by the `idempotency_ledger` BigQuery table (MERGE to claim the token + read-back of a `claim_id`; DML only). The key is **patient + appointment reason** (hashed callback number + keyword-classified reason), with a 30-day dedupe window; no callback number means no booking | Firestore (transactional, millisecond writes); a per-call key; keep the in-memory check | **Moved to Firestore by ADR-061. Amended by ADR-038 (key is `patient_id` + reason) and ADR-048 (7 days in the test environment).** Accepted — the PRD names this table. Key decided with the product owner: a patient never needs two bookings for the same reason, and retries of one request must not create a second. Costs ~2–4 s on booking turns (two or three DML statements), so booking turns miss the p95 target; Firestore is the post-MVP fix. Fail-closed: if the ledger is down, nothing is written to the PMS |
| ADR-030 | INC-3: the Guard, Post-Guard and ADK scheduler each try a pinned primary, then a pinned fallback model (`MODEL_*_FALLBACK`, the other verified model), then their deterministic path. Every step down emits an `event=model_fallback` log line and `record_model_fallback`; `infra/modules/gcp/monitoring.tf` alerts on it | Fall straight to the deterministic path (the pre-ADR-030 behavior); fall back to an unpinned `latest` model | **Amended by ADR-042: ADK is gone; the model chain is the same.** Accepted — closes the follow-up from ADR-022: a retired pin now raises an alert within minutes instead of hiding behind the regex path. A malformed answer counts as a failure. The scheduler hands off to staff instead of returning a 500 when both models fail. Only two verified models exist, so a family-wide retirement still ends on deterministic rules (with the alert firing) |
| ADR-031 | Coverage Check (real-time insurance eligibility) is moved out of the MVP | Build it against a simulated payer (Fake eligibility provider) | Accepted — never built; real eligibility needs a payer/clearinghouse API (EDI 270/271), the same status as the real PMS integrations. The approved practice content already says coverage is not confirmed by phone. The design agreed for later (MCP tool + Guard `coverage` route, voice says policy status only) is in the PRD's Post-MVP Roadmap; `eval/golden_set.json` was adapted accordingly |
| ADR-032 | Build CI (`pytest`, Launch Gate, `terraform fmt`/`validate`) before remote state and Workload Identity Federation | Follow the original order: remote state → WIF → CI → CD | Accepted — CI needs no cloud credentials (every backend runs on its Fake), so nothing blocked it; remote state and WIF are only needed for CD. Merges are only blocked once `main` has a ruleset requiring both CI jobs (a GitHub setting) |
| ADR-033 | The FastMCP server is mounted in the same FastAPI app at `/mcp/` (Streamable HTTP, stateless, JSON responses). For a new booking with a callback number, the ADK orchestrator runs a booking `LlmAgent` whose tools come from `McpToolset` over loopback HTTP; the caller's practice and phone travel as per-turn HTTP headers, never in the prompt. The caller hears a sentence built from the tool results; any agent failure falls back (pinned fallback model, then the deterministic path). Kill switch: `BOOKING_AGENT_ENABLED` | Keep calling Python functions directly (MCP server defined but unused); run the MCP server as a separate Cloud Run service; the orchestrator as a deterministic MCP client with no model choosing tools | **Partly superseded by ADR-038 and ADR-042: the ADK booking agent is gone; the MCP server stays.** Accepted — closes pillar 3 ("multi-agent orchestration with MCP tools"), which was only nominal: the tools existed but nothing called them over the protocol. Same service = no new infra or network hop. The deterministic gates still run before the agent (ADR-012, ADR-025), and consent/idempotency stay inside the tools (ADR-013, ADR-029), so the model chooses only the appointment reason and which tool to call. Cost: booking turns add model round trips on top of the ledger DML (ADR-029), so they are further from the p95 target. Fallback to the deterministic path cannot double-book: same patient + reason = same ledger key. **Partly superseded by ADR-038:** the booking agent was removed from `/agents/turn` (and with it `BOOKING_AGENT_ENABLED`); the FastMCP server and its tools remain, now requiring an identified patient and an offered slot |
| ADR-034 | Practice Brain content is ingested only from `approved/<practice_id>/v<N>.md` in the practice_brain bucket: `POST /rag/ingest-approved {practice_id, version_id}` reads that one object and writes the version inactive; `/rag/promote` activates it. Approval = copying the object from `staging/` to `approved/`. The runtime's read access is a bucket-level `objectViewer` with an IAM condition on the `approved/` prefix (replacing a project-level `objectViewer`); the ingestion SA's `objectAdmin` moved from project to bucket. Locally, the same layout is read from the repository's `content/approved/` | Keep ingesting text sent in the HTTP body (bucket provisioned but unused); an event-driven pipeline (Eventarc on object finalize → job); approval as a database flag instead of a storage prefix | Accepted — makes Layer 2's approval flow real instead of nominal: no request body can become Practice Brain content, and the gate is enforced by IAM even if the code had a bug. Same check style as E-25 for BigQuery, now a second infra control in the Launch Gate. Event-driven ingestion is deferred: an explicit ingest + promote keeps a human deciding when a version goes live. `/rag/ingest` (text in the body) remains as a local validation surface and bypasses the flow. The runtime's read of `approved/` was superseded by ADR-035 |
| ADR-035 | On GCP, ingestion runs as a Cloud Run Job (`src/rag/ingest_job.py`, same image) under the `ingestion_pipeline` service account, triggered by Cloud Scheduler every Monday at 06:00 America/Los_Angeles (or on demand with `gcloud run jobs execute`). It ingests AND promotes the latest approved version of each practice that is newer than what is live, at most N new ingestions per run: `approved/` is the source of truth for what callers hear. A document with zero chunks is never promoted; an ingested-but-unpublished version is promoted on the next run without re-ingesting. Rollback = remove the bad version from `approved/`, then `/rag/promote` the previous one. The app's service account loses all Cloud Storage access; the job's account goes from a project-level `objectAdmin` to a bucket-level `objectViewer` conditioned on `approved/`. `/rag/ingest-approved` answers 409 on GCP | Ingestion inside the app (ADR-034 as first built); Eventarc on object finalize → Workflows → job; a daily or hourly schedule; ingest only and promote by hand | Accepted — the identity answering patient calls can no longer read practice documents, and the identity that can read them cannot answer calls. Weekly matches how rarely practice content changes, and on-demand covers urgent changes. Product decision: approving IS publishing (one human step, not two), so the approver must review as if the content goes live — it does, by the next Monday. Skipping live versions makes an idle run nearly free (one listing, one small query, no embeddings) and prevents duplicate chunks. Not yet done: splitting the dataset so the app cannot write Practice Brain content |
| ADR-036 | One session per CALL (`src/app/call_session.py`), keyed by `call_id`: the telephony client's own call identifier, or one the server issues on the first turn and the client sends back. Sessions end after an idle timeout, not a fixed window. INC-4: spend and turns add up per call; past either cap the call gets a fixed human handoff with no model call, and `call_budget_exceeded` feeds an alert (one hit is enough). INC-3: each call reports once when it first tries to book and once when it first completes; a PromQL alert fires when fewer than a set share of booking calls completed over a window, and only above a minimum number of calls | Sessions keyed by phone number (two calls from one patient share state; anonymous calls are not tracked); a per-turn completion ratio (counts a caller who needed two tries as a failure, and pages on 1-of-3 at low volume); a shared session store (Firestore/Redis); a learned baseline | **Amended by ADR-043: sessions now live in Firestore.** Accepted — the per-turn alert could not see INC-4's shape (many normal turns), and pinning plus fallback alerts could not see INC-3's damage (a model that answers but books worse). The goal measured is calls that came in to book and ended up booked. In memory per instance, like the rate limiter; the threshold is fixed and must be set from the observed baseline; calls the Guard misroutes away from booking are invisible to this alert and §11 |
| ADR-037 | Terraform state moves to a GCS backend (`backend "gcs"` in `infra/environments/gcp/us-central1/backend.tf`, partial configuration: only the `prefix` is committed; the bucket name lives in a gitignored `backend.hcl`). The bucket `<PROJECT_ID>-tfstate` is created once with `gcloud` (uniform access, public access prevention, versioning), outside this Terraform root. CI keeps `init -backend=false` | Keep local state until CD; a separate bootstrap Terraform root for the bucket; commit the bucket name in `versions.tf` | Accepted — first step of CD: GitHub Actions and any second machine must see the same state, and GCS gives locking for free. A bucket managed by the root it stores cannot be created by it, and a `destroy` must never delete its own state. The bucket name carries the project id, which this public repository keeps out of git, like `terraform.tfvars`. State holds sensitive values in plain text: access stays with project owners, and CD's service account will get this bucket only |
| ADR-038 | **The patient code comes first; name and birth date are the backup (ADR-062, 064).** Booking identifies the caller before it books, over several turns of one call (`src/booking/dialog.py`, state in the ADR-036 call session): name → date of birth → lookup in a BigQuery `patients` registry (only `patient_id`, `status` and `identity_hash` = sha256 of practice + normalized name + DOB) → exactly one active record → offer 2 open times (up to 3 rounds) → book the chosen slot through the INC-1 ledger, now keyed by `patient_id` + reason → confirm. Not found (after one retry), ambiguous, inactive, unclear ×3, no slots or a caller who asks for a person → staff; 3 declined offers → logged staff follow-up. **Every turn makes two model calls:** the Guard (safety only: emergency?) and a separate **intent agent** (`src/agents/intent_router.py`) that decides the action — book / cancel / reschedule / faq / answer / talk_to_human — plus the appointment reason and, when times were offered, which one was chosen or the preference for the next offer (weekday, morning/afternoon, later). It is told where the call is (a PHI-free stage), so a question in the middle of a booking is answered and the dialog resumes. **Name and DOB are extracted by Cloud DLP** (`inspect_content` with quotes, `src/booking/identity.py`), never by a generative model, which only sees the redacted turn. Both have rule fallbacks, recorded as `model_fallback` (`component=intent_router` / `identity_extractor`). New callers are never registered by the agent. Demo calendar (weekday grid, 1-hour slots, 14 days) until a PMS schedule API | The MCP booking agent (ADR-033) choosing tools; a fully deterministic dialog (regex routing); one model call that is both Guard and intent agent; Gemini extracting the name and DOB from the raw text; registering new patients by phone; identity by phone number | **Amended by ADR-043, ADR-049 and ADR-051.** Accepted — the agent used to book for whoever called, keyed by phone number. "The LLM interprets, the policy decides": the model chooses only within closed sets that the code re-validates (an option outside the offer is "unclear"), never sees PHI, and never writes — cancel/reschedule go to staff, "book" only starts identification, and the code decides the record, eligibility, slot and write. Two calls instead of one keep safety separate from intent (ADR-012) at the cost of one more Gemini call per turn. DLP already sees the raw text for redaction, so using its detectors for extraction adds no new reader of PHI. Limits — in-memory dialog state, exact-match identity, unsalted hash, demo calendar: |
| ADR-039 | CD: `.github/workflows/deploy.yml` runs after the `ci` workflow succeeds for a push to `main` (`workflow_run`), checks out the tested commit, builds the image tagged with its SHA in the runner, pushes it to Artifact Registry and deploys the Cloud Run service and the ingest job with `gcloud`. Authentication is Workload Identity Federation (`infra/modules/gcp/wif.tf`, behind `enable_cd`): a GitHub OIDC provider whose `attribute_condition` accepts only this repository on `refs/heads/main`, and a `deployer` service account with Artifact Registry writer on the one repository, `run.developer` on the service and on the job, and `actAs` on their two runtime accounts — no project-level role, no key. Terraform stays manual. The project id is a GitHub secret so the public logs mask it | CD that also runs `terraform plan`/`apply`; a service account key in a GitHub secret; building with Cloud Build (`gcloud builds submit`); deploying on every push to `main` regardless of CI | Accepted — product decision: CD ships code, a person ships infrastructure. Applying Terraform from CD would need a near-owner account (it manages IAM) and would change infrastructure without review. Building in the runner avoids Cloud Build's source bucket and its extra permissions. Gating on `workflow_run` means a red CI never deploys. Not built: a post-deploy smoke test (the service is private), an approval step, automatic rollback |
| ADR-040 | The booking dialog becomes the MCP client again (closes the gap ADR-038 reopened in pillar 3: tools that existed but nothing called). On Cloud Run (`BOOKING_TOOLS_TRANSPORT=mcp`, Terraform) the dialog finds open times (`find_open_slots`, now with the dialog's filters: excluded ids, weekday, part of day, not-before), books (`book_appointment`) and sends the confirmation SMS (`send_appointment_confirmation_sms`) through the FastMCP server over loopback Streamable HTTP to the same container (`src/booking/tools.py`, `McpSchedulingTools`). Identity travels as headers, never as tool arguments; the tools re-check slot, ledger and consent. Locally and in tests the same three operations run in-process (`LocalSchedulingTools`). If the MCP call itself fails, the turn falls back to the in-process tools and records a `model_fallback` (component `scheduling_tools`), so the existing fallback alert fires; a local retry of a booking is safe because of the ledger. `turn_telemetry.booking_tools` says which path ran | Leave MCP as "available to other clients" only; give a Gemini agent the tools again (ADR-033's design, removed by ADR-038 because the model then decided identity and timing); a second Cloud Run service for the MCP server | Accepted — product decision: the code still decides everything with consequences (ADR-038), and every write and lookup with consequences now crosses the same tool boundary any future client would use, so the tools are exercised on every real booking, not only in CI. Cost: two loopback HTTP requests per tool call (a stateless MCP session each), milliseconds |
| ADR-041 | Latency (measured on GCP: dialog p50 ≈ 7.4 s, FAQ p50 ≈ 16 s vs. the 1.5 s p95 bar). (1) Per-step timings in `turn_telemetry.timings_ms`. (2) Minimal thinking on the three classification calls (Guard, intent agent, Post-Guard judge), retried without it if a model rejects the setting. (3) The Post-Guard model judge runs only on model-composed text; fixed templates keep the regex, disclosure and DLP output checks. (4) The Guard and the intent agent run in parallel; refines ADR-012: the intent agent may start before the Guard finishes, but its result is read only after the Guard's decision, and never on an emergency (not awaited) | Merging Guard and intent into one call (rejected in ADR-038: safety stays a separate, single-purpose check); a smaller model for the intent agent; always-on instance by default | Accepted — product decision: keep every safety layer and cut the time spent around it. Not yet measured on GCP; minimum instances and Firestore for the ledger stay post-MVP |
| ADR-042 | Orchestration moves from Google ADK to one LangGraph graph (`front_desk_agent/`). `CLOUD_PROVIDER` selects an adapter module; nodes, prompts and tools know no cloud. GCP is built first; `aws` raises until Phase 2 | Keep ADK; one codebase per cloud | Accepted |
| ADR-043 | Checkpoints and call sessions live in Firestore with a 24h TTL (replaces the in-memory sessions of ADR-036). Neither ever holds the raw turn, name, birth date or phone number: those travel in LangGraph's run-scoped context. (A name said without a code waits only in the instance's memory: ADR-064) | Keep sessions in memory; Redis | Accepted |
| ADR-044 | Vertex AI Search replaces BigQuery Vector Search (ADR-034/035 approval flow unchanged). The live version is one Firestore document, so publish and rollback are one atomic write, made only once the index can find the version | Keep BigQuery Vector Search | Accepted |
| ADR-045 | Model Armor screens the redacted turn before any model and the composed answer after it. A blocked turn is triaged by rules only (an emergency still escalates) and otherwise goes to a person. Responsible-AI filters stay off: callers describe injuries | Only the project's own rules and Post-Guard | Accepted |
| ADR-046 | Twilio SMS and ConversationRelay voice run the same turn function as the web chat; every request, the WebSocket handshake included, needs a valid `X-Twilio-Signature`, checked with Twilio's official library (`RequestValidator`). Off until configured. For trial accounts see ADR-053 | Own signature code; trust the caller's IP address | Accepted |
| ADR-047 | A second voice mode, `TWILIO_VOICE_MODE=gather`: one spoken answer per request (`<Gather>` / `<Say>`), same turn function and graph. **Differs from the blueprint**, which uses ConversationRelay; it exists only because Twilio trial accounts block ConversationRelay and Media Streams. ConversationRelay stays the default. Turns that outlast Twilio's 5 s limit wait in process memory, so this mode allows one app instance and is not for Cloud Run | Pay for an account before testing; Media Streams | Accepted for trial accounts only |
| ADR-048 | Bookings (`idempotency_ledger`) and patient records expire in the test environment after `test_data_ttl_days` (7), with BigQuery partition expiration on `created_at`: no scheduled job. The app's repeat-booking window follows the same setting. The module default is 0 (no expiration, 30-day window, ADR-029), because a real practice must keep its patients | A scheduled delete job | Accepted |
| ADR-049 | **The patient code comes first; name and birth date are the backup (ADR-062, 064).** The booking always asks the reason for the visit first (reason → name → DOB → offer → book; extends ADR-038). Only a category from the closed list is kept, never the caller's words; an answer outside the list is not asked again. The date of birth is read in any common written or spoken format by fixed rules, month first when unclear. On the identification steps the same reader hides a date Cloud DLP missed, before any model, log or checkpoint sees the turn | Let a model read the date; ask for one fixed format | Partly superseded by ADR-051 |
| ADR-050 | **The patient code comes first; name and birth date are the backup (ADR-062, 064).** No model is called on a turn that, once redacted, is only the caller's name or birth date while the booking is asking for them: the Guard took up to 19 s on such turns (GCP, v20). The emergency rules still read the original words in memory. Any other word in the turn brings back the full check (Guard and intent agent) | A shorter time limit for the Guard; a smaller model | Accepted |
| ADR-051 | **The patient code comes first; name and birth date are the backup (ADR-062, 064).** The booking uses whatever the caller says in any turn and asks only for what is missing. **Supersedes the "always asks the reason" of ADR-049**: the reason is asked once, only if it was not said, and can be corrected at any step. The intent agent says whether a hidden name or birth date is the patient's (not the dentist's); Cloud DLP still reads it, and it stays in memory until the lookup. Nothing is written without a clear yes to "Shall I book it?". `end_call` tells the channel to hang up after a booking, a promised callback or a goodbye (`goodbye` intent), never after an emergency or a handoff | Keep a fixed order of questions; let the model run the dialog | Accepted |
| ADR-052 | Real phone calls enter through a **second, public Cloud Run service** (`infra/modules/gcp/voice.tf`), off by default. Same image and data; the main service stays private. **Limited exception to ADR-023**: Twilio has no Google identity. It serves only `/twilio/` (`TWILIO_ONLY`), needs Twilio's signature on every request, answers only the phones in `twilio_allowed_callers`, and runs one instance at most. Its startup probe exists only in images that apply these limits, so an older image never starts. Uses `gather` (ADR-047), with the booking tools in-process | Make the main service public; a tunnel from a local computer; the Load Balancer of ADR-020 | Accepted |
| ADR-053 | A Twilio **trial account sends no `X-Twilio-Signature`** (seen in a real call, 2026-12-30). For that test only, the voice service accepts an unsigned request whose URL carries a secret key made from the auth token (`enable_twilio_webhook_key`, off by default). **Weaker than ADR-046**: whoever has the full address can imitate Twilio, and the address is in the private request logs. The phone list still applies, and a signature that is present always decides. A paid account turns it off | Accept unsigned requests by phone number only; a paid account | Accepted for the trial test only |
| ADR-054 | Seven documents, one topic each: PRD, this blueprint, `RUNBOOK.md`, `KNOWN_GAPS.md`, `SUCCESS_METRICS.md`, `README.md` and `CLAUDE.md`. The infrastructure guide moved to the README and the runbook; the architecture snapshot moved here | Keep nine documents that repeat each other | Accepted — supersedes ADR-019. One place per topic, so a change is written once |
| ADR-055 | The emergency rules run on every turn, on the original words, before any model. If they find an emergency it is escalated at once; otherwise the Guard model also checks. Either one is enough. More common phrases were added, such as "I cannot breathe" and "my tooth got knocked out" | Leave the decision to the model, with the rules as a backup (the previous behavior); only make the rules' list longer | Accepted — triage must be deterministic and must not depend on a model being available. It can only escalate more: a harmless sentence with words like "trauma" also goes to a person. An emergency the rules know no longer waits for a model |
| ADR-056 | **The patient code comes first; name and birth date are the backup (ADR-062, 064).** Each phone call has one UUID in all its log lines, from its first request, refused ones included. It is made from Twilio's call SID (UUID v5), which every request of the call carries. The birth date step logs that it was asked, what the answer looked like and whether it was understood, in counts only | A random UUID, stored or added to every address; logging Twilio's SID; logging what the caller said | Accepted — nothing to store, the same after a restart, and the SID stays out of the logs. The counts are enough to tell bad speech recognition from a format the reader does not know, with no PHI |
| ADR-057 | **The patient code comes first; name and birth date are the backup (ADR-062, 064).** A caller may say the name and the reason in one breath. Twilio waits for 2 seconds of silence instead of `auto`, which ends the answer at the first pause. The name is read inside a longer sentence, only when the words say that it is the patient's, and it is hidden from Gemini even if Cloud DLP misses it. The rules add a reason that the model missed, except while times are offered | Keep `auto` and ask again; let Gemini read the name; accept similar names in the search | Accepted — each turn may start up to about 2 s later, the price of not cutting callers off. The search stays exact: a similar name could be another patient |
| ADR-058 | The agent says that it is an AI once, at the start. In a phone call the greeting says it, before the caller speaks, so no reply repeats it. In a text or web chat, which has no greeting, the first reply says it | Repeat it in the first reply of a call; drop it everywhere | Accepted — the disclosure that the Post-Guard requires (PRD, Disclose) is still given on every channel, without repeating it |
| ADR-059 | `gemini-3.5-flash-lite` is the first model in every role (emergency check, intent, answers, final review) and `gemini-3.8-flash` the fallback. Changes the order set in ADR-022 | Keep the larger model first; lighter model for the intent only | Accepted — on 8 turns of two real calls (2026-12-30), Gemini took about 90% of the time and one turn took 17 s. The emergency rules still run first on every turn (ADR-055). The lighter model's speed and quality on GCP are still to be measured |
| ADR-060 | On a phone call (`gather`), a Gemini Live model (`gemini-live-2.5-flash-native-audio`) says the replies: it reads aloud the text that the agents decided and the Post-Guard approved, sent as sound with `<Play>`. Twilio still turns speech into text, so Cloud DLP keeps hiding the name and birth date from every model (ADR-008). Its transcript is compared with the text first; if it differs, fails or is late, Twilio's voice says it. An emergency never waits | Gemini Live hears the caller (breaks ADR-008, and needs live audio, which Twilio's trial page lists as blocked); let it converse freely (the Post-Guard could only review after the fact) | Accepted — the owner kept ADR-008 and chose that only the agents decide what is said. Costs time and tokens per reply. The model retires on 2027-03-31; `gemini-3.8-live` replaces it. Not tried on GCP yet |
| ADR-061 | Bookings are recorded in Firestore (`booking_ledger`), claimed in one transaction per patient + reason. Replaces the BigQuery table of ADR-029; its rules do not change (one winner, `pending` never claimed again, closed if the ledger is down). They expire after `test_data_ttl_days` with a TTL policy, as in ADR-048. **Differs from the PRD**, which names a BigQuery table | Keep BigQuery | Accepted — writing a booking took 5.0 s on a real call (2026-12-30), because BigQuery is not made for single fast writes. The old table stays, unused, so that nothing is deleted. The new time is not measured on GCP yet |
| ADR-062 | The caller is identified by a **patient code**: 8 random digits that staff gives when it registers a patient, entered on the phone's keypad. **Replaces the name, birth date and hash of ADR-038**, and changes the PRD. In a text conversation it is typed, and hidden before any model. The agent still hears speech while it asks, so an emergency always comes first. Three codes per call and ten per phone in 24 hours; then, or without a code, a person. Bookings stay tied to the record's UUID, so a lost code can be replaced | Keep name and birth date; key bookings by the code | Accepted (2026-12-30), requested by the product owner. The caller says no personal data, a code cannot be misheard as a name can, and nothing has to be remembered between turns. Cost: whoever forgets the code needs a person, only the practice can tell that somebody is already registered, and one secret is enough to book, not to disclose medical data |
| ADR-063 | Each booking in `booking_ledger` has the `patient_id` of the `patients` registry, written when the booking is claimed. **Changes the rule that the ledger never held the patient id.** The key is still a hash, and duplicates are found the same way | Store the patient code; keep only the hash | Accepted (2026-12-30), requested by the product owner. Staff can find a patient's bookings, and whose a stuck one is. The code is a secret and can be replaced, so it cannot link them. The id is random, is not logged, and expires with the booking. Bookings made before have no such field |
| ADR-064 | The voice flow follows six rules set by the product owner. The agent asks for the "patient ID" (the code of ADR-062), ended with the pound key. **Whoever does not have it, or is not found, gives their full name and birth date**, looked up by a hash. After three rounds of two times, the agent offers the front desk. After booking, it says the reservation number, asks if the caller needs anything else, and hangs up only when they do not. **Amends ADR-062** (without a code, a person took over) **and ADR-051** (the call ended right after a booking) | Name and birth date first; the code only; let the model decide when to search and when to hang up | Accepted (2026-12-30), requested by the product owner. Nobody is turned away for a forgotten code. Cloud DLP reads the name and birth date; Gemini never sees them, and between turns they stay only in the instance's memory. The search and the hang-up are decided by code, not by the model. Cost: the hash can be tested with guessed names by whoever reads the table, and a call takes one or two more turns |
| ADR-065 | The first words of every conversation say that it is an AI, a demo and not a real clinic, and ask not to share real data; in a call they also say that it is transcribed. In an emergency the agent says that it is a demo and that the next step is a transfer to the clinic's receptionist. With `staff_phone_number` the call is transferred; without it, the agent says that no one can answer, names 911 for a real emergency, and hangs up. **Extends ADR-058** | Keep "I'm connecting you with our clinical team" and "our team will call you back" | Accepted (2026-12-30), requested by the product owner. Neither promise was true in a demo, and a tester could take it for a real clinic. The agent never transfers to 911: it only says to call it. Cost: a longer greeting |
| ADR-066 | On a trial call, Twilio's own `<Say>` speaks, with a generative voice (`twilio_voice`), instead of Gemini Live. An answer ends after 1 second of silence, or 2 when the name and birth date are asked. The sentences are shorter, and the log shows how long each reply took and the requests used. **Changes ADR-060** (Gemini Live stays in the code, one setting away) **and the 2 seconds of ADR-057** | Keep Gemini Live with a short limit, which mixes two voices; `auto`, which ends at the first pause | Accepted (2026-12-30), requested by the product owner after a real call: about 3 seconds of silence before each reply felt odd, and Twilio ended the call at a trial limit. Gemini Live records the whole reply before it sounds; `<Say>` does not wait. Cost: Twilio charges the voice per character, and whoever pauses for over a second may be cut off and asked again |
| ADR-067 | **Patients' data apart from the agent, and requests for other people's data refused.** (1) The `patients` table has its own dataset, where the agent has no role. It calls functions that find ONE patient or ONE phone's consent (BigQuery authorized routines, `patient_lookup.tf`). (2) Fixed rules, then the intent agent (`private_data`), recognize a request for a relative's or another patient's data, or for a list, a file or an email of patients. One fixed text refuses, even with a claimed permission, and offers the front desk. (3) A caller identified by name and birth date does not hear about an existing appointment: only the patient code allows it. (4) Launch Gate scenario E-26 | A private network: BigQuery does not live in a VPC, and a VPC Service Controls perimeter needs an organization (ADR-021). A separate lookup service: one more hop in every call. Trust only the model to refuse | Accepted (2026-12-30), requested by the product owner. A test found the leak that (3) closes: with a relative's name and birth date, the agent said when their appointment was. **Changes ADR-064** (a found name is not enough to hear about a booking) and **ends the `dataEditor` role of ADR-018**. The agent never had a tool to list, export or send data, so a wording that nobody recognizes gets no data either |
| ADR-068 | Every Python library has an exact version and a hash in `requirements.txt`, generated from `pyproject.toml`. The image refuses a file whose hash does not match, leaves out the test tools and `pip`, and is scanned with Trivy before each release | Keep open versions (`>=`), which bring the fixes on their own; scan the libraries' code with Bandit, which reports code we cannot fix | Accepted (2026-12-30), requested by the product owner. With open versions Trivy checked 1 of 133 libraries, and each image could bring different code, even a malicious release. `pip` is removed because it carries an old `setuptools` (CVE-2025-47273) and the app does not use it. Cost: someone must update the list on purpose, about once a month |

## Implementation status

| Part | Status |
| --- | --- |
| LangGraph graph and GCP adapters | Deployed on GCP |
| Chat: questions, emergencies, booking | Verified on GCP by the owner (v22, 2026-12-29) |
| Approved content: weekly job and Vertex AI Search | Deployed; the job published v1 and answers come from it |
| Voice on a trial account (`gather`) | One full booking in 1 min 58 s (2026-12-30). One emergency recognized in 1.9 s |
| Voice with ConversationRelay | Built and tested in CI; needs a paid account |
| SMS | Twilio webhook built; the booking confirmation is simulated |
| Tests | 595 tests pass; Launch Gate: GO |
| Patients' data apart from the agent (ADR-067) | Deployed and tested on GCP, reported by the owner (v36, 2026-12-30) |
| Libraries with exact versions (ADR-068) | Deployed (v36). Its scan found nothing high or critical with a fix |
| CI and CD | Written and verified on the previous version. CI's Terraform step needs a fix (see [Known gaps](KNOWN_GAPS.md)) |
| Real PMS (Open Dental) | Client written and tested against a simulated server only |
| AWS | Phase 2: not started |

## Known gaps

The full list is in [KNOWN_GAPS.md](KNOWN_GAPS.md). The ones that matter most:

- The calendar and the SMS delivery are simulated.
- Speed: replies took 1.4 to 2.3 s in the last call, over the target. Writing the
  booking went from 5 s in BigQuery to 0.6 s in Firestore (ADR-061), in one call.
- No call is transferred to a person: the agent only says so.
- 22 of the 25 reference scenarios are not automated.

## Deployment sequence

1. **GCP: done.** LangGraph on Cloud Run, Firestore, Vertex AI Search, Model Armor.
2. **Validate GCP: done (2026-12-30).** Chat, and by phone a full booking and an
   emergency, one real call each.
3. **AWS: not started.** New Terraform module, Bedrock adapter, DynamoDB,
   Guardrails. It starts only after step 2.

If time runs out, a working GCP deployment is a complete deliverable, with AWS
on the roadmap.

**Portfolio demo:** a 2–3 minute video with a chat or call, the graph running in
LangGraph Studio and, after Phase 2, the switch from `gcp` to `aws`.

## Risks and open decisions

| Item | Status | Why it matters |
| --- | --- | --- |
| AWS region | Open | Needed before any AWS Terraform |
| AWS replacement for Cloud DLP and BigQuery | Open | Redaction and the booking ledger need an equal guarantee |
| Paid Twilio account | Open | Needed for signatures, ConversationRelay and calls without the key |
| Budgets on each cloud | GCP has an alert; AWS open | No company limits protect a personal project |
| Work and idle cost of two clouds | Risk | Two sets of Terraform, CI/CD and small fixed costs |

## Changes from the first multi-cloud plan

- The plan assumed Firestore and separate Terraform modules already existed.
  They were built during the migration.
- The FastMCP server stays: it is the only way for another agent to use the
  booking tools.
- Agent Engine, API Gateway, Memory Bank and ADK Connectors are not used on GCP:
  Cloud Run is enough.
- ConversationRelay remains the design, but the first real call used `gather`
  because of the trial account.
- Prep protocols, such as fasting, are answered from approved content; there is
  no separate `lookup_prep` rule. Checking insurance coverage is out of the MVP
  (ADR-031).
