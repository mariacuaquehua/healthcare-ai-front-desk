# Infra (Terraform)

Provisions the blueprint's base infrastructure: GCP APIs, a GCS bucket
(`staging/` / `approved/`), the BigQuery dataset and tables
(`practice_brain_embeddings`, `pms_appointments`, `idempotency_ledger`,
`consent_registry`, `turn_telemetry`), two least-privilege service accounts,
Secret Manager secret containers, the Cloud DLP templates for PII/PHI redaction
(`dlp.tf`, ADR-008), the Cloud Run service, the weekly Practice Brain ingest
job and its Cloud Scheduler trigger (`ingest_job.tf`, ADR-035), and the
INC-131 log-based metrics and alert policies (`monitoring.tf`).

This file covers the **one-time setup** and deploy lessons. For every
release afterwards — build, `validate` / `plan` / `apply`, deploy, and the
smoke tests — follow [`docs/RUNBOOK.md`](../docs/RUNBOOK.md).

## Cloud DLP cost (`dlp.tf`)

The templates themselves (`google_data_loss_prevention_inspect_template` /
`_deidentify_template`) cost nothing to exist — cost only appears when the app
makes a real `inspect`/`deidentify` call (first GB of inspected content per
month: free; after that, $3/GB). Before `src/guards/redaction.py` uses the real
backend (`CloudDLPRedactor`) instead of the fake filter (`FakeRedactor`), set up
a budget alert (Billing → Budgets & alerts) and, if you want a hard cap, a daily
quota under APIs & Services → Quotas for `dlp.googleapis.com`.

Not included: the BigQuery vector index (`CREATE VECTOR INDEX`, created via SQL
from `src/rag/`) or the application code.

## Prerequisites

- Terraform >= 1.7
- `gcloud` authenticated against the project (`gcloud auth application-default login`)
- A GCP project with billing enabled (a **paid** billing account — Gemini usage
  is not covered by Free Trial credits)
- Permissions to enable APIs and create IAM bindings in that project (usually
  `roles/owner`, or `roles/editor` + `roles/resourcemanager.projectIamAdmin`)

## Usage

Commands below run from the repository root.

**1. Configure.**

```bash
cp infra/terraform.tfvars.example infra/terraform.tfvars
# edit: project_id, alert_notification_email, model_prices_usd_per_mtok, container_image
```

**2. Build the first image.** The Cloud Run service and the ingest job both
need an image that already exists, so build it **before** the first
`apply` and set it as `container_image` in `terraform.tfvars`:

```bash
gcloud artifacts repositories create healthcare-ai \
  --repository-format=docker --location=<REGION>
gcloud builds submit --tag <REGION>-docker.pkg.dev/<PROJECT_ID>/healthcare-ai/app:<TAG> .
```

**3. Validate and apply.**

```bash
terraform -chdir=infra init
terraform -chdir=infra fmt -recursive
terraform -chdir=infra validate
terraform -chdir=infra plan -out=tfplan
terraform -chdir=infra apply tfplan
```

The alert policies in `monitoring.tf` can fail on the first `apply` with
`404 Cannot find metric(s)`: the log-based metrics they read were created
seconds earlier and take a few minutes to propagate. Wait ~10 minutes and
run `plan` + `apply` again.

**4. Check it came up** with the smoke tests in
[`docs/RUNBOOK.md` §4](../docs/RUNBOOK.md#4-smoke-tests-curl).

### Why later images are deployed with gcloud

`cloud_run.tf` and `ingest_job.tf` both ignore image changes
(`lifecycle { ignore_changes = [...image] }`), so a later `terraform apply`
never reverts an image deployed by CI/CD. The flip side: changing
`container_image` in `terraform.tfvars` after the first apply has **no
effect** on existing resources. New images go out with gcloud, to the
service **and** the job (they share the image) — RUNBOOK §3.4.
Environment variables, on the other hand, are still managed by Terraform.

## After the apply

Upload the real secret values (Terraform only creates the secret container,
never the value, so it never ends up in state or in git):

```bash
echo -n "YOUR_REAL_VALUE" | gcloud secrets versions add <secret_id> --data-file=-
```

The exact `secret_id`s are in the `secret_ids` output.

The service is private: to reach it from your machine, open an authenticated
tunnel with `gcloud run services proxy healthcare-ai-front-desk-dev
--region=<REGION> --port=8080` and use `http://localhost:8080`.

Set `model_prices_usd_per_mtok` with real prices, or `turn_telemetry`
reports the models as `unpriced_models` and the cost alert never fires.

## Deployment notes (lessons from the first real deploy)

- **ADC quota project.** Cloud DLP rejects user ADC credentials without a quota
  project: `gcloud auth application-default set-quota-project <PROJECT_ID>`.
- **Gemini is served from `global`, not from the region.** Current Gemini models
  return 404 on regional endpoints such as `us-central1`. `GEMINI_LOCATION` /
  `GOOGLE_CLOUD_LOCATION` are set to `global`, while BigQuery, DLP, Cloud Run and
  `text-embedding-005` stay regional.
- **Pinned models retire.** The Gemini 2.5 family was retired on Vertex AI in
  October 2026 — it still shows up in Model Garden but returns 404. Track the
  retirement date of every pin in `cloud_run.tf` against
  <https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/model-versions>.
- **Paths ending in `z` are reserved by Cloud Run.** `/healthz` returned 404
  from outside the container (only the startup probe, which hits the container
  directly, could reach it). The health endpoints are now `/health` and
  `/ready`; `/healthz` and `/readyz` remain as hidden aliases so an image can
  roll out before the probe path changes. Avoid any route ending in `z`.
- **BigQuery streaming vs. `UPDATE`.** Rows written with streaming inserts sit in
  a streaming buffer for up to ~90 minutes and cannot be updated, which breaks
  version promotion. The app writes with load jobs instead.
- **Provider version.** `versions.tf` pins `google ~> 5.40`. Arguments from
  provider 6.x (e.g. `deletion_protection` on `google_cloud_run_v2_job`) fail
  `validate` with "An argument named ... is not expected here".
- **Consent on GCP is not an API call.** `/consent/grant` only works with the
  in-memory gate; on GCP consent is a row in `consent_registry` (RUNBOOK §5.2).
- **The confirmation SMS is simulated.** `sms_sent: true` with
  `sms_delivery: "simulated"` means consent passed, not that a text arrived
  (KNOWN_GAPS §14).

## Pending for later layers (out of scope here)

- Run `vector_index_ddl()` (`src/rag/practice_brain.py`, Phase 4) against
  `practice_brain_embeddings` once the document catalog has real volume —
  without an index, `VECTOR_SEARCH` falls back to brute force, which is enough
  for portfolio-scale volume
- Manage the Artifact Registry repository in Terraform (today it is created
  once with `gcloud`, see Usage above)
- Remote state backend (`backend "gcs"`, commented out in `versions.tf`)
- An alert on failed ingest job executions (`monitoring.tf` has the turn
  and fallback alerts only — KNOWN_GAPS §13)
- A `time_sleep` between the log-based metrics and the alert policies, so
  the first `apply` does not need a retry (needed for unattended CD)
