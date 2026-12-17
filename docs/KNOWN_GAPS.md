# Known Gaps

This project was built with a deliberate honesty discipline: every
limitation below was surfaced when it was found, not discovered later.
Nothing here is hidden from the Implementation Status table in the
Architecture Blueprint — this file exists so a reader of the repository
itself gets the same picture.

## 1. What has actually run

The first version of this repository was built in a sandboxed environment
with **no network access** and **no `terraform` binary**, so most of `src/`
and all of `infra/` could only be syntax-checked. That is no longer the
case:

- **Tests and evals:** the full `pytest` suite (244 tests) and
  `python -m eval.run_evals` (Launch Gate: GO) pass against the real
  installed dependencies.
- **Infrastructure:** `infra/` passes `terraform validate` and was applied
  with `terraform apply` to a private GCP project.
- **Real backends on GCP:** the deployed Cloud Run service exercised, end to
  end through the web simulator, `CloudDLPRedactor`, `VertexAIGuard`,
  `VertexAIPostGuard`, `VertexAIEmbedder`, `BigQueryPracticeBrainWriter`
  (BigQuery Vector Search), `ADKSchedulerOrchestrator` and
  `BigQueryConsentGate`.

Still **never executed** against a live service:

- `CloudMonitoringMetricsSink` (gated off by design, ADR-016).
- `VertexAILLMJudge` (the `--llm-judge vertex` eval path).
- `OpenDentalBookingWriter` against a real Open Dental account (see §2);
  in GCP the booking path uses `FakeBookingWriter`.
- The fallbacks of the ADR-038 intent agent and DLP identity extraction,
  and the concurrent final answers in the dialog (§15). The main paths
  were verified on GCP, and so were the dialog's MCP tool calls (ADR-040,
  §12); the fallback from MCP to in-process tools is tested in CI only.
- `vector_index_ddl()` (BigQuery `CREATE VECTOR INDEX`) — it only pays off
  with real document volume.
- Most alerts in `infra/monitoring.tf` FIRING on a real problem. All are
  applied; the per-call budget alert fired and emailed (§11), and the
  model-fallback and booking-milestone signals were seen in the logs
  (§3), but the cost, latency, volume, booking-completion-drop and
  stuck-ledger alerts have never been triggered.

Running code for real is what found bugs: the two found by the eval harness
(§4) and every deployment bug in §5.

## 2. Open Dental PMS integration

- **Idempotency (INC-104) is backed by the `idempotency_ledger` BigQuery
  table** through `LedgeredBookingWriter`, which wraps every booking
  writer. The key is **patient + appointment reason**, not per call: the
  same patient asking twice for the same reason gets the existing booking
  back, for `booking_dedupe_window_days` (30 by default). Known limits:
  - **Latency.** Each booking turn runs two or three DML statements
    (~1–2 s each), so booking turns will miss the p95 < 1,500 ms target.
    Firestore (transactional, millisecond writes) is the post-MVP fix; it
    was deferred because the PRD names this table.
  - **Patient identity is the callback number**, hashed. Two patients
    sharing one phone (a parent booking for children) collide on the same
    reason. Real patient matching (PatNum) would fix it.
  - **The reason is an English keyword classifier** (`general` when
    nothing matches), so two different requests can share `general`.
  - **A token left `pending`** (crash between the PMS write and
    `complete()`) is never re-claimed automatically: every retry is handed
    to staff until a person resolves it. Writing twice is the incident; a
    handoff is not. It is no longer silent: the moment it happens
    (`booking_ledger` outcome `complete_failed`, with the confirmation
    that WAS written) and any retry that finds a token pending for more
    than `booking_pending_stale_minutes` (`stale_pending`) feed the
    `booking_ledger_stuck` alert, and RUNBOOK §7.1 is the procedure (check
    the PMS, then mark the row completed or failed). Still manual: an
    automatic reconcile would need to ask the real PMS whether the
    appointment exists, and there is no real PMS on GCP. Not yet seen
    firing on GCP (it needs a crash mid-write).
  - The 30-day window is a product assumption, not a clinical rule.
  - **Verified on GCP (2026-12-15)** against the real BigQuery ledger: a
    repeated booking returned the same confirmation. **Concurrent retries
    verified on GCP (2026-12-16, v13)** with RUNBOOK §4.12: 4 parallel
    requests for the same booking gave a single confirmation number — one
    `booked` in the ledger, no second PMS write. With this, the INC-104
    fix is verified end to end on GCP; what remains open is the manual
    resolution of a stuck `pending` token (above) and the `booking_ledger_stuck`
    alert, which has not been seen firing.
