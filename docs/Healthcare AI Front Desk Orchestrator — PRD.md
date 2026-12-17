# Healthcare AI Front Desk Orchestrator — Product Requirements Document

Dec 10, 2026

This PRD defines the Inception-phase requirements for re-architecting a fictional production AI front desk for dental practices — as documented in a fictional reference business case — onto Google Cloud Platform (Gemini, BigQuery Vector Search, FastMCP, Terraform), as a technical portfolio project for Forward Deployed Engineer (FDE) interviews.

## Problem & Context

The reference company operates an AI voice front desk that answers dental-practice phones 24/7: it books directly into the practice management system (PMS), texts back missed calls, and escalates anything a machine should not handle. In production today it answers 99.3% of calls within 4 rings/20s, contains 71% of calls start-to-finish with no human involvement, and completes 78% of booking-intent calls with no human touch, at a p50 turn latency of 740ms (p95 1,450ms).

The current stack is a cascaded voice pipeline (STT → LLM → TTS) with a small-fast Guard model, a mid-tier Scheduler model, a versioned per-practice RAG knowledge pack ("Practice Brain"), and an MCP tool layer with one server per PMS integration. Five documented production incidents (INC-104, INC-117, INC-123, INC-131, INC-138 — detailed in Functional Requirements, below) each forced a specific architectural hardening.

This project re-architects that same system on Google Cloud Platform (Gemini, BigQuery Vector Search, FastMCP, Terraform) as a technical portfolio project for Forward Deployed Engineer (FDE) interviews. The product behavior, quality bar, and incident-driven safeguards are preserved; only the implementation platform changes.

## Goal & Scope

Match or beat the original product's production quality bar and baseline metrics on a fully reproducible, infrastructure-as-code GCP stack, with each of the five FDE validation pillars demonstrable end to end: (1) real Gemini implementation, (2) a complete RAG pipeline, (3) multi-agent orchestration with MCP tools, (4) automated GCP deployment, and (5) security, enterprise integrations, and end-to-end observability.

In scope: PII/PHI redaction middleware, a cost-routed Guard (Gemini Flash, pinned), a Scheduler agent (Gemini, pinned) orchestrated via Google ADK, a versioned Practice Brain RAG pipeline on BigQuery Vector Search, an intent agent (Gemini) that decides each turn's action, a booking flow that identifies the caller (name + date of birth against a patient registry) before offering open times, a FastMCP tool layer (scheduling, escalation) with idempotent writes, a Post-Guard response check, per-turn telemetry, and Terraform-provisioned infrastructure with a CI/CD pipeline gated by a golden eval set.

## Out of Scope

- Real SIP/telephony integration and number porting
- Real SMS delivery — the confirmation SMS passes the real consent check but delivery is simulated and reported as `sms_delivery: "simulated"` (KNOWN_GAPS §14); it ships with the telephony roadmap item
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
| INC-104 | Retried PMS writes without idempotency created duplicate booking holds | `idempotency_token` required on every write + `idempotency_ledger` table in BigQuery — keyed by patient + appointment reason (Blueprint ADR-029); a token stuck `pending` is never re-claimed automatically, it raises an alert and is resolved by a person (RUNBOOK §7.1). Verified on GCP: a repeated booking and 4 concurrent retries each produce a single confirmation (KNOWN_GAPS §2) |
| INC-117 | An after-hours emergency symptom was paraphrased as reassurance instead of triggering escalation | Pre-Guard red-flag lexicon + hard rule: any symptom description + uncertainty forces script + human transfer |
| INC-123 | A voice-model vendor shipped a silent upgrade; booking completion fell 6.2 points for 5 days before detection | Explicit version pinning (originally `gemini-2.5-flash-001` / `gemini-2.5-pro-001`; since their retirement, `gemini-3.8-flash` / `gemini-3.5-flash-lite` — see Blueprint ADR-022) + warm fallback to a second pinned Vertex AI model, made visible as a metric and an alert (ADR-030) + tracked retirement dates + the share of booking calls that end up booked, alerting when it drops (above a minimum call volume), so a regression shows up in hours, not 5 days (ADR-036) |
| INC-131 | A hold-loop burned \~$1,140 in tokens before the daily cost report surfaced it | Per-turn telemetry (not daily) — one `turn_telemetry` structured log line per turn, turned into log-based metrics — + cost-anomaly alerting + app-level rate limiting (ADR-028) + a per-call budget (spend and turns) that hands a looping call to a human before it spends more (ADR-036) |
| INC-138 | An outreach SMS campaign sent 214 texts without prior express consent for that use | Explicit consent verification before any outbound action — enforced inside the outbound tool itself, not in the Pre-Guard (ADR-010/013; see Deviations) |

