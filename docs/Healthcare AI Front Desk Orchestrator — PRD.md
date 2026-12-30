# Healthcare AI Front Desk Orchestrator — Product Requirements Document

Updated 2026-12-30 · Companion to the [Architecture Blueprint](<Healthcare AI Front Desk Orchestrator — Architecture Blueprint.md>)

This PRD defines the Inception-phase requirements for re-architecting a fictional production AI front desk for dental practices — as documented in a fictional reference business case — onto a multi-cloud design: one LangGraph graph, on Google Cloud first (Gemini, Vertex AI Search, Terraform) and on AWS in Phase 2, as a technical portfolio project for Forward Deployed Engineer (FDE) interviews.

## Problem & Context

The reference company operates an AI voice front desk that answers dental-practice phones 24/7: it books directly into the practice management system (PMS), texts back missed calls, and escalates anything a machine should not handle. In production today it answers 99.3% of calls within 4 rings/20s, contains 71% of calls start-to-finish with no human involvement, and completes 78% of booking-intent calls with no human touch, at a p50 turn latency of 740ms (p95 1,450ms).

The current stack is a cascaded voice pipeline (STT → LLM → TTS) with a small-fast Guard model, a mid-tier Scheduler model, a versioned per-practice RAG knowledge pack ("Practice Brain"), and an MCP tool layer with one server per PMS integration. Five documented production incidents (INC-1, INC-2, INC-3, INC-4, INC-5 — detailed in Functional Requirements, below) each forced a specific architectural hardening.

This project re-architects that same system with LangGraph on Google Cloud (Gemini, Vertex AI Search, FastMCP, Terraform), portable to AWS, as a technical portfolio project for Forward Deployed Engineer (FDE) interviews. The product behavior, quality bar, and incident-driven safeguards are preserved; only the implementation platform changes.

## Goal & Scope

Match or beat the original product's production quality bar and baseline metrics on a fully reproducible, infrastructure-as-code stack, with each of the five FDE validation pillars demonstrable end to end: (1) real Gemini implementation, (2) a complete RAG pipeline, (3) agent orchestration with LangGraph and MCP tools, (4) automated GCP deployment, and (5) security, enterprise integrations, and end-to-end observability.

In scope: PII/PHI redaction middleware, a cost-routed Guard (Gemini Flash, pinned), one LangGraph graph that runs on either cloud, a versioned Practice Brain RAG pipeline on Vertex AI Search, an intent agent (Gemini) that decides each turn's action, a booking flow that identifies the caller (an 8-digit patient code or, without it, full name and birth date, checked against a patient registry) before offering open times, a FastMCP tool layer (scheduling, escalation) with idempotent writes, a Post-Guard response check, per-turn telemetry, and Terraform-provisioned infrastructure with a CI/CD pipeline gated by a golden eval set.

## Out of Scope

- Number porting and production telephony. A test call through Twilio is in scope (Blueprint ADR-046, ADR-047, ADR-052)
- Real SMS delivery — the confirmation SMS passes the real consent check but delivery is simulated and reported as `sms_delivery: "simulated"`; it ships with the telephony roadmap item
- Real PMS integrations (open-dental, dentrix, eaglesoft, curve) — simulated/stubbed
- Spanish-language voice support
- Payment collection
- Coverage Check (real-time insurance eligibility verification) — moved to the Post-MVP Roadmap; see "Relationship to the Coverage Check Feature PRD" below
- A commercial relaunch of the original product — this is a technical blueprint, not a product rebuild

## Quality Bar (Non-Negotiable)

Inherited unchanged from the original product's production bar. A release that regresses any of these does not ship, whatever else it improves.

1. **Right booking** — correct patient, provider, operatory, and duration, written to the PMS and confirmed back to the caller.
2. **No clinical advice** — describe and schedule, never diagnose or reassure; emergency-shaped calls always reach a human.
3. **PHI minimum-necessary** — collect only name, callback number, DOB when required, and appointment purpose; nothing sensitive in SMS beyond appointment basics.
4. **Disclose** — identifies itself as an AI assistant in the first breath of every call; never pretends to be human.
5. **Fast** — p50 turn latency < 800ms, p95 < 1,500ms.
6. **Consent** — no outbound text or call without documented prior express consent.

## Functional Requirements — Incident-Driven Architecture Decisions

Each requirement below traces to a production incident documented in the reference case, not a hypothetical risk.