- **The appointment itself is not stored in BigQuery.** On GCP the PMS is
  `FakeBookingWriter`, in memory: its appointments disappear when the
  instance restarts. What BigQuery keeps is the `idempotency_ledger` row
  (`practice_brain` dataset): token, `status`, timestamps and, in
  `response_payload`, the confirmation that was returned. The
  `pms_appointments` table exists in Terraform but **no code writes to it**
  yet; it is the planned local mirror of PMS bookings, needed once a real
  PMS is connected.
- No patient-matching or slot-finding logic exists — `book_appointment`
  assumes a provider and a start time are already decided.
- There is **no cancel or reschedule integration** at all (see §8).
- Only Open Dental is integrated. Per the PearlDesk case, this covers 44%
  of locations — the remaining 56% (Dentrix, Eaglesoft) have no public API
  with portfolio-accessible test credentials (ADR-015).
- The `ODFHIR {DeveloperKey}/{CustomerKey}` header and the `/appointments`
  payload were confirmed via documentation, not a live account —
  `tests/test_opendental.py` verifies the *request this code would send*
  via `httpx.MockTransport`, never a real response.

## 3. INC-123 (model version pinning + fallback)

- **Verified on GCP (2026-12-15)** with a chaos test: the Guard's model was
  set to a nonexistent ID (`MODEL_GUARD=gemini-does-not-exist`), turns kept
  being answered, and `model_fallback` lines with `component=guard`
  appeared. The same test exposed the Post-Guard JSON bug (§5). The
  Guard, Post-Guard and ADK scheduler each try a pinned primary, then a pinned fallback model
  (`MODEL_*_FALLBACK`), then their deterministic path (regex rules, or a
  staff handoff for the scheduler, which used to return a 500). Each step
  down writes an `event=model_fallback` log line, feeds
  `record_model_fallback`, and shows up in `turn_telemetry`
  (`model_fallbacks`, `degraded_to_rules`). `infra/monitoring.tf` alerts on
  more than 3 fallbacks in 5 minutes.
- **History:** before this, failures degraded silently. During the first
  deploy the pinned Gemini 2.5 models had been retired and the Guard kept
  "working" on its regex fallback; the outage was only visible in the logs.
- **Only two verified models.** Each role falls back to the other of
  `gemini-3.8-flash` / `gemini-3.5-flash-lite`. A family-wide retirement,
  or a Vertex AI outage in the `global` location, takes out both, and the
  turn runs on deterministic rules (and the alert fires).
- **Booking-completion detection (ADR-036).** INC-123's real damage was a
  6.2-point drop in booking completion that went unnoticed for 5 days.
  The unit is the **call**, not the turn: each call session (`call_id`)
  writes one `call_booking_milestone` line when it first tries to book and
  one when it first gets a confirmation, so a caller who needed two tries
  is one completed call. The alert fires only when at least
  `booking_alert_min_calls` (10) calls tried to book in
  `booking_alert_window` (6 h) AND fewer than
  `booking_completion_rate_alert` (70%) of them completed — a handful of
  calls never pages anyone. Per-turn `booking_outcome` / `booking_path`
  stay in `turn_telemetry` for debugging. Limits:
  - **Fixed threshold, not a learned baseline.** 70% is a guess; set it
    from observed traffic.
  - **A quiet practice may never reach the minimum** in the window, so a
    regression there waits for more calls (or a longer window).
  - **It only sees calls the Guard sends to booking.** If a model change
    makes the Guard classify "I'd like a cleaning appointment" as an FAQ,
    the caller gets information about cleanings, no booking attempt is
    recorded, and this alert sees neither an attempt nor a failure — fewer
    bookings, no alarm. Today only the Launch Gate's routing cases (before
    deploy) and the per-route turn counts would show it.
  - Sessions live in memory per instance (§11): a call that moves to
    another instance counts as a new call there.
  - Since ADR-038 every turn of a booking dialog reports `not_completed`
    until the booking, with `booking_path=dialog` and a `booking_step`
    label; the per-call milestones are unchanged.
  - **Verified on GCP (2026-12-15), before ADR-038:** one call that first gave no callback
    number (`not_completed`) and then booked through the MCP agent
    (`completed`, `booking_path=mcp_agent`) wrote exactly two milestones,
    `attempted` and `completed`, under one `call_ref`, and the alert stayed
    silent (1 call, under the 10-call minimum). Cloud Monitoring accepted
    the PromQL alert once the metric had data. The alert actually FIRING
    on a real drop has not been exercised (it needs 10+ failing calls).
  - `completed` means a confirmation exists (FakeBookingWriter on GCP), not
    that a real PMS slot was taken.