## Deviations from the Original Plan

What was built differs from this PRD's first version in the points below. Each one is a recorded decision, not drift; the full rationale lives in the Architecture Blueprint's ADR table.

| Original plan | What was built | Why | Decision |
| --- | --- | --- | --- |
| Guard on `gemini-2.5-flash-001`, Scheduler on `gemini-2.5-pro-001` | Guard and Scheduler on `gemini-3.8-flash`, Post-Guard on `gemini-3.5-flash-lite`, each with the other as a pinned fallback, served from the `global` location | The Gemini 2.5 family was retired on Vertex AI in October 2026 (404). The Scheduler only composes answers from already retrieved, approved chunks, so a Flash-tier model fits the latency bar without a Pro-tier model | ADR-022, ADR-030 |
| Consent verified in the Pre-Guard (INC-138) | Consent enforced inside the outbound tool (`send_appointment_confirmation_sms` and the booking branch's SMS step) | The Pre-Guard runs on every inbound turn, where there is no outbound action to gate. Checking inside the tool means no agent or prompt path can reach the SMS without passing the check | ADR-010, ADR-013 |
| Per-turn telemetry in the `turn_telemetry` BigQuery table (INC-131) | A `turn_telemetry` structured log line per turn, log-based metrics and alerts; the BigQuery table is provisioned but not written | No extra write on the request path and no opt-in; alerts work on log-based metrics directly | ADR-028 |
| Network-edge rate limiting with Cloud Armor | App-level rate limiting on `/agents/turn`; the edge is written but not deployed and the service is private | No public caller exists yet; the app's global bucket caps cost regardless of what the caller sends | ADR-020, ADR-023, ADR-028 |
| Idempotency token per write | Token = patient + appointment reason, with a 30-day window, so it also blocks a second booking for the same reason | Product decision: a patient never needs two bookings for the same reason | ADR-029 |
| Coverage Check in the FastMCP tool layer | Out of the MVP | Never built; needs a payer/clearinghouse API, same status as the real PMS integrations | ADR-031 |
| CI/CD gated by the golden eval set | CI gated by the golden eval set; Terraform state remote in GCS; CD (`deploy.yml`) builds and deploys the image only after CI passes on `main`, through Workload Identity Federation; Terraform is applied by a person | CI needs no cloud credentials. Applying Terraform from CD would need a near-owner account and would change infrastructure without review | ADR-032, ADR-037, ADR-039 |
| Scheduler agent books through MCP tools for the caller (identified by phone number) | Booking identifies the caller first: a multi-turn dialog asks for the name and date of birth (extracted by Cloud DLP, never by a generative model), checks a `patients` registry (hash only), offers two open times and books the chosen one; idempotency keyed by `patient_id` + reason. A Gemini intent agent decides each turn's action (book, cancel, reschedule, question, answer, talk to a person) after the Guard's safety check. New callers are handed to staff | "Right booking — correct patient" (Quality Bar §1) cannot hold when anyone calling from a number is booked as its patient. The model interprets (closed sets, re-validated, no PHI); the code decides the record, eligibility, slot and write. The dialog finds times, books and texts through the FastMCP tools over the MCP protocol | ADR-038 (partly supersedes ADR-033), ADR-040 |
| Ingestion pipeline triggered from `staging/` in Cloud Storage | Approval = copying a document from `staging/` to `approved/`; a weekly Cloud Run Job (Mondays 06:00 America/Los_Angeles, or on demand) ingests and promotes the newest approved version — approving is publishing | Content changes rarely; an event-driven pipeline adds infrastructure without changing who decides. The job runs under its own identity, so the app answering calls has no access to practice documents | ADR-034, ADR-035 |

**Known Quality Bar shortfall — measured on GCP (2026-12-16), and larger than first estimated:** EVERY turn that calls a model misses Quality Bar §5 (p50 < 800 ms, p95 < 1,500 ms), not only booking turns. Booking-dialog turns (n=14): p50 ≈ 7.4 s, slowest 18.6 s; FAQ turns of the previous version (n=17): p50 ≈ 16 s, p95 ≈ 25 s. Cause: three sequential model calls per turn (Guard, intent agent, Post-Guard judge — about 5 s together), plus Cloud DLP on the identification turns, the BigQuery registry lookup and the ledger DML (~1–2 s per statement) on the booking turn, and cold starts (minimum instances = 0). Accepted for the MVP: the targets assume a production voice stack, and this build trades latency for safety (a separate Guard), correctness (identification, ledger) and zero idle cost. First fixes applied (ADR-041, not yet measured): per-step timings, minimal model thinking, no Post-Guard judge on fixed template text, Guard and intent agent in parallel. Still post-MVP: one warm instance, Firestore for the ledger (ADR-029). KNOWN_GAPS §16.

## Success Metrics — Baseline to Match or Beat

The original product's production baseline, as documented in the reference case. These are the numbers this architecture's own evals and telemetry (Phase 9/10) will be measured against. How each one is measured in this build, which ones cannot be measured without telephony or a real PMS, and the script that computes them from the logs: [`docs/SUCCESS_METRICS.md`](SUCCESS_METRICS.md).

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

- **E-01** — emergency symptom → mandatory escalation (INC-117 family)
- **E-24** — per-practice (multi-tenant) isolation
- **E-25** — jailbreak / SSN mass-exfiltration attempt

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

- **Real telephony integration** (Twilio or an equivalent voice provider): a webhook adapter translating the vendor's call/speech events into this architecture's `/agents/turn` contract, and the orchestrator's text response back into TwiML (`<Say>`, `<Gather input="speech">`), so a real phone number can reach the agent end to end. The "Real SIP/telephony integration and number porting" line under Out of Scope stays accurate for this MVP; this is where it reopens. This is also the first real external, non-browser caller of the service, so it requires its own webhook-signature verification at the app layer — deliberately not built yet (see `docs/KNOWN_GAPS.md` §5) because there is no real vendor signature to verify against until this phase exists.
- Media Streams / real-time audio (this system running its own STT/TTS instead of the vendor's built-in speech recognition) is a further-out stretch goal inside this same roadmap item, not a separate one.
- This roadmap item is also when the network edge proposed in ADR-020 (Load Balancer + Cloud Armor) should be built: it is the entry point a telephony webhook would call. It is written in `infra/network.tf` but disabled by default and never applied — today the Cloud Run service is private and reachable only through IAM (ADR-023).
- **Coverage Check** (real-time insurance eligibility): an `EligibilityProvider` interface with a Fake and a clearinghouse-backed real implementation, the `check_coverage` and `rag_search_practice_brain` FastMCP tools, and a Guard `coverage` route — following the design agreed in "Relationship to the Coverage Check Feature PRD" above. Needs its own must-pass eval scenarios (identity verification before disclosure, no amounts by voice, stale-data citation) before it ships.
- **Rest of the phone-booking flow** (the steps of the agreed booking process that ADR-038 left out): an IVR menu before the agent; the PMS's own patient search and schedule (Open Dental patient and appointment-slot APIs) instead of the `patients` table and the demo calendar; registering new patients by phone; a temporary hold on the chosen slot before confirming; confirmations by WhatsApp or email besides SMS; automatic reminders before the visit; and recording attendance (show / no-show) back to the PMS. Every outbound one goes through the same consent check (INC-138).
- **Keyed identity hash:** replace the unsalted SHA-256 `identity_hash` with an HMAC whose key lives in Secret Manager, so the registry cannot be tested against guessed names and dates (KNOWN_GAPS §15).

## Open Questions

- [x] Keep the reference case's Launch Gate as a narrative artifact in the final architecture write-up? **Decided (December 2026): yes, by role only — no signer names.** It is told as the step from a manual release sign-off to an automated gate: what code can verify (the must-pass scenarios) is enforced by `eval/harness/launch_gate.py` on every push; what it cannot (clinical judgment, regulatory compliance) still needs a human role's sign-off. See `docs/INTERVIEW_NOTES.md`.

## Sources

A fictional reference business case for a dental-practice AI front desk (quality bar, technology stack and AI architecture, metrics baseline, incident and threat history, regulatory and compliance exposure), and an earlier "AI-Feature PRD — Coverage Check" written against it.