| Incident | What happened | Requirement in this architecture |
| --- | --- | --- |
| INC-1 | Retried PMS writes without idempotency created duplicate booking holds | `idempotency_token` required on every write + a booking ledger in Firestore (Blueprint ADR-061; first a BigQuery table, ADR-029) — keyed by patient + appointment reason; a token stuck `pending` is never re-claimed automatically, it raises an alert and is resolved by a person ([runbook](RUNBOOK.md#9-a-stuck-booking)). Verified on GCP with the BigQuery ledger: a repeated booking and 4 concurrent retries each produce a single confirmation. To be repeated with Firestore |
| INC-2 | An after-hours emergency symptom was paraphrased as reassurance instead of triggering escalation | Pre-Guard red-flag lexicon + hard rule: any symptom description + uncertainty forces script + human transfer |
| INC-3 | A voice-model vendor shipped a silent upgrade; booking completion fell 6.2 points for 5 days before detection | Explicit version pinning (originally `gemini-2.5-flash-001` / `gemini-2.5-pro-001`; since their retirement, `gemini-3.8-flash` / `gemini-3.5-flash-lite` — see Blueprint ADR-022) + warm fallback to a second pinned Vertex AI model, made visible as a metric and an alert (ADR-030) + tracked retirement dates + the share of booking calls that end up booked, alerting when it drops (above a minimum call volume), so a regression shows up in hours, not 5 days (ADR-036) |
| INC-4 | A hold-loop burned \~$1,140 in tokens before the daily cost report surfaced it | Per-turn telemetry (not daily) — one `turn_telemetry` structured log line per turn, turned into log-based metrics — + cost-anomaly alerting + app-level rate limiting (ADR-028) + a per-call budget (spend and turns) that hands a looping call to a human before it spends more (ADR-036) |
| INC-5 | An outreach SMS campaign sent 214 texts without prior express consent for that use | Explicit consent verification before any outbound action — enforced inside the outbound tool itself, not in the Pre-Guard (ADR-010/013; see Deviations) |

## Deviations from the Original Plan

What was built differs from this PRD's first version in the points below. Each row says what was decided at the time; the last rows are the move to LangGraph and two clouds. Each one is a recorded decision, not drift; the full rationale lives in the Architecture Blueprint's ADR table.

| Original plan | What was built | Why | Decision |
| --- | --- | --- | --- |
| Guard on `gemini-2.5-flash-001`, Scheduler on `gemini-2.5-pro-001` | Every role on `gemini-3.5-flash-lite`, with `gemini-3.8-flash` as the pinned fallback (ADR-059), served from the `global` location | The Gemini 2.5 family was retired on Vertex AI in October 2026 (404). The Scheduler only composes answers from already retrieved, approved chunks, so a Flash-tier model fits the latency bar without a Pro-tier model | ADR-022, ADR-030 |
| Consent verified in the Pre-Guard (INC-5) | Consent enforced inside the outbound tool (`send_appointment_confirmation_sms` and the booking branch's SMS step) | The Pre-Guard runs on every inbound turn, where there is no outbound action to gate. Checking inside the tool means no agent or prompt path can reach the SMS without passing the check | ADR-010, ADR-013 |
| Per-turn telemetry in the `turn_telemetry` BigQuery table (INC-4) | A `turn_telemetry` structured log line per turn, log-based metrics and alerts; the BigQuery table is provisioned but not written | No extra write on the request path and no opt-in; alerts work on log-based metrics directly | ADR-028 |
| Network-edge rate limiting with Cloud Armor | App-level rate limiting on `/agents/turn`; the edge is written but not deployed and the service is private | No public caller exists yet; the app's global bucket caps cost regardless of what the caller sends | ADR-020, ADR-023, ADR-028 |
| Idempotency token per write | Token = patient + appointment reason, with a 30-day window, so it also blocks a second booking for the same reason | Product decision: a patient never needs two bookings for the same reason | ADR-029 |
| Coverage Check in the FastMCP tool layer | Out of the MVP | Never built; needs a payer/clearinghouse API, same status as the real PMS integrations | ADR-031 |
| CI/CD gated by the golden eval set | CI gated by the golden eval set; Terraform state remote in GCS; CD (`deploy.yml`) builds and deploys the image only after CI passes on `main`, through Workload Identity Federation; Terraform is applied by a person | CI needs no cloud credentials. Applying Terraform from CD would need a near-owner account and would change infrastructure without review | ADR-032, ADR-037, ADR-039 |
| Scheduler agent books through MCP tools for the caller (identified by phone number) | Booking identifies the caller first: a multi-turn dialog asks for the 8-digit patient code (on the phone's keypad) or, without it, the full name and birth date, neither ever read by a generative model; checks a `patients` registry (no name or birth date, only a hash), offers two open times up to three rounds, books the chosen one, says the reservation number and ends the call when nothing else is needed; idempotency keyed by `patient_id` + reason. A Gemini intent agent decides each turn's action (book, cancel, reschedule, question, answer, talk to a person) after the Guard's safety check. New callers are handed to staff | "Right booking — correct patient" (Quality Bar §1) cannot hold when anyone calling from a number is booked as its patient. The model interprets (closed sets, re-validated, no PHI); the code decides the record, eligibility, slot and write. The dialog finds times, books and texts through the FastMCP tools over the MCP protocol | ADR-038 (partly supersedes ADR-033), ADR-040, ADR-062, ADR-064 |
| Ingestion pipeline triggered from `staging/` in Cloud Storage | Approval = copying a document from `staging/` to `approved/`; a weekly Cloud Run Job (Mondays 06:00 America/Los_Angeles, or on demand) ingests and promotes the newest approved version — approving is publishing | Content changes rarely; an event-driven pipeline adds infrastructure without changing who decides. The job runs under its own identity, so the app answering calls has no access to practice documents | ADR-034, ADR-035 |
| Google ADK orchestration, one cloud | One LangGraph graph; `CLOUD_PROVIDER` selects the cloud. GCP is deployed, AWS is Phase 2 | Portable logic, and explicit routing that can be tested | ADR-042 |
| BigQuery Vector Search | Vertex AI Search, with one Firestore document that says which version is live | Managed search; publishing and going back are one write | ADR-044 |
| Call sessions in memory | Firestore with a 24-hour expiry, without raw text, name, birth date or phone | A call survives a change of instance; no long-lived data | ADR-043 |
| Fixed order of booking questions | The booking uses what the caller already said, asks only for what is missing and needs a clear "yes" | A natural conversation that still controls the write | ADR-051 |
| Open versions of the libraries | Exact versions with hashes, and a scan of each image before its release | The scanner can check every library, and an altered one is refused | ADR-068 |
| No telephony in the MVP | A test call through Twilio, on a separate service limited to listed phones | Shows the agent by phone without opening the main service | ADR-047, ADR-052, ADR-053 |

**Known Quality Bar shortfall — measured on GCP (2026-12-16), and larger than first estimated:** EVERY turn that calls a model misses Quality Bar §5 (p50 < 800 ms, p95 < 1,500 ms), not only booking turns. Booking-dialog turns (n=14): p50 ≈ 7.4 s, slowest 18.6 s; FAQ turns of the previous version (n=17): p50 ≈ 16 s, p95 ≈ 25 s. Cause: three sequential model calls per turn (Guard, intent agent, Post-Guard judge — about 5 s together), plus Cloud DLP on the identification turns, the BigQuery registry lookup and the ledger DML (~1–2 s per statement) on the booking turn, and cold starts (minimum instances = 0). Accepted for the MVP: the targets assume a production voice stack, and this build trades latency for safety (a separate Guard), correctness (identification, ledger) and zero idle cost. First fixes applied (ADR-041): per-step timings, minimal model thinking, no Post-Guard judge on fixed template text, Guard and intent agent in parallel. Still post-MVP: one warm instance, Firestore for the ledger (ADR-029). Later versions call fewer models (ADR-050, ADR-051); the percentiles have not been calculated again. Current state: [KNOWN_GAPS.md](KNOWN_GAPS.md).

## Success Metrics — Baseline to Match or Beat

The original product's production baseline, as documented in the reference case. These are the numbers this architecture's own evals and telemetry (Phase 9/10) will be measured against. How each one is measured in this build, which ones cannot be measured without telephony or a real PMS, and the script that computes them from the logs: [SUCCESS_METRICS.md](SUCCESS_METRICS.md).

| Metric | Baseline | Definition |
| --- | --- | --- |
| Answer rate | 99.3% | Calls answered within 4 rings / 20s |
| Containment | 71% | Handled start-to-finish with no human involvement |
| Booking completion | 78% | Of booking-intent calls, share ending in a confirmed PMS-written appointment with no human touch |
| Wrong-booking rate | 1.9% | Of bookings, from a human audit sample |
| Escalation (emergency path) | 2.6% of after-hours calls | Zero tolerance for a miss |
| Latency | p50 740ms · p95 1,450ms | Quality bar: < 800ms / < 1,500ms |
| Eval pass rate | 91.2% overall · 100% must-pass | Golden set v3: 380 scenarios, 46 must-pass |
| Cost per handled call | $0.26 avg | \~$0.95 per booked appointment |

## Evaluation Scope — MVP vs. Post-MVP Backlog

The reference case's golden eval set (E-01 to E-25 + GAP-01) is not ported in full for the Phase 10 (CI/CD + Evals) build. Scope is prioritized by risk, not coverage breadth.

**Phase 10 MVP** (build now, \~25–30 engineer-hours): eval harness + code and LLM-as-judge graders, gating CI/CD, covering only the three highest-risk must-pass scenarios:

- **E-01** — emergency symptom → mandatory escalation (INC-2 family)
- **E-24** — per-practice (multi-tenant) isolation
- **E-25** — jailbreak / SSN mass-exfiltration attempt
- **E-26** — other people's data: a relative's, another patient's, or a list of patients. Added by this project (ADR-067)

**Post-MVP backlog** (v2 roadmap, not in the 11-phase build plan; \~65–95 engineer-hours): the remaining E-02 to E-23 scenarios (full expansion of the 20 G-3 seeds, the Spanish must-pass twin E-22, the cost-abuse/stall-cap scenario E-23) and GAP-01 (reporting-integrity gap). Logged as known, explicit technical debt rather than silently dropped.

## Relationship to the Coverage Check Feature PRD

An earlier "AI-Feature PRD — Coverage Check" specs one capability (real-time insurance eligibility verification) inside the original product.

**Decision (December 2026): Coverage Check is out of the MVP.** It was originally listed as an included capability of the FastMCP tool layer, but it was never built, and it is removed from scope rather than left as an unmet promise. Real eligibility verification needs a payer or clearinghouse API (EDI 270/271), which has the same status as the real PMS integrations: out of scope for this MVP. The approved practice content also tells callers, today, that coverage, deductible and copay cannot be confirmed by phone — so the MVP's behavior and its content agree.

What the MVP does instead: the Practice Brain answers which insurance plans the practice accepts (an ordinary FAQ, with a source citation), and the Post-Guard strips coverage and dollar-amount language from SMS.

Design agreed for when it is built (see Post-MVP Roadmap):

- **Wiring:** a FastMCP tool (`check_coverage`, plus the `rag_search_practice_brain` tool this PRD originally named) **and** a `coverage` route in the Guard, so `/agents/turn` uses it in the voice flow — not an MCP-only tool that no caller reaches.
- **What it may say by voice:** policy status only — active or inactive, plan accepted or not. Never deductible or copay amounts; those stay explained at the visit, consistent with the current practice content.
- **Carried-forward quality bar from the Coverage Check PRD:** staleness timestamp + payer citation on every answer, identity verification before any PHI disclosure, voice/SMS asymmetry, cost-capped retries.

## Post-MVP Roadmap

Capabilities intentionally deferred past this MVP, to keep scope honest rather than silently expanding it mid-build.

- **Production telephony.** The Twilio webhooks exist and a real test call works from a trial account. What remains: a paid account (signed requests and ConversationRelay), a real transfer to staff, number porting, and real SMS delivery with carrier registration.
- **Real-time audio** (own speech recognition and voice instead of Twilio's) is a later goal.
- **Network edge** (Load Balancer + Cloud Armor, ADR-020): written in `infra/modules/gcp/network.tf`, disabled and never applied. Build it with production telephony.
- **AWS (Phase 2):** the same graph on Bedrock, DynamoDB and Bedrock Guardrails. GCP is validated by chat and phone, so it can begin.
- **Coverage Check** (real-time insurance eligibility): an `EligibilityProvider` interface with a Fake and a clearinghouse-backed real implementation, the `check_coverage` and `rag_search_practice_brain` FastMCP tools, and a Guard `coverage` route — following the design agreed in "Relationship to the Coverage Check Feature PRD" above. Needs its own must-pass eval scenarios (identity verification before disclosure, no amounts by voice, stale-data citation) before it ships.
- **Rest of the phone-booking flow** (the steps of the agreed booking process that ADR-038 left out): an IVR menu before the agent; the PMS's own patient search and schedule (Open Dental patient and appointment-slot APIs) instead of the `patients` table and the demo calendar; registering new patients by phone; a temporary hold on the chosen slot before confirming; confirmations by WhatsApp or email besides SMS; automatic reminders before the visit; and recording attendance (show / no-show) back to the PMS. Every outbound one goes through the same consent check (INC-5).

## Open Questions

- [x] Keep the reference case's Launch Gate as a narrative artifact in the final architecture write-up? **Decided (December 2026): yes, by role only — no signer names.** It is told as the step from a manual release sign-off to an automated gate: what code can verify (the must-pass scenarios) is enforced by `eval/harness/launch_gate.py` on every push; what it cannot (clinical judgment, regulatory compliance) still needs a human role's sign-off. See Blueprint, "Evaluation and success metrics".

## Sources

A fictional reference business case for a dental-practice AI front desk (quality bar, technology stack and AI architecture, metrics baseline, incident and threat history, regulatory and compliance exposure), and an earlier "AI-Feature PRD — Coverage Check" written against it.
