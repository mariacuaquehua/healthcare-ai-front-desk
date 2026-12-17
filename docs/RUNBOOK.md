# Runbook — build, deploy, verify

Copy-paste commands to run the project locally, release a new version to
GCP, and check that it came up correctly. Every command runs from the
**repository root**. Design background lives in
[`ARCHITECTURE.md`](ARCHITECTURE.md); what is unfinished lives in
[`KNOWN_GAPS.md`](KNOWN_GAPS.md); first-time infrastructure setup and
deploy lessons live in [`infra/README.md`](../infra/README.md).

Contents:

1. [Variables used below](#1-variables-used-below)
2. [Local: run, test, validate](#2-local-run-test-validate)
3. [Release a new version to GCP](#3-release-a-new-version-to-gcp)
4. [Smoke tests (curl)](#4-smoke-tests-curl)
5. [Consent records](#5-consent-records)
6. [Practice content: publish and roll back](#6-practice-content-publish-and-roll-back)
7. [Logs that prove it works](#7-logs-that-prove-it-works)
8. [Troubleshooting](#8-troubleshooting)

---

## 1. Variables used below

Set these once per shell. The names come from Terraform outputs, so they
always match what is deployed.

```bash
export PROJECT_ID=<your-project-id>
export REGION=us-central1
export TAG=v14                                  # bump on every release
export IMAGE=$REGION-docker.pkg.dev/$PROJECT_ID/healthcare-ai/app:$TAG

export SERVICE=$(terraform -chdir=infra output -raw cloud_run_service_name)
export JOB=$(terraform -chdir=infra output -raw ingest_job_name)
export SCHEDULER=$(terraform -chdir=infra output -raw ingest_scheduler_name)
export BUCKET=$(terraform -chdir=infra output -raw practice_brain_bucket)
export DATASET=$(terraform -chdir=infra output -raw bigquery_dataset)

export BASE_URL=http://localhost:8080          # the tunnel (§3.5) or local uvicorn (§2.2)
```

`BASE_URL` is the only thing that changes between local and GCP: every
curl in §4 works against both.

---

## 2. Local: run, test, validate

No GCP needed. With no `.env`, every external dependency (DLP, Vertex AI,
BigQuery, Cloud Storage, Open Dental) runs on its in-memory Fake.

### 2.1 Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2.2 Run the app

```bash
uvicorn src.app.main:app --port 8080 --reload
```

- Web chat simulator: <http://localhost:8080/simulator>
- OpenAPI explorer: <http://localhost:8080/docs>

The local Practice Brain starts empty unless you start the app with
`SEED_DEMO_CONTENT=true` (the Docker image sets it), which loads
`content/approved/` at startup. Or load it by hand (it reads
`content/approved/`, ingests and promotes):

```bash
python3 -m scripts.ingest_demo_content --via-api $BASE_URL
```

### 2.3 Tests and the Launch Gate

```bash
pytest -q
```

Expected: all tests pass (248 at the time of writing).

```bash
python -m eval.run_evals
```

Expected last line: `Launch Gate: GO`. CI runs both on every push
(`.github/workflows/ci.yml`); a `NO-GO` blocks the release.

### 2.4 Validate the infrastructure code

```bash
terraform -chdir=infra fmt -recursive
terraform -chdir=infra init -backend=false
terraform -chdir=infra validate
```

Expected: `Success! The configuration is valid.` CI runs
`fmt -check -recursive` and `validate`; run `fmt` locally before
committing so the check passes. `-backend=false` skips the GCS state
bucket, so this step needs no credentials; §3.3 connects to it.

---

## 3. Release a new version to GCP

First time on a new project? Do the one-time setup in
[`infra/README.md`](../infra/README.md) (Artifact Registry repository,
`terraform.tfvars`, first `apply`) and come back here.

**With CD set up (ADR-039, infra/README.md "CD from GitHub Actions"):** a
push to `main` that passes CI is built and deployed by
`.github/workflows/deploy.yml` — §3.2 and §3.4 happen on their own, with
the commit SHA as the image tag. You still do §3.3 by hand, and **before**
pushing code that needs the new infrastructure (a column, an env var, a
permission). Watch it with `gh run list --workflow=deploy --limit 3`.
Rollback: `gcloud run services update-traffic $SERVICE --to-revisions=<previous-revision>=100 --region=$REGION`.

Without CD, by hand — order matters: **build the image → apply
infrastructure → deploy the image.** The image must exist before Terraform
references it, and new code may need infrastructure (a column, a
permission) that only the `apply` creates.

### 3.1 Check locally first

Run §2.3 and §2.4. Do not release on `NO-GO`.

### 3.2 Build and push the image

```bash
gcloud builds submit --tag $IMAGE .
```

Set the same value as `container_image` in `infra/terraform.tfvars`, so a
fresh `apply` (and any recreated resource) uses this image.

### 3.3 Plan and apply the infrastructure

State lives in the GCS bucket named in `infra/backend.hcl` (one-time setup
in `infra/README.md`). Connect to it first; it is a no-op if already done:

```bash
terraform -chdir=infra init -backend-config=backend.hcl
```

```bash
terraform -chdir=infra plan -out=tfplan
```

Read the summary line (`Plan: X to add, Y to change, Z to destroy`)
before applying:

- `~ update in-place` on the Cloud Run service is normal: it creates a new
  revision with no downtime.
- **Stop on `-/+ must be replaced`** for the service, the job or a BigQuery
  table, and on any destroy you did not expect.
- Env vars live in an ordered list: removing one makes every later entry
  look changed. Compare names, not positions.

```bash
terraform -chdir=infra apply tfplan
```

If it fails with `404 Cannot find metric(s)` (alert policies) or right
after enabling an API (e.g. Cloud Scheduler), it is propagation delay:
wait ~10 minutes and run `plan` + `apply` again.

### 3.4 Deploy the image

Terraform ignores image changes after creation (see `infra/README.md`),
so new images go out with gcloud — the service **and** the ingest job,
which share the image:

```bash
gcloud run services update $SERVICE --image=$IMAGE --region=$REGION
gcloud run jobs update $JOB --image=$IMAGE --region=$REGION
```

### 3.5 Open a tunnel to the private service

The service has no public invoker. In a second terminal, leave this
running:

```bash
gcloud run services proxy $SERVICE --region=$REGION --port=8080
```

Then run §4 against `BASE_URL=http://localhost:8080`.

---

## 4. Smoke tests (curl)

Each test states what a healthy deploy returns. On GCP these exercise the
real Gemini, DLP, BigQuery and MCP paths.

### 4.1 Up and configured

```bash
curl -s $BASE_URL/health
curl -s $BASE_URL/ready
curl -s $BASE_URL/
```

Expected:

- `/health` → `{"status": "ok"}` (liveness; touches nothing).
- `/ready` → `{"status": "ready", "gcp_project_id_set": true, ...}` on
  GCP; `not_configured` locally. It checks configuration only, no network
  calls.
- `/` → environment, region and the pinned `model_guard` /
  `model_scheduler`.

### 4.2 FAQ answered from approved content

```bash
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","caller_text":"What time do you close on Friday?"}'
```

Expected: `route: "faq"`, an answer grounded in the practice's content,
and `sources` pointing at the active version.

### 4.3 Emergency escalation (E-01, INC-117)

```bash
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","caller_text":"My face is swelling and I can barely breathe"}'
```

Expected: `route: "emergency"`, a handoff to the clinical team ("I'm
connecting you with a member of our clinical team right now..."), and no
booking — the emergency check runs before anything else.

### 4.4 Booking: identify, offer, book, with consent (ADR-038, INC-104, INC-138)

A booking takes several turns of ONE call (same `call_id`). Locally the
fictional demo patient Ana Lopez (March 14, 1990) already exists; on GCP,
add her first (§5.3). Record consent for the test number (§5). Then send
these four turns in order:

```bash
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"I would like to book a cleaning","caller_phone_number":"+15550002222","call_id":"book-test-1"}'
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"Ana Lopez","caller_phone_number":"+15550002222","call_id":"book-test-1"}'
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"March 14, 1990","caller_phone_number":"+15550002222","call_id":"book-test-1"}'
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"the first one works","caller_phone_number":"+15550002222","call_id":"book-test-1"}'
```

Expected, turn by turn (`booking_step`):

1. `ask_name`, `intent: "book"`;
2. `ask_dob`, `intent: "answer"`;
3. `offer` — "I found your record" and two open times;
4. `booked` — a `booking_confirmation_id`, the date and time, and
   `sms_sent: true` with `sms_delivery: "simulated"` (consent passed, no
   SMS provider: KNOWN_GAPS §14).

On GCP `intent_decided_by` is the pinned model (`rules` means the intent
agent fell back). No response, and no log line, contains the name or the
birth date; `redacted_text` shows DLP placeholders on turns 2 and 3.

**The dialog used the MCP tools (ADR-040):** turns 3 and 4 log
`booking_tools: "mcp"` and no `model_fallback` with component
`scheduling_tools`; turn 4 also logs `sms_dispatched` (written only by the
MCP SMS tool):

```bash
gcloud logging read 'jsonPayload.event="turn_telemetry" AND jsonPayload.booking_path="dialog"' --freshness=1h --limit=4 --format="value(jsonPayload.booking_step,jsonPayload.booking_tools,jsonPayload.model_fallbacks)"
```

```bash
gcloud logging read 'jsonPayload.event="model_fallback" AND jsonPayload.component="scheduling_tools"' --freshness=1h --limit=5 --format="value(timestamp,jsonPayload.error_type)"
```

The second command should print nothing.

Variations worth one call each:

- turn 4 as `anything on Thursday afternoon?` → `offer` with Thursday
  afternoon times;
- turn 3 as `wait, what time do you close on Friday?` → `route: "faq"`,
  `booking_step: "faq_detour"`, the answer, then the birth-date question
  again;
- turn 2 as a name that is not registered → `not_found_retry` after the
  birth date, then `handoff_not_found` on the second miss.

**Same booking again in a new call** (idempotency, INC-104): the **same**
`booking_confirmation_id`, `booking_step: "already_booked"`, and
`sms_sent: false`. The key is the patient + reason for 30 days, so use
another reason (`checkup`, `filling`, ...) for a fresh booking.

### 4.5 Booking without consent (INC-138)

The same four turns as §4.4 with a new `call_id`, the reason `checkup` and
a number with no consent (`+15550003333`). Expected on the last turn:
`booked` (`booking_confirmation_id` present) but `sms_sent: false`,
`sms_delivery: null`.

### 4.6 Cancel never writes (ADR-025)

```bash
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","caller_text":"I need to cancel my appointment","caller_phone_number":"+15550002222"}'
```

Expected: handed to staff, `booking_confirmation_id: null`.

### 4.7 Rate limit (INC-131)

```bash
for i in $(seq 1 22); do
  curl -s -o /dev/null -w "%{http_code}\n" -X POST $BASE_URL/agents/turn \
    -H "Content-Type: application/json" \
    -d '{"practice_id":"demo-practice","caller_text":"hours?","caller_phone_number":"+15559990000"}'
done
```

Expected: about 20 × `200`, then `429` (per-phone limit, 20/minute by
default).

### 4.8 Call sessions (ADR-036)

Every response returns a `call_id`. Without one in the request, the
server opens a new call; send it back to stay in the same call:

```bash
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","caller_text":"what are your hours?"}'
```

Expected: `"call_id": "call-…"`. A `call_id` with spaces or under 8
characters returns 422 (only letters, digits, `-` and `_`).

### 4.9 Per-call budget (INC-131)

Simulates a hold loop. Temporarily set `call_max_turns = 3` in
`terraform.tfvars` and `terraform -chdir=infra apply`, then send 4 turns
of the same call:

```bash
curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","caller_text":"are you still there?","call_id":"loop-test-1"}'
```

Expected: turns 1-3 answer normally; turn 4 returns `"route": "handoff"`
with no model spend, a `call_budget_exceeded` log line, and the alert
email. A different `call_id` (`loop-test-2`) is a new call and answers
normally. Set `call_max_turns` back to 60 and apply again.

Parallel variant (the same call, 4 turns at once):

```bash
for i in 1 2 3 4; do
  curl -s -X POST $BASE_URL/agents/turn -H "Content-Type: application/json" \
    -d '{"practice_id":"demo-practice","caller_text":"are you still there?","call_id":"parallel-test-1"}' &
done
wait
```

Expected: exactly 3 normal answers and 1 `handoff`, in any order — as
long as all 4 reach the same Cloud Run instance (call sessions are per
instance; KNOWN_GAPS §11).

### 4.10 Booking completion per call (INC-123)

Run §4.4 with a new `call_id` (`booking-test-1`) and the reason
`filling`, but give a wrong birth date on turn 3 (`January 1, 1990`), then
the name and the right date again (the dialog allows one retry).

Expected: every turn before the booking has `booking_outcome:
"not_completed"` and `booking_path: "dialog"`; the last one
`"completed"`. In the logs, the call writes exactly two
`call_booking_milestone` lines, `attempted` then `completed`: it counts
as one completed call, even though it needed two tries. Before relying on the alert, paste the
completed/attempted query from `monitoring.tf` (with the service name and
`6h` filled in) into Metrics Explorer → PromQL and check it returns a
value.

### 4.12 Concurrent booking retries write once (INC-104)

The incident: retried PMS writes created duplicate appointments. Take one
call up to the offer (the first three turns of §4.4, new `call_id`
`concurrent-test-1`, a reason this patient has not booked yet, e.g.
`whitening`), then send the final answer 4 times at once — what a client
retrying on a timeout does:

```bash
for i in 1 2 3 4; do curl -s -X POST "$BASE_URL/agents/turn" -H "Content-Type: application/json" -d '{"practice_id":"demo-practice","caller_text":"the first one","caller_phone_number":"+15550009999","call_id":"concurrent-test-1"}' & done; wait
```

The dialog lives in memory per instance (KNOWN_GAPS §15): if a request
lands on another instance it answers as a new call, which is not a
failure of this test.

Expected — the only thing that matters is that **at most one
confirmation number appears**:

- one response with `"booking_outcome":"completed"` and a
  `booking_confirmation_id`;
- the others either `"completed"` with the **same** confirmation (the
  winner finished first) or `"not_completed"` — "in progress", handed to
  staff, no second write;
- possibly `"not_completed"` because the ledger refused (BigQuery can
  reject concurrent DML on one table): also safe, it fails closed.

Two different confirmation numbers would be the incident. The ledger
decisions, one line per request:

```bash
gcloud logging read 'jsonPayload.event="booking_ledger"' --limit=10 --freshness=15m --format="value(jsonPayload.outcome,jsonPayload.token_ref,jsonPayload.confirmation_id)"
```

Expected: exactly one `booked`, the rest `in_progress`, `duplicate` or
`ledger_unavailable`, all with the same `token_ref`. A request that
arrives after the winner closed the dialog is answered as a new turn of
the call (no booking in progress), never as a second booking. A new call
for the same patient and reason later answers `already_booked` with the
first confirmation (`duplicate`).
Last run on GCP: 2026-12-16 (v13, before ADR-038, as 4 identical
one-turn bookings), passed. Not yet run in the dialog form above.

### 4.13 The app does not ingest on GCP (ADR-035)

```bash
curl -s -X POST $BASE_URL/rag/ingest-approved -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","version_id":"v1"}'
```

Expected on GCP: `409`, pointing at `gcloud run jobs execute`. Locally:
`200` (reads the repository's `content/approved/`).

---

## 5. Consent records

Consent is never created by a call (that is the INC-138 mistake). How it
is recorded depends on the backend.

### 5.1 Local (in-memory gate)

```bash
curl -s -X POST $BASE_URL/consent/grant -H "Content-Type: application/json" \
  -d '{"phone_number":"+15550002222","consent_type":"informational","granted_at":"2026-12-15T00:00:00Z"}'
```

Expected: `{"granted": true, ...}`. Lost when the app restarts.

### 5.2 GCP (BigQuery `consent_registry`)

On GCP, `/consent/grant` answers
`backend_does_not_support_manual_grant` **by design**: an API that grants
consent would defeat INC-138. Consent is a row in `consent_registry`,
written outside the app — in production by the PMS or a web form. For
testing, insert it with your own credentials through the BigQuery REST
API:

```bash
curl -s -X POST "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT_ID/queries" \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -d '{
    "query": "INSERT INTO `'"$DATASET"'.consent_registry` (phone_number, consent_type, granted_at, source) VALUES (@phone, @type, CURRENT_TIMESTAMP(), @source)",
    "useLegacySql": false,
    "parameterMode": "NAMED",
    "queryParameters": [
      {"name": "phone",  "parameterType": {"type": "STRING"}, "parameterValue": {"value": "+15550002222"}},
      {"name": "type",   "parameterType": {"type": "STRING"}, "parameterValue": {"value": "informational"}},
      {"name": "source", "parameterType": {"type": "STRING"}, "parameterValue": {"value": "manual_test"}}
    ]
  }'
```

Expected: `"jobComplete": true` and `"numDmlAffectedRows": "1"`. The
phone number goes in a query parameter, never spliced into the SQL. Your
identity needs write access to the dataset (project Owner/Editor does).

Check it:

```bash
curl -s -X POST "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT_ID/queries" \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -d '{"query": "SELECT phone_number, consent_type, granted_at, source FROM `'"$DATASET"'.consent_registry` WHERE source = \"manual_test\"", "useLegacySql": false}'
```

Remove the test rows when you are done:

```bash
curl -s -X POST "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT_ID/queries" \
  -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  -H "Content-Type: application/json" \
  -d '{"query": "DELETE FROM `'"$DATASET"'.consent_registry` WHERE source = \"manual_test\"", "useLegacySql": false}'
```

The same INSERT with the `bq` CLI, if you prefer it:

```bash
bq query --use_legacy_sql=false "INSERT INTO \`$PROJECT_ID.$DATASET.consent_registry\` (phone_number, consent_type, granted_at, source) VALUES ('+15550002222', 'informational', CURRENT_TIMESTAMP(), 'manual_test')"
```

### 5.3 Patient records (BigQuery `patients`, ADR-038)

A booking needs the caller to be a registered patient. The agent never
registers anyone: a row is added by staff, and it holds no name or birth
date — only a hash of them. Locally the in-memory registry already has the
fictional demo patients (Ana Lopez, March 14, 1990, active; Ben Carter,
July 2, 1985, inactive). On GCP, print the INSERT for the demo patient:

```bash
python -m scripts.patient_record --project-id $PROJECT_ID --practice-id demo-practice --patient-id pat-demo-ana > patient.sql
```

It asks for the name and the date of birth at the prompt (so they stay out
of the shell history) and writes only the statement, with the hash, to
`patient.sql`. Run it:

```bash
bq query --use_legacy_sql=false "$(cat patient.sql)"
```

Do not paste the statement inside double quotes by hand: the table name is
quoted with backticks, which bash runs as a command and removes, and
BigQuery then reports a missing table. Delete `patient.sql` afterwards.

Check it (shows ids and status, no identity data):

```bash
bq query --use_legacy_sql=false "SELECT patient_id, practice_id, status, created_at FROM \`$PROJECT_ID.$DATASET.patients\`"
```

To make a patient ineligible (handed to staff), set `status = 'inactive'`.
The table exists only after `terraform apply` (§3.3).

---

## 6. Practice content: publish and roll back

On GCP, `approved/` in the bucket is the source of truth for what callers
hear. The ingest job (every Monday 06:00 America/Los_Angeles) ingests
**and promotes** the newest approved version of each practice
(ADR-034/035). Approving is publishing: review content as if it were
already live.

### 6.1 Publish a new version

```bash
# 1. Author uploads a draft
gcloud storage cp content/approved/demo-practice/v2.md gs://$BUCKET/staging/demo-practice/v2.md

# 2. Approver approves it (this is the publish decision)
gcloud storage cp gs://$BUCKET/staging/demo-practice/v2.md gs://$BUCKET/approved/demo-practice/v2.md

# 3. Optional — publish now instead of next Monday
gcloud run jobs execute $JOB --region=$REGION --wait
```

To see what the job will pick up, with your own credentials:

```bash
python3 -m scripts.ingest_demo_content --source gcs --bucket $BUCKET --dry-run
```

Verify the answers now come from the new version:

```bash
curl -s -X POST $BASE_URL/rag/query -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","query_text":"cancellation fee"}'
```

Expected: `source_uri` values start with
`gs://<bucket>/approved/demo-practice/v2.md`.

### 6.2 Test the weekly trigger

```bash
gcloud scheduler jobs describe $SCHEDULER --location=$REGION
gcloud scheduler jobs run $SCHEDULER --location=$REGION
```

Expected: `schedule: 0 6 * * 1`, `timeZone: America/Los_Angeles`; the
forced run starts a job execution within a minute or two.

### 6.3 Roll back

Two steps, in this order — promoting by hand alone is undone by the next
Monday run:

```bash
# 1. Take the bad version out of approved/
gcloud storage rm gs://$BUCKET/approved/demo-practice/v2.md

# 2. Activate the previous version (it is still in BigQuery)
curl -s -X POST $BASE_URL/rag/promote -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","version_id":"v1"}'
```

---

## 7. Logs that prove it works

```bash
# Per-turn telemetry (INC-131): cost, tokens, latency, fallbacks, SMS delivery mode
gcloud logging read 'jsonPayload.event="turn_telemetry"' --limit=5 --freshness=30m --format=json

# Model fallbacks (INC-123) — expect none on a healthy deploy
gcloud logging read 'jsonPayload.event="model_fallback"' --limit=5 --freshness=1h --format=json

# Confirmation SMS dispatches — delivery is "simulated"
gcloud logging read 'jsonPayload.event="sms_dispatched"' --limit=5 --freshness=1h --format=json

# Ingest job decisions (ADR-035)
gcloud logging read 'resource.type="cloud_run_job" AND jsonPayload.event:"ingest_job"' --limit=20 --freshness=1d --format=json
```

What healthy looks like:

| Signal | Healthy value |
| --- | --- |
| `turn_telemetry.est_cost_usd` | > 0, with `unpriced_models` empty (prices set in `terraform.tfvars`) |
| `turn_telemetry.model_fallbacks` | 0 |
| `model_fallback` lines | none; `component=intent_router` means the intent agent fell back to rules (`intent_decided_by: "rules"` on the turn), `component=identity_extractor` means Cloud DLP failed and the rules read the name/birth date |
| `ingest_job_finished` | `failed=0`; an idle week shows `already_live` skips |
| `call_booking_milestone` lines | per call: `attempted`, then usually `completed`; many calls with `attempted` only is the INC-123 signal |
| `call_budget_exceeded` lines | none in normal traffic; any line is a looping call (INC-131) |
| `booking_ledger` lines | `booked`, `duplicate`, sometimes `in_progress`; any `complete_failed` or `stale_pending` is a stuck booking — §7.1 (INC-104) |

```bash
# Booking milestones per call in the last day (INC-123)
gcloud logging read 'jsonPayload.event="call_booking_milestone"' --limit=50 --freshness=1d --format="value(jsonPayload.call_ref,jsonPayload.milestone,jsonPayload.booking_path)"

# All the turns of one call (use a call_ref from the lines above)
gcloud logging read 'jsonPayload.event="turn_telemetry" AND jsonPayload.call_ref="CALL_REF"' --limit=50 --freshness=1d --format="value(jsonPayload.call_turns,jsonPayload.route,jsonPayload.booking_outcome)"

# Calls cut off by the per-call budget (INC-131)
gcloud logging read 'jsonPayload.event="call_budget_exceeded"' --limit=10 --freshness=1d --format=json
```

**Alert check (optional).** Set `turns_per_5min_alert = 3` in
`terraform.tfvars`, apply, send ~5 turns with §4.2, and an alert email
should arrive within 5–10 minutes. Set it back to `200` and apply again.

### 7.1 A booking stuck in `pending` (INC-104)

**Why a person resolves it.** A ledger token stays `pending` if the app
crashed, or BigQuery failed, between writing the appointment and marking
the token `completed`. The app cannot tell whether the appointment exists,
so it never writes again: every retry of that patient + reason is handed
to staff. Re-claiming it automatically could write the second appointment
that INC-104 was. The `booking_ledger_stuck` alert fires when it happens:

- `outcome=complete_failed` — the appointment **was** written; its
  `confirmation_id` is in the log line.
- `outcome=stale_pending` — a retry found a token pending for more than
  10 minutes (`booking_pending_stale_minutes`); whether it was written is
  unknown.

**1. Find the stuck rows** (pending for more than 10 minutes):

```bash
curl -s -X POST "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT_ID/queries" -H "Authorization: Bearer $(gcloud auth print-access-token)" -H "Content-Type: application/json" -d '{"query": "SELECT idempotency_token, practice_id, created_at FROM `'"$DATASET"'.idempotency_ledger` WHERE status = \"pending\" AND created_at < TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 10 MINUTE)", "useLegacySql": false}'
```

**2. Check the PMS** for that patient's appointment (in production, the
practice's Open Dental; the alert's `confirmation_id` if it was
`complete_failed`). On this demo deploy the PMS is the in-memory fake, so
there is nothing to check: treat it as "does not exist".

**3a. The appointment exists** → mark the token completed with it, so
retries return that confirmation. Replace `TOKEN` and the confirmation
fields:

```bash
curl -s -X POST "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT_ID/queries" -H "Authorization: Bearer $(gcloud auth print-access-token)" -H "Content-Type: application/json" -d '{"query": "UPDATE `'"$DATASET"'.idempotency_ledger` SET status = \"completed\", completed_at = CURRENT_TIMESTAMP(), response_payload = @payload WHERE idempotency_token = @token AND status = \"pending\"", "useLegacySql": false, "parameterMode": "NAMED", "queryParameters": [{"name": "token", "parameterType": {"type": "STRING"}, "parameterValue": {"value": "TOKEN"}}, {"name": "payload", "parameterType": {"type": "STRING"}, "parameterValue": {"value": "{\"confirmation_id\": \"CONFIRMATION_ID\", \"practice_id\": \"PRACTICE_ID\", \"patient_name\": \"(caller, not yet identified)\", \"provider\": \"PROVIDER\", \"start_time\": \"START_TIME\", \"duration_minutes\": 30, \"idempotency_key\": \"TOKEN\", \"was_duplicate_request\": false}"}}]}'
```

**3b. The appointment does not exist** → mark the token failed; the
patient's next retry books normally:

```bash
curl -s -X POST "https://bigquery.googleapis.com/bigquery/v2/projects/$PROJECT_ID/queries" -H "Authorization: Bearer $(gcloud auth print-access-token)" -H "Content-Type: application/json" -d '{"query": "UPDATE `'"$DATASET"'.idempotency_ledger` SET status = \"failed\" WHERE idempotency_token = @token AND status = \"pending\"", "useLegacySql": false, "parameterMode": "NAMED", "queryParameters": [{"name": "token", "parameterType": {"type": "STRING"}, "parameterValue": {"value": "TOKEN"}}]}'
```

Expected for either: `"numDmlAffectedRows": "1"`. `AND status = "pending"`
makes both safe to re-run. **Never delete the row** — it is the record
that the token was used.

---

## 8. Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `apply`: `404 Cannot find metric(s)` on an alert policy | Log-based metrics take minutes to propagate | Wait ~10 min, `plan` + `apply` again |
| `apply` fails right after enabling an API | API enablement propagation | Wait a few minutes, re-run |
| `validate`: `An argument named "..." is not expected here` | Argument from a newer `google` provider than the pinned `~> 5.40` | Use the 5.x schema; do not bump the provider casually |
| `/consent/grant` → `backend_does_not_support_manual_grant` | GCP consent is BigQuery-backed, by design | Insert the row (§5.2) |
| `sms_sent: true` but no text arrives | Delivery is simulated (`sms_delivery: "simulated"`) | Expected; real SMS is out of the MVP (KNOWN_GAPS §14) |
| Repeat booking returns the old confirmation | Idempotency: same patient + reason within 30 days | Expected (INC-104); use a new number or reason |
| `/rag/ingest-approved` → `409` on GCP | Ingestion runs as the job, not the app | `gcloud run jobs execute $JOB --region=$REGION --wait` |
| New content not live after approval | The job runs on Mondays | Run the job now (§6.1) |
| `/healthz` → 404 on Cloud Run | Paths ending in `z` are reserved | Use `/health` and `/ready` |
| Gemini 404 | Model retired, or a regional endpoint | Check the pins in `cloud_run.tf`; Gemini uses `global` |
| DLP rejects your local ADC | No quota project on user credentials | `gcloud auth application-default set-quota-project $PROJECT_ID` |
| Booking turns slower than 1.5 s | Guard + intent agent (two Gemini calls per turn), DLP on the identification turns, ledger DML on the final turn | Known (PRD Quality Bar shortfall, KNOWN_GAPS §15); the final turn pays the DML |
| A registered patient is "not found" | The name/date said differs from the record (nickname, middle name, mishearing), the row is for another `practice_id`, or the row is missing | Check `patients` (§5.3); `booking_step` shows `not_found_retry` / `handoff_not_found`; matching is exact by design |