- **No timeout per model call.** A slow primary is not abandoned for the
  fallback; only errors and malformed answers move down the chain. A hung
  call still breaks the latency target.
- **The embedder has no fallback.** `text-embedding-005` failing still
  fails the FAQ turn. A different embedding model would produce vectors
  incompatible with the indexed chunks, so the fix is not a simple swap.
- **Retirement dates are tracked by hand.** Pinning protects against silent
  upgrades but creates a new failure mode — a pinned model being retired.
  The Gemini 2.5 family was retired on Vertex AI in October 2026 (it still
  appears in Model Garden but returns 404); see ADR-022.

## 4. Fixed by the eval harness — history

- **Emergency lexicon gap (Phase 10→11)**: the Phase 3 Guard Router
  keyword list missed 2 of the 4 exact golden-set E-01 phrasings ("my
  face is puffy and I feel hot", "my jaw is huge and I'm burning up").
  Found by actually running `eval/run_evals.py`, fixed the same session.
- **Project-scoped BigQuery IAM (Phase 10→11)**: `infra/iam.tf` originally
  granted `roles/bigquery.dataEditor` at the project level, not scoped to
  the `practice_brain` dataset — meaning a hypothetical future table with
  real SSNs, in the same GCP project, would have been automatically
  readable by the app's own service account. Closed in ADR-018, now
  dataset-scoped. The static checker that caught this
  (`eval/harness/infra_check.py`) itself needed a fix first (its first
  version produced a false "pass").
- A **minor, unrelated regex gap** remains open: the emergency pattern
  `knocked[\s-]?out\s+tooth` only matches that literal word order and
  misses "my tooth got knocked out." Not part of any golden-set scenario,
  so it was logged here rather than silently expanded — a safety-critical
  regex deserves the same scrutiny as the fixes above.

## 5. Fixed during the first real GCP deployment — history

None of these could have been caught by syntax checks or by the Fake path;
all of them surfaced only against real services. Details and fixes are in
[`infra/README.md`](../infra/README.md#deployment-notes).

- **Retired Gemini models.** `gemini-2.5-*` returned 404 on Vertex AI. Moved
  to `gemini-3.8-flash` (Guard, Scheduler) and `gemini-3.5-flash-lite`
  (Post-Guard), which are served from the `global` location, not
  `us-central1` (ADR-022).
- **Gemini client defaulting to the Developer API.** A bare
  `genai.Client()` (and ADK's `LlmAgent`) asked for an API key. Fixed with
  `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_CLOUD_PROJECT` and
  `GOOGLE_CLOUD_LOCATION` on the Cloud Run service.
- **DLP templates.** They were referenced by numeric name instead of full
  resource ID (`.id`), the service account lacked the
  `dlp.inspectTemplatesReader` / `dlp.deidentifyTemplatesReader` roles, and
  the de-identify template had an unsupported `limits` block.
- **BigQuery streaming buffer.** Rows written with streaming inserts cannot
  be `UPDATE`d for ~30 min, which broke `/rag/promote`. Writes now use load
  jobs (ADR-024). `version_id` also had to change from `INTEGER` to
  `STRING`.
- **ADK runner API.** `Runner.run` needed a `types.Content` message, an
  existing session (now one per turn, so no history leaks between
  callers) and final-response text extraction.
- **Missing `consent_registry` table** that `BigQueryConsentGate` queries —
  added to `infra/bigquery.tf`.
- **Image not updating.** Terraform ignores `container_image` after the
  first apply (so CI/CD can own it), so new images must be rolled out with
  `gcloud run services update --image`.
- **Post-Guard LLM judge never ran (found by the INC-123 fallback test,
  2026-12-15).** Forcing a nonexistent Guard model to exercise the fallback
  chain surfaced `model_fallback` lines from the *Post-Guard*, which had not
  been touched: `JSONDecodeError: Expecting value: line 1 column 1`. The
  pinned model answered "ONLY JSON" with a fenced block, `json.loads`
  failed on every turn, and the judge silently dropped to the regex rules —
  safe (the rules always run first) but a missing safety layer, exactly the
  silent degradation INC-123 is about. Fixed: both guards request
  `response_mime_type="application/json"` and parse with
  `parse_model_json` (tolerates fences and surrounding prose; an empty
  answer is reported as such). How long it had been failing is visible in
  the `model_fallback` logs.

## 6. Endpoint authentication

The Cloud Run service is **private**: there is no `allUsers` invoker
(ADR-023), so only identities with `roles/run.invoker` can call it,
typically through `gcloud run services proxy`. That closes the public
exposure the earlier `dev` configuration had.

What is still missing is **app-layer authentication**: nothing in
`src/app/main.py` checks an API key, a signed webhook (e.g. a telephony
provider's request signature), or a user role. Anyone who *can* invoke the
service can call the validation endpoints that write data
(`/rag/ingest`, `/rag/promote`, `/consent/grant`). Signature verification
is deferred to the Post-MVP telephony phase (see the PRD), when a real
external caller exists.

The network edge from ADR-020 (Load Balancer + Cloud Armor) is **written
but disabled**: `infra/network.tf` creates nothing unless
`enable_public_edge = true`, and it has never been applied. Enabling it is
not a flag flip — it also needs the Compute API, a real domain, a Cloud Run
ingress restriction that is not wired yet, and a decision on public
invocation that depends on the app-layer auth above (see the checklist at
the top of the file). The VPC Service Controls perimeter from ADR-021 is
**proposed only**: `infra/vpc_sc.tf` is not in this repository, and it
would need a Google Cloud organization.

## 7. CI and CD

`.github/workflows/ci.yml` runs on every push and every pull request to
`main`: `pytest`, the Launch Gate (`eval/run_evals.py --llm-judge fake`,
exit 1 on NO-GO) and `terraform fmt -check` + `validate`. It needs no cloud
credentials and no secrets — every backend runs on its Fake. **Verified on
GitHub (2026-12-16):** green on the first push.

`.github/workflows/deploy.yml` (ADR-039) runs after CI succeeds for a push
to `main`: it builds the image tagged with the commit SHA, pushes it to
Artifact Registry and deploys the Cloud Run service and the ingest job,
authenticated with Workload Identity Federation (`infra/wif.tf`, no keys,
only this repository on `main`). Terraform state is remote in GCS
(ADR-037). **Verified on GitHub + GCP (2026-12-16):** after `enable_cd =
true` + `apply` and the secrets and variables in the GitHub environment
`main`, a push to `main` ran CI, then `deploy`, which authenticated through
Workload Identity Federation, pushed the SHA-tagged image and rolled it out.
The first run failed on a malformed `CLOUD_RUN_SERVICE` variable; the
workflow now validates its variables and secrets before building.

Still missing:

- **The gate does not block merges by itself.** `main` needs a branch
  protection rule (or ruleset) that requires both CI jobs; that is a GitHub
  setting, not a file in this repository. Without it, a direct push to
  `main` still only deploys if CI passes, but nothing stops the push.
- **CD deploys the image only.** Terraform (infrastructure, IAM, env vars)
  is still planned and applied by a person (RUNBOOK §3.3), by design: the
  deployer cannot change IAM. A change that needs both (a new env var the
  new code reads) must be applied BEFORE pushing the code.
- **No smoke test after the deploy.** The workflow trusts Cloud Run's
  rollout (a revision that fails its startup probe is not served); it does
  not call `/agents/turn`, because the service is private and the deployer
  has no invoker role. Rollback is a manual `gcloud run services
  update-traffic` to the previous revision.
- **No approval step.** Every green push to `main` goes live; a GitHub
  environment with required reviewers would add one.
- **The real-model eval path** (`--llm-judge vertex`) never runs in CI; it
  needs GCP credentials and costs money, so it belongs in a manual or
  scheduled workflow.
- **CI checks the Fake backends only.** A bug that only shows up against
  real Vertex AI, DLP or BigQuery (like every bug in §5) passes CI.

## 8. Booking: cancel and reschedule

- The Guard's `booking` route covers book, reschedule **and** cancel. The
  booking branch originally booked a new appointment for all three — a
  caller asking to cancel heard "You're booked." Fixed (ADR-025):
  cancel/reschedule requests never write an appointment and are handed to
  staff.
- Detection uses **English keywords** (`cancel`, `can't make it`,
  `reschedule`, `move`, `push back`...). Paraphrases and other languages
  are not detected yet; the more robust fix is for the Gemini Guard to
  return the booking action itself.
- There is no PMS cancel/update call, so the agent cannot complete these
  requests on its own.

## 9. Practice Brain content

`content/approved/demo-practice/v1.md` is a single logistics-FAQ document
(hours, new patients, cancellation policy, insurance, services, reminders,
payment, emergency escalation) grounded in the PearlDesk case's product
scope — it states the assistant cannot verify insurance coverage or take
payment by phone. It has been ingested into BigQuery on GCP and answers
real FAQ questions through `text-embedding-005` + Vector Search.

- **Re-ingesting a version duplicates it.** `chunk_id` is a random UUID and
  the BigQuery load only appends, so running the same version twice stores
  its chunks twice and search returns repeated passages.
  `scripts/ingest_demo_content.py` mitigates this by ingesting only the
  latest version per practice by default (ADR-026); the real fix is a
  deterministic `chunk_id` plus a `MERGE`.
- **One demo practice, one document.** Retrieval quality has been checked by
  hand in the simulator, not measured — there is no retrieval eval set.
- **Locally the Practice Brain starts empty.** Without GCP, the app uses an
  in-memory store, so FAQ answers need an ingest through the API first.

## 10. 22 of 25 golden-set scenarios remain un-automated

Per ADR-006, only E-01, E-24, and E-25 from the 25-scenario
`M3_S7_Eval_Suite_Workbook` golden set are wired into `eval/run_evals.py`
as MUST-PASS. The other 22 scenarios plus GAP-01 are logged in
`eval/golden_set.json`'s `post_mvp_backlog` field but have no grader, no
harness entry, and have never been run in any form.

## 11. INC-131 — per-turn cost telemetry and rate limiting

Closed in code and deployed on GCP:

- Every `/agents/turn` emits one `turn_telemetry` structured log line
  (latency, estimated cost, tokens, model calls) and `infra/monitoring.tf`
  turns it into log-based metrics with three alerts: p95 latency, p95 cost
  per turn, and turn volume per 5 min. It is a **log line only**: the
  BigQuery table also named `turn_telemetry` exists in Terraform but no
  code writes to it (a planned sink for long-term analysis; today
  `scripts/success_metrics.py` reads exported logs instead).
- **Cost is an estimate.** Tokens come from `usage_metadata` when the SDK
  returns it, otherwise from characters / 4 (`cost_estimated: true`).
  Embeddings are always estimated. Prices are a Terraform variable, not
  code; a model with no price shows up in `unpriced_models` and counts as $0,
  so an empty price map under-reports cost.
- **Rate limiting is per instance and in memory** (`src/app/rate_limit.py`):
  buckets reset on cold start and are not shared, so the real ceiling is
  `cloud_run_max_instances` × the configured limits. The per-IP key trusts
  `X-Forwarded-For`, which a caller can spoof; the global bucket is the cap
  that does not depend on it. A shared limiter or Cloud Armor rate rules
  (ADR-020) replace this once there is public traffic.
- Only `/agents/turn` is limited. `/rag/ingest`, `/rag/query` and
  `/consent/grant` also spend budget but are validation surfaces behind
  the private service (§6).
- A failed model call that falls back to the regex path records no usage,
  so its turn reports less cost than was spent on the failed attempt.
- **Per-call budget (ADR-036).** INC-131 was a hold loop: many cheap turns
  in one call, each normal to the per-turn cost alert.
  Every turn belongs to a call session (`src/app/call_session.py`): a
  telephony client sends its own `call_id`; otherwise the server opens a
  session on the first turn and returns the `call_id` to send back (the
  simulator does). Spend and turns add up per call and, past
  `call_cost_budget_usd` or `call_max_turns`, the call is handed to a
  human with no further model call; `call_budget_exceeded` lines feed an
  alert. A session ends only after `call_session_idle_minutes` without
  turns, so a long loop never resets its own budget. Logs carry a hashed
  `call_ref`, never the `call_id`. Limits:
  - **In memory, per instance** (like the rate limiter): a call whose
    turns land on another instance starts a new session there, with a
    fresh budget (and a repeated first-turn disclosure).
  - **A client that never sends the `call_id` back** opens a new session
    every turn and is never capped per call; only the rate limits apply.
    A real telephony adapter always has a call SID, so this is a client
    bug, not a bypass the caller controls.
  - The cost cap depends on configured prices; the turn cap does not.
  - **Parallel turns of one call:** the turn cap is checked and counted in
    one atomic step (found on GCP: 4 parallel turns used to pass a 3-turn
    cap, because the check ran before the turn and the count after it).
    A turn's cost is only known when it ends, so turns already in flight
    can overshoot the cost cap; the turn cap stays exact.
  - The handoff is a sentence, not a transfer — no telephony exists yet.
  - **Verified on GCP (2026-12-15)** with `call_max_turns = 3`: turns
    past the cap returned `handoff` (`call_budget_exceeded: turns`) with
    no model call, and the alert email arrived (about 5-10 minutes after
    the cut, the log-based metric's delay). The same test found the
    parallel-turns race above. A first attempt seemed to fail only
    because the cap had not been applied (still 60).

## 12. MCP tools (ADR-033, ADR-038, ADR-040)

The FastMCP server is served at `/mcp/` by the same app. ADR-038 removed
the Gemini booking agent that called it, which left the tools unused by
`/agents/turn`; ADR-040 made the booking dialog their client: on Cloud Run
(`BOOKING_TOOLS_TRANSPORT=mcp`) it finds times, books and sends the SMS
through `find_open_slots`, `book_appointment(appointment_reason, slot_id)`
and `send_appointment_confirmation_sms` over loopback MCP. `escalate_to_human`
is not called by the dialog (a handoff is the reply itself).

- **Verified in CI:** the tools over the real MCP protocol (uvicorn +
  FastMCP client), ADK's `McpToolset` discovering them, idempotency and
  consent enforced inside the tools, the schema rejecting unknown reasons,
  `book_appointment` refusing a call without an identified patient
  (`patient_not_identified`) or for a time that is not open
  (`slot_not_open`), the dialog's filters on `find_open_slots`, a full
  `/agents/turn` booking whose three tool calls go over MCP with no
  fallback, and the fallback to in-process tools when the server is
  unreachable (recorded as `model_fallback`, component `scheduling_tools`).
- **Verified on GCP (2026-12-15), before ADR-038:** the Gemini booking
  agent choosing and calling the tools.
- **Verified on GCP (2026-12-16), ADR-040:** with
  `BOOKING_TOOLS_TRANSPORT=mcp` applied and the image deployed by CD, a
  booking through the simulator completed with the dialog calling the MCP
  tools (`turn_telemetry.booking_tools = "mcp"`, RUNBOOK §4.4). The
  in-process fallback has not been triggered on GCP (CI only).
- **In-process fallback:** if the MCP call fails, the booking still
  completes through the same policy code, so a broken MCP layer shows up
  only as `model_fallback` events and the fallback alert, not as failed
  calls.
- **Loopback runs on the same instance:** a slow tool (a BigQuery DML on
  `book_appointment`) holds one more request on the instance while the turn
  waits; Cloud Run concurrency covers it at portfolio volume.
- **The tools trust the identity headers** (`x-practice-id`,
  `x-caller-phone`, `x-patient-id`). Anyone who can invoke the private
  Cloud Run service could call `/mcp/` as any patient — the same exposure
  as the other validation endpoints (§6). App-layer auth closes both.
- `escalate_to_human` is logged, not connected to a real transfer.

## 13. Practice Brain content from Cloud Storage (ADR-034, ADR-035)

On GCP, approved documents (`approved/<practice_id>/v<N>.md` in the
practice_brain bucket) are ingested AND promoted by a Cloud Run Job under
the `ingestion_pipeline` account, every Monday at 06:00
America/Los_Angeles (Cloud Scheduler) or on demand. The app's service account has no Cloud
Storage access; the job's account can only list the bucket and read
`approved/` (IAM condition, checked by the Launch Gate). What is verified
and what is not:

- **Verified in CI:** version selection; the GCS source against a fake
  client (approved/ only, staging/ not found, path traversal rejected);
  the job (ingests and promotes the latest new version, replaces the live
  one, never publishes an empty document, recovers a failed promotion
  without re-ingesting, respects a rollback once the bad version leaves
  approved/, spends no embeddings on an idle run, respects the per-run cap,
  survives one bad document); `/rag/ingest-approved` locally
  and its 409 on GCP; the IAM control against the real `iam.tf`.
- **Not verified yet:** the Terraform for the job and the scheduler, a
  real run reading the bucket, and that the IAM condition denies a
  `staging/` read. Only GCP can show them (see the deploy steps).
- **A failed run alerts no one.** The job logs `ingest_job_finished` and
  exits 1 on failure, but there is no alert policy on it yet; a failed
  Monday run is only visible in the Cloud Run Jobs console or the logs.
- **Approving is publishing.** Copying a document to `approved/` puts it
  in front of callers on the next run, with no second human check. The
  approver must review it as live content. There is no automated content
  check before promotion beyond "not empty" — a quality gate (e.g. running
  the practice's golden questions against the new version first) is the
  natural next step.
- **Rollback has two steps,** and the first is easy to forget: remove the
  bad version from `approved/`, THEN `/rag/promote` the previous version.
  Promoting by hand alone is undone by the next Monday run.
- **Up to a week of delay.** Approved content waits until the next Monday
  unless someone runs the job by hand. Deliberate: content changes rarely.
- **Only the latest approved version per practice is considered.** If v2
  and v3 are both approved in the same week, only v3 is ingested.
- **Approval is a manual copy** (`gcloud storage cp staging/... approved/...`)
  with no reviewer record beyond object versioning and Cloud Audit Logs
  (Data Access logs for GCS are off by default). No UI, no two-person rule.
- **The app can still write Practice Brain content.** Its
  `bigquery.dataEditor` on the `practice_brain` dataset is also what the
  idempotency ledger needs. Real write separation needs two datasets —
  content (read-only for the app) and operational (ledger). Not done.
- **`/rag/ingest` still exists** and accepts document text in the body,
  bypassing the approval flow — on GCP too, since the app can write to
  BigQuery. It is a validation surface behind the same IAM as the rest
  (§6); remove it once nobody needs local experiments.
- **The demo content already in BigQuery** was ingested through
  `/rag/ingest`. Uploading the same file as `approved/demo-practice/v1.md`
  is safe: the job sees v1 already ingested and skips it.

## 14. Confirmation SMS is simulated

No SMS provider is connected (real telephony is out of the MVP — PRD,
Out of Scope and Post-MVP Roadmap). What is real and what is not:

- **Real:** the consent check (INC-138) against `consent_registry` in
  BigQuery, inside the SMS tool and the deterministic booking path; the
  fixed message template; the decision whether to send.
- **Simulated:** delivery. Nothing reaches the phone. This was confirmed on
  GCP: a booking with consent on file returned `sms_sent: true` and no text
  arrived.
- **How it is made visible:** `policy.SMS_DELIVERY = "simulated"`, reported
  as `sms_delivery` in the `/agents/turn` response and in `turn_telemetry`,
  as `delivery` in the MCP tool result and in the `sms_dispatched` log line,
  and as "SMS simulated (not delivered)" in the simulator. The caller is
  told they won't receive a text. `sms_sent: true` means "consent passed and
  the message was handed to delivery", never "delivered".
- **To make it real:** an SMS provider (e.g. Twilio, the same vendor as the
  voice roadmap item), credentials in Secret Manager, US A2P 10DLC brand
  and campaign registration (days to weeks; unregistered traffic to US
  numbers is blocked or filtered), a sending number, STOP/opt-out handling
  written back to `consent_registry`, delivery-status callbacks, and then
  `SMS_DELIVERY = "provider"`.
- **Consent on GCP is not writable through the API.** `/consent/grant`
  only works with the in-memory gate; on GCP consent is a row in
  `consent_registry`, inserted outside the app (as the PMS or a web form
  would), by design — an API that grants consent would defeat INC-138.

## 15. Patient identification, intent agent and booking dialog (ADR-038)

A booking now identifies the caller (name + date of birth) against the
`patients` registry before offering times, over several turns. On every
turn the Guard checks safety and a separate Gemini intent agent decides the
action; Cloud DLP extracts the name and date of birth. What is verified and
what is not:

- **Verified in CI (simulated Gemini and DLP clients):** the whole dialog
  (found, not found + retry, ambiguous, inactive, unclear ×3, caller exit,
  3 declined offers, slot taken during the call, already booked across
  calls, two patients sharing a phone, an emergency interrupting, a
  question in the middle answered and the dialog resumed, 4 parallel final
  answers writing once); the intent agent's JSON validation and its
  fallback to rules; DLP extraction and its fallback; that neither the name
  nor the date of birth reaches a response, a log line or the intent agent.
- **Verified on GCP (2026-12-16, image v14):** with the `patients` table
  created by `terraform apply` and the demo patient added with
  `scripts/patient_record.py`, through the simulator: a full booking
  (Gemini intent agent deciding each turn, Cloud DLP extracting the name
  and date of birth, the record found, two times offered, booked); a
  preference for other times ("Thursday afternoon") and a question in the
  middle of the booking answered with the dialog resumed; an unregistered
  caller retried once and handed to staff.
- **Also seen on GCP:** an ambiguous record (`handoff_ambiguous` in
  `turn_telemetry`, 2026-12-16).
- **Not verified on GCP yet:** the parallel final answers of RUNBOOK §4.12
  in the dialog form, the inactive record, and the DLP and intent-agent
  fallbacks (simulated in CI only).
- **Cost and latency.** The intent agent is one more Gemini call on every
  non-emergency turn (an FAQ turn is now Guard + intent + answer = 3), and
  DLP adds one `inspect_content` on the two identification turns. A booking
  takes at least 4 turns instead of 1, so a booking CALL costs more and
  lasts longer; the per-call budget (§11) caps it.
- **Exact-match identity.** The registry stores a hash of the normalized
  name + DOB, so a nickname ("Bob" for "Robert"), a middle name the record
  lacks, or a misheard surname does not match: one retry, then staff.
  DLP improves what is extracted, not how it matches.
- **The hash is not a secret.** `identity_hash` is an unsalted SHA-256 of
  low-entropy data (names + a date): anyone with read access to the table
  and a name list could test candidates. Read access stays with the app's
  account; a keyed HMAC with the key in Secret Manager is the fix
  (roadmap).
- **No registration by phone.** New callers are handed to staff; rows are
  added outside the app with `scripts/patient_record.py`. Nothing syncs the
  registry with a PMS yet (Open Dental's patient API is the roadmap item).
- **Demo calendar.** Open times come from a weekday grid (9–11, 13–16,
  1-hour slots, next 14 days, `PRACTICE_TIMEZONE`) minus what the in-memory
  booking writer already holds, so they reset with each instance. With Open
  Dental configured the finder returns no slots (`NoAvailability`) and the
  dialog hands off. A real schedule API is the roadmap item.
- **Dialog state is in memory**, in the call session (§11): a call whose
  next turn lands on another instance starts over.
- **Follow-up is only logged.** After 3 declined offers the caller is told
  staff will call back; that is a `booking_follow_up` log line, not a task
  in any system.
- **Rules fallback is weaker.** Without the model, the router cannot tell a
  question from an answer inside a dialog (everything that is not an exit
  is an answer), and the slot reader understands ordinals, weekdays, times
  and simple preferences only. Each fallback is a `model_fallback` line
  (`component=intent_router` or `identity_extractor`) and counts toward the
  existing fallback alert.

## 16. Latency misses the Quality Bar on every model turn (measured)

Quality Bar §5 asks for p50 < 800 ms and p95 < 1,500 ms per turn. Measured
on GCP from `turn_telemetry.latency_ms` (7 days to 2026-12-16):

| Turns | n | Result |
|---|---|---|
| Booking dialog, current version (ADR-038/040) | 14 | p50 ≈ 7.4 s, slowest 18.6 s |
| — identification (`ask_name`, `ask_dob`, retries) | 9 | ≈ 5–6 s (one cold start at 11.8 s) |
| — registry lookup (`offer`, `not_found_retry`, `handoff_*`) | 4 | 7.5–13.7 s |
| — booking write (`booked`) | 1 | 18.6 s |
| FAQ, previous version | 17 | p50 ≈ 16 s, p95 ≈ 25 s |
| Emergency | 1 | 6.3 s |
| Handoffs with no model call (per-call budget) | 13 | < 20 ms |

Small samples, measured from a simulator, with cold starts included — but
an order of magnitude off the target, not a rounding error. Earlier docs
said only booking turns would miss; that was wrong.

Why, in order of weight:

- **Three sequential model calls per turn** — Guard, intent agent, then
  the Post-Guard judge — ≈ 5 s together. The judge also reviews the
  dialog's fixed template text, which no model wrote.
- **Cloud DLP** on the identification turns, the **BigQuery registry
  lookup** after the date of birth, and **2–3 ledger DML statements**
  (~1–2 s each) on the booking turn.
- **Cold starts:** `cloud_run_min_instances = 0` (no idle cost).
- ADR-040's loopback MCP calls are milliseconds, not visible at this scale.

Known fixes, post-MVP, roughly by gain: skip the Post-Guard judge on
template text (the regex pass still runs); run the Guard and the intent
agent in parallel (the intent is discarded on an emergency); one warm
instance (`cloud_run_min_instances = 1`, an idle cost); Firestore for the
ledger (ADR-029); a streaming voice stack that speaks while it thinks.

**Applied (ADR-041, 2026-12-16) — not yet measured on GCP:**

- `turn_telemetry.timings_ms`: milliseconds per step (`redact`, `guard`,
  `intent`, `faq`, `booking`, `booking.identity`, `booking.patient_lookup`,
  `booking.write`, `mcp.<tool>`, `model.<component>`, `post_guard`). Steps
  overlap by design (the intent runs during the guard; `model.*`, `mcp.*`
  and `booking.*` are inside their step).
- Minimal thinking (`thinking_config.thinking_level = MINIMAL`,
  `GEMINI_THINKING_LEVEL`) on the Guard, intent agent and Post-Guard judge.
  A model that rejects it is retried once without it and remembered, so a
  config mismatch never triggers the fallback chain. The ADK FAQ composer
  is unchanged (measure it first: `timings_ms.faq`).
- The Post-Guard judge runs only on model-composed text (FAQ answers with
  sources); templates still get the regex, the disclosure and the DLP
  output redaction.
- The Guard and the intent agent run in parallel when the intent agent is
  model-backed (`PARALLEL_GUARD_AND_INTENT`). On an emergency the intent is
  not awaited; its tokens may be priced after the turn (a small cost
  under-count on emergency turns only).

Not applied: `cloud_run_min_instances = 1` (an always-on cost; set it in
`terraform.tfvars` to remove cold starts) and Firestore for the ledger.
