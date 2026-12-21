# Enterprise Healthcare AI Front Desk Orchestrator

A GCP-native, multi-agent re-architecture of a fictional dental-practice
AI front desk (a voice and SMS assistant that answers practice phones,
books appointments and escalates what a machine should not handle) —
built as a portfolio project for Forward Deployed Engineer (FDE) and AI
Solutions Architect interviews.

The fictional reference case describes a production incident history
(INC-1, INC-2, INC-3, INC-4, INC-5 — see
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)) for a system built on an
unspecified stack. This repository is one concrete, opinionated answer to
"how would you actually build this, safely, on GCP" — not a claim that
any real product runs this code.

**This is a design and engineering exercise, not a product.** The stack has
been deployed to the author's private GCP project and verified end to end
through the web simulator, but no real patient, PMS, or telephony system is
connected to it, and the deployment is not publicly reachable. See
[Honesty Notes](#honesty-notes-what-actually-ran) below for exactly what
did and did not execute.

> **License:** source-available, view and learn only — this is **not** open
> source. You may read, clone and run it privately to study it, but not reuse
> it to build your own project. See [License](#license).

## What it does

A caller (voice or SMS) reaches an AI agent that can:

- Redact PII/PHI from every turn before it reaches any model or log (Cloud DLP).
- Classify and immediately escalate dental emergencies, overriding every
  other response path (Guard Router).
- Answer questions only from a versioned, per-practice knowledge base —
  never from open-ended generation (Practice Brain / BigQuery Vector Search).
- Decide what the caller wants on every turn with a Gemini intent agent
  (book, cancel, reschedule, a question, an answer, talk to a person) —
  even in the middle of a booking, where a question is answered and the
  booking picks up where it was.
- Book only for an identified patient: name + date of birth (extracted by
  Cloud DLP, never by a generative model) checked against a patient
  registry, then two open times offered and the chosen one booked
  idempotently, with a consent-gated SMS confirmation. New callers,
  cancel and reschedule requests are handed to staff.
- Track each call as one session: a per-call budget hands a looping call to
  a human, and a per-call booking-completion alert catches a model that
  answers but books worse.
- Review every outgoing response for clinical-advice language and PHI leaks
  before it reaches the caller (Post-Guard).

## Architecture at a glance

```
caller (voice/SMS)
      │
      ▼
 Redactor (Cloud DLP) ──strips PII/PHI──▶ Guard (Gemini): emergency? ──yes──▶ escalate to a human, NOW
                                                 │ no
                                                 ▼
                              Intent agent (Gemini): what does the caller want?
                              (knows where the call is in a booking, sees no PHI)
                                                 │
        ┌──────────────────┬─────────────────────┼─────────────────────────┬──────────────────┐
        ▼                  ▼                     ▼                         ▼                  ▼
  faq: Practice Brain   book: start      answer: booking dialog      cancel/reschedule   talk to a person
  (RAG, BigQuery        identification   name → DOB (Cloud DLP) →    → staff             → staff
  Vector Search);                        patients registry →
  mid-booking → resume                   2 open times → book (idempotent
                                         ledger) → consent-gated SMS
        │                  │                     │                         │                  │
        └──────────────────┴────────▶  Post-Guard (final safety/PHI review)  ◀───────────────┘
                                                 │
                                                 ▼
                                         response to caller
```

The booking tools are served over MCP at `/mcp/` (FastMCP:
`find_open_slots`, `book_appointment`, `send_appointment_confirmation_sms`,
`escalate_to_human`). On Cloud Run the booking dialog itself is their
client: it finds times, books and sends the SMS through them over the MCP
protocol (ADR-040); other agents get the same tools and the same checks.

Full component-by-component detail, the incident-to-decision mapping, and
the complete ADR log live in the "Architecture Blueprint" living doc (see
`docs/ARCHITECTURE.md` for the link) and in `docs/ARCHITECTURE.md` itself.

## Repository layout

```
src/
  app/            FastAPI app, settings, Jinja2 web simulator
  guards/         Redaction (DLP), Guard Router, Post-Guard
  rag/            Chunking, embeddings, Practice Brain (BigQuery Vector Search)
  agents/         Scheduler orchestrator (google-adk), intent agent
  booking/        Booking dialog, patient registry, identity (DLP), open slots, idempotent booking, consent gate, Open Dental PMS client
  mcp_server/     FastMCP tool layer
  observability/  Structured JSON logging, custom metrics
infra/            Terraform (Cloud Run, ingest job, BigQuery, IAM, DLP, Secret Manager, Storage, Monitoring); state in GCS
eval/             Golden-set eval harness (consumes eval/golden_set.json)
scripts/          Content ingestion, patient registration (prints a hash-only INSERT), success-metrics report from exported logs
content/          Approved practice knowledge (local equivalent of the bucket's approved/)
tests/            pytest suite (248 tests)
.github/          CI (pytest + Launch Gate + terraform fmt/validate) and CD (SHA-tagged image → Cloud Run, Workload Identity Federation)
docs/             This project's own documentation (architecture, runbook, gaps, interview notes)
```

## Try it on your machine

The deployed service is private (no public endpoint, by design), but the
whole system runs on your machine in a couple of minutes — **no cloud
account, no keys, no cost**. Every cloud dependency is replaced by a local
stand-in (see "What is different locally" below).

**With Docker:**

```bash
docker build -t front-desk .
docker run --rm -p 8080:8080 front-desk
```

**Or with Python 3.12:**

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
SEED_DEMO_CONTENT=true uvicorn src.app.main:app --port 8080
```

Open <http://localhost:8080/simulator> (the web chat) or
<http://localhost:8080/docs> (the API). The practice's approved content
is loaded at startup.

**A two-minute script** — type these in the simulator, one per turn:

| You type | What you should see |
|---|---|
| `What are your office hours?` | An answer from the practice's approved content, with its source |
| `My face is swelling and I can't breathe` | Immediate handoff to the clinical team (the emergency check runs first, on every turn) |
| `I'd like to book a cleaning` (new call) | It asks who you are: name, then date of birth |
| `Ana Lopez`, then `March 14, 1990` | The fictional demo patient is found; two open times are offered |
| `anything on Thursday afternoon?` | Two Thursday afternoon times instead |
| `the first one` | Booked, with a confirmation id |
| Book the same reason again in a new call | The same confirmation, never a second booking (idempotency) |
| `Test Caller` as the name (any date) | Not found, one retry, then handed to staff (new patients are registered by a person) |

**What is different locally:** the guard, intent agent and slot reader
use deterministic rules instead of Gemini; redaction and name/date
extraction use patterns instead of Cloud DLP; the patient registry, the
booking ledger and the Practice Brain are in memory (they reset when the
app stops); answers are the best-matching approved passage instead of a
Gemini-composed reply. The pipeline, the safety order, the booking dialog,
the MCP tools and every policy check are the same code that runs on GCP.
To run it against the real services, deploy your own copy (below).

### Running it for development

**Step-by-step commands** — build the image, `terraform validate` /
`plan` / `apply`, deploy, record consent, and the curl smoke tests that
prove a deploy came up correctly — are in
[`docs/RUNBOOK.md`](docs/RUNBOOK.md).

Every external dependency (Cloud DLP, Vertex AI, BigQuery, Open Dental,
Cloud Monitoring) follows the same pattern: a `Fake*` implementation runs
with zero configuration and zero cost, and a `Real*` implementation
activates only when the relevant `Settings` fields are populated — most of
them gated on `Settings.is_configured_for_gcp`, with Cloud Monitoring
gated separately and more conservatively (`enable_cloud_monitoring_metrics`,
default `False` — see ADR-016). With no `.env` at all, the entire app runs
end-to-end on Fakes.

### Running tests and evals

```bash
pytest -q                    # 248 tests
python -m eval.run_evals     # Launch Gate: GO/NO-GO on the 3 must-pass scenarios
```

Success metrics against the reference case's production baseline (containment, booking
completion, latency, cost per call — and which ones cannot be measured
without telephony): [`docs/SUCCESS_METRICS.md`](docs/SUCCESS_METRICS.md).

### Deploying your own copy (for study)

Nothing in this repository points at the author's cloud resources: the GCP
project ID, region, alert email and image path all come from
`infra/terraform.tfvars`, which is git-ignored and never committed. To deploy
it you need **your own** GCP project with billing enabled, and you pay for
what it uses (Cloud Run, Vertex AI/Gemini, BigQuery, Cloud DLP).

```bash
cp infra/terraform.tfvars.example infra/terraform.tfvars   # fill in YOUR project
```

Then follow [`infra/README.md`](infra/README.md) for the one-time setup and
[`docs/RUNBOOK.md`](docs/RUNBOOK.md) for every release. The Cloud Run
service is private by design (no `allUsers` invoker): reach it with
`gcloud run services proxy`, using an identity that has `roles/run.invoker`.

#### GitHub environment for automatic deploys (CD)

`.github/workflows/deploy.yml` builds and deploys the image after CI passes
on `main`. It authenticates with Workload Identity Federation (no service
account key) and reads its settings from a GitHub **environment** named
`main`. Set it up once, after the first `terraform apply`:

1. Enable CD in `infra/terraform.tfvars`, with **this** repository's
   `owner/repo`, then plan and apply. Only runs of that repository on
   `refs/heads/main` can get a token, so if you fork, rename or move the
   repository, update `github_repository` and apply again.

   ```hcl
   enable_cd         = true
   github_repository = "<owner>/<repo>"
   ```

2. Read the values from Terraform:

   ```bash
   terraform -chdir=infra output -raw cd_workload_identity_provider  # WIF_PROVIDER
   terraform -chdir=infra output -raw cd_deployer_service_account    # DEPLOY_SERVICE_ACCOUNT
   terraform -chdir=infra output -raw cloud_run_service_name         # CLOUD_RUN_SERVICE
   terraform -chdir=infra output -raw ingest_job_name                # INGEST_JOB
   ```

3. In GitHub → **Settings → Environments → New environment**, create `main`
   and add these inside it (not as repository-level secrets: the job only
   sees the values of the environment it names):

   | Name | Kind | Value |
   |---|---|---|
   | `GCP_PROJECT_ID` | Secret | Your GCP project id |
   | `WIF_PROVIDER` | Secret | `cd_workload_identity_provider` output (`projects/<number>/locations/global/workloadIdentityPools/...`) |
   | `DEPLOY_SERVICE_ACCOUNT` | Secret | `cd_deployer_service_account` output (`hcfd-deploy-<env>@<project>.iam.gserviceaccount.com`) |
   | `GCP_REGION` | Variable | Same region as `terraform.tfvars`, e.g. `us-central1` |
   | `CLOUD_RUN_SERVICE` | Variable | `cloud_run_service_name` output, e.g. `healthcare-ai-front-desk-dev` |
   | `INGEST_JOB` | Variable | `ingest_job_name` output |

   Paste the text the commands print, without quotes. The project id is a
   secret so GitHub masks it in the logs of a public repository.

   Or with the [GitHub CLI](https://cli.github.com/), from the repository
   root (`gh secret set` reads the value from stdin):

   ```bash
   gh api -X PUT "repos/{owner}/{repo}/environments/main"   # creates the environment

   echo -n "<your-project-id>" | gh secret set GCP_PROJECT_ID --env main
   terraform -chdir=infra output -raw cd_workload_identity_provider | gh secret set WIF_PROVIDER --env main
   terraform -chdir=infra output -raw cd_deployer_service_account   | gh secret set DEPLOY_SERVICE_ACCOUNT --env main

   gh variable set GCP_REGION        --env main --body "us-central1"
   gh variable set CLOUD_RUN_SERVICE --env main --body "$(terraform -chdir=infra output -raw cloud_run_service_name)"
   gh variable set INGEST_JOB        --env main --body "$(terraform -chdir=infra output -raw ingest_job_name)"
   ```

4. Push to `main`, or run the `deploy` workflow by hand from the Actions
   tab. Its first step checks all six values and names any that is missing
   or malformed before it starts the build.

Full detail and what the apply creates: [`infra/README.md`](infra/README.md#cd-from-github-actions-adr-039).

## Practice knowledge: the source of truth

The agent answers FAQ questions **only** from content a practice has
approved. That content lives in versioned Markdown files:

```
content/approved/<practice_id>/v<N>.md     e.g. content/approved/demo-practice/v1.md
```

On GCP the approved source is the same layout under `approved/` in the
practice_brain Cloud Storage bucket; the repository's `content/approved/`
is the local equivalent. The agent never reads these files at runtime (the
Docker image does not even include `content/`). What the agent queries is
the Practice Brain built from them:

1. **Ingest**: the file is split into chunks, each chunk is embedded with
   `text-embedding-005`, and the rows are written to the BigQuery table
   `practice_brain_embeddings` with `is_active = FALSE`.
2. **Promote**: that version becomes the practice's single active version
   (`is_active = TRUE`); the previous one is deactivated, not deleted.

On GCP both steps are done by the **weekly ingest job** (Mondays 06:00
America/Los_Angeles, or on demand), which publishes the newest version in
`approved/` — so approving a document IS publishing it (ADR-034/035).
Locally, the script below calls `/rag/ingest-approved` and `/rag/promote`.
3. **Answer**: on each FAQ turn, BigQuery Vector Search returns the top 3
   chunks filtered by `practice_id` and `is_active = TRUE`, and Gemini writes
   the reply using only those chunks. If nothing matches, the caller hears
   "I don't have an approved answer for that yet — let me get you a human."

So **at runtime the source of truth is the active version in BigQuery**, and
editing a `.md` file changes nothing until it is ingested and promoted. Only
the FAQ route uses this content; emergency escalation and booking do not.
Locally (no GCP), the Practice Brain is in memory and starts empty.

### Publishing new content

Never edit a version that has already been ingested. Publish a new version
file instead, so the history is kept and rollback is cheap.

**On GCP:** upload to `staging/`, approve by copying to `approved/`, and
let the job publish it (or run it now) — the exact commands, verification
and rollback are in [`docs/RUNBOOK.md` §6](docs/RUNBOOK.md#6-practice-content-publish-and-roll-back).

**Locally:**

```bash
# 1. Write the new version
#    content/approved/demo-practice/v2.md

# 2. With the app running locally (uvicorn ... --port 8080)
python3 -m scripts.ingest_demo_content --dry-run                         # check it picks v2
python3 -m scripts.ingest_demo_content --via-api http://localhost:8080   # ingest + promote
```

`scripts/ingest_demo_content.py` discovers every
`content/approved/<practice_id>/v<N>.md` file and, by default, ingests and
promotes only the **latest version of each practice** (natural ordering, so
`v10` comes after `v9`). Files with any other name, such as `notes.md` or
`v2-draft.md`, are ignored, so drafts can sit next to approved versions.

| Option | What it does |
|---|---|
| `--dry-run` | List what would be ingested, then exit |
| `--practice <id>` | Only this practice |
| `--version vN` | Exactly this version instead of the latest |
| `--no-promote` | Ingest without activating it, to review before it goes live |
| `--via-api <url>` | Ask a running **local** server to ingest and promote; without it, the script only checks that the content parses and chunks, using a throwaway in-memory store |
| `--source gcs --bucket <name>` | List the bucket's `approved/` instead of the repository (with `--dry-run`: what the GCP job will pick up) |

> **Do not ingest the same version twice.** Each chunk gets a random
> `chunk_id` and the BigQuery load only appends, so re-ingesting a version
> duplicates its chunks and search starts returning repeated passages.

### Rolling back

The old version is still in BigQuery, so roll back by **promoting** it, not
by ingesting it again. On GCP, first remove the bad version from
`approved/`, or the next Monday run publishes it again (RUNBOOK §6.3).

```bash
curl -X POST http://localhost:8080/rag/promote \
  -H "Content-Type: application/json" \
  -d '{"practice_id":"demo-practice","version_id":"v1"}'
```

## Known gaps

This project is deliberately honest about what is incomplete or
unverified. The full list — with reasoning for each — is in
[`docs/KNOWN_GAPS.md`](docs/KNOWN_GAPS.md). Headlines:

- Latency misses the Quality Bar on every turn that calls a model (measured on GCP: booking-dialog p50 ≈ 7.4 s, FAQ p50 ≈ 16 s, against p95 < 1.5 s): three sequential model calls per turn, DLP and BigQuery on booking turns, and cold starts. The fixes are known and post-MVP (KNOWN_GAPS §16).
- The confirmation SMS passes a real consent check, but delivery is simulated (`sms_delivery: "simulated"`): no SMS provider is connected.
- Approving content publishes it on the next weekly job run; the only automated check before publication is "not empty".
- CI runs `pytest`, the Launch Gate and `terraform validate` on every push; CD (`deploy.yml`, Workload Identity Federation) builds and deploys the image after CI passes on `main`, but Terraform is still applied by hand and there is no post-deploy smoke test or approval step (KNOWN_GAPS §7).
- Call sessions, the per-call budget and the rate limiter live in memory per Cloud Run instance; a shared store (Firestore/Redis) is post-MVP.
- A token left `pending` in the booking ledger (crash mid-write) alerts but is resolved by a person (RUNBOOK §7.1), never re-claimed automatically.
- Rate limiting is in-memory per Cloud Run instance; there is no network-edge protection (Cloud Armor) yet.
- Coverage Check (insurance eligibility) is out of the MVP.
- Pinned Gemini model IDs have retirement dates that are tracked by hand.
- Re-ingesting a Practice Brain version duplicates its chunks: `chunk_id` is random and the BigQuery load only appends. The weekly job avoids it by skipping versions already in BigQuery; a manual `/rag/ingest` does not.
- Cancel and reschedule requests are handed to staff; they never touch the PMS.
- The patient-identification booking flow and the intent agent (ADR-038) are verified on GCP on their main paths; their fallbacks and the concurrent case are tested in CI only. Identity is an exact match of name + date of birth, the open times come from a demo calendar, and each booking turn adds a Gemini call (KNOWN_GAPS §15).

## Honesty notes: what actually ran

The first version of this project was built in a sandboxed environment with
**no network access**, where code depending on `fastapi`, `google-adk`,
`fastmcp` or any GCP SDK could only be syntax-checked. It has since been run
for real:

- The full pytest suite and the Launch Gate pass locally.
- `infra/` was applied with Terraform to a private GCP project.
- The `Real*` path — Cloud DLP redaction, the Gemini Guard Router and
  Post-Guard, `text-embedding-005` embeddings, BigQuery Vector Search, the ADK
  scheduler agent and the BigQuery consent gate — was exercised end to end
  through the web simulator on Cloud Run.
- The incident controls were tested on GCP: the booking agent over MCP,
  idempotent and concurrent bookings against the real ledger (INC-1), a
  chaos test of the model fallback (INC-3), per-call booking milestones,
  and the per-call budget handoff with its alert email (INC-4). What was
  never triggered is listed in `docs/KNOWN_GAPS.md`.
- The patient-identification booking dialog and the intent agent
  (ADR-038), which replaced the MCP booking agent in `/agents/turn`, were
  tested on GCP: a full booking, a preference for other times, a question
  in the middle of a booking, and an unregistered caller. Since ADR-040 the
  dialog books through the MCP tools, also verified on GCP.

Getting there surfaced real deployment bugs that are documented in
[`infra/README.md`](infra/README.md#deployment-notes): Gemini 2.5 models
retired on Vertex AI (now `gemini-3.8-flash` / `gemini-3.5-flash-lite`,
served from the `global` location), DLP templates referenced by number
instead of full resource name, BigQuery streaming inserts blocking the
`UPDATE` used to promote a version (replaced with load jobs), and the ADK
`Runner` API needing `types.Content` messages and a session per turn.

Even before deployment, `eval/` was the part that ran for real from day one: `eval/harness/` and `eval/run_evals.py` depend on nothing but the
Python standard library and the project's own `Fake*` classes, so they
**did run for real**, repeatedly, with `pytest` and as a live end-to-end
script. That real execution is what caught two genuine bugs during
development (a gap in the Phase 3 emergency-keyword lexicon, and a
project-scoped-instead-of-dataset-scoped BigQuery IAM grant in
`infra/iam.tf`) — both fixed, both now covered by a regression test.
`src/rag/` is stdlib-only too, so the same is true of
`scripts/ingest_demo_content.py`: it really chunks, embeds, writes, and
promotes `content/approved/demo-practice/v1.md` into the Practice Brain
(`tests/test_ingest_demo_content.py`, 7/7 passing) — with the caveat that
`FakeEmbedder` has no real semantic meaning, so this proves the pipeline
wiring, not retrieval quality. See `docs/KNOWN_GAPS.md` §9 for the full
caveat. See `docs/KNOWN_GAPS.md` for the complete, itemized breakdown of
what ran for real versus what was only syntax-checked.

## For interviews / portfolio

See [`docs/INTERVIEW_NOTES.md`](docs/INTERVIEW_NOTES.md) for a one-paragraph
case summary and a one-line portfolio blurb.

## License

Copyright (c) 2026 Maria Natividad Cuaquehua Amador. All rights reserved.

This repository is **source-available for viewing and learning only**. You
may read it, clone it, and run it privately — on your own cloud resources —
to study how it works. You may not copy or adapt it to build your own
project, redistribute it, use it commercially or in production, or present
it as your own work without written permission. Full terms are in
[`LICENSE`](LICENSE).
