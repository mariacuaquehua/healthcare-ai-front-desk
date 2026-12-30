# Blueprint Layer 4: least-privilege identity.
# The Cloud Run container runs under this dedicated service account, never
# under the default Compute service account (which has Editor permissions).

locals {
  # GCP account_id: 30 characters max. The full app_name (24) does not fit.
  sa_prefix = "hcfd" # healthcare front desk
}

resource "google_service_account" "app_runtime" {
  project      = var.project_id
  account_id   = "${local.sa_prefix}-run-${var.environment}"
  display_name = "Runtime SA — ${var.app_name} (${var.environment})"
  description  = "Least-privilege identity used by the Cloud Run service. No Editor/Owner role."
}

# Granular permissions — each role maps to a concrete design need, not to a
# broad bundle such as roles/editor.
#
# No BigQuery data role in this list: a project-level one would reach every
# dataset, present or future (ADR-018, eval scenario E-25).
#
# roles/bigquery.jobUser DOES stay at project level: that is not a mistake but
# a limitation of BigQuery's IAM model — the role allows *creating a job*
# (running a query), and BigQuery offers no dataset-scoped version of it.
# jobUser alone grants no data access; actual reads still depend on a data
# role, which the app has only on patient_lookup.
locals {
  app_runtime_roles = [
    "roles/aiplatform.user",               # Call Gemini and text-embedding-005 through Vertex AI
    "roles/bigquery.jobUser",              # Run queries — see note above, not dataset-scopable
    "roles/secretmanager.secretAccessor",  # Read PMS / Jira / ServiceNow credentials at runtime
    "roles/dlp.user",                      # Call Cloud DLP for PII/PHI redaction
    "roles/dlp.inspectTemplatesReader",    # Read the inspect template (infra/modules/gcp/dlp.tf)
    "roles/dlp.deidentifyTemplatesReader", # Read the de-identify template (infra/modules/gcp/dlp.tf)
    "roles/discoveryengine.viewer",        # Search the Practice Brain (Vertex AI Search)
    "roles/modelarmor.user",               # Screen prompts and answers with Model Armor
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter"
  ]
}

resource "google_project_iam_member" "app_runtime_roles" {
  for_each = toset(local.app_runtime_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.app_runtime.email}"
}

# ADR-067: the app has NO role on the datasets that hold tables. It reaches one
# patient, or one phone's consent, through the functions of patient_lookup.tf.
# That also closes what was left of the E-25 gap: it used to hold dataEditor
# over the whole practice_brain dataset.

# ADR-035: the app's service account has NO Cloud Storage role. It used to
# hold a project-level roles/storage.objectViewer, which let the identity
# answering patient calls read every object in every bucket of the project —
# staging/ drafts included — the same class of over-grant E-25 found for
# BigQuery. Practice Brain documents are read by the ingest job under its own
# identity (below, and infra/modules/gcp/ingest_job.tf).

# Separate service account for the ingestion pipeline/CI (fewer runtime
# privileges, but it needs to write embeddings and read staging/approved).
resource "google_service_account" "ingestion_pipeline" {
  project      = var.project_id
  account_id   = "${local.sa_prefix}-ingest-${var.environment}"
  display_name = "Ingestion pipeline SA — ${var.app_name} (${var.environment})"
  description  = "Weekly ingest job (src/rag/ingest_job.py): reads approved/, writes and promotes Practice Brain versions."
}

locals {
  ingestion_roles = [
    "roles/aiplatform.user",
    "roles/bigquery.jobUser",       # see note above — not dataset-scopable
    "roles/discoveryengine.editor", # Write approved chunks to Vertex AI Search
  ]
}

# Firestore: this database only, never every database of the project. The app
# keeps call sessions and checkpoints there; the ingest job records which
# content version is live.
resource "google_project_iam_member" "firestore_user" {
  for_each = {
    app    = google_service_account.app_runtime.email
    ingest = google_service_account.ingestion_pipeline.email
  }

  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${each.value}"

  condition {
    title      = "front-desk-database-only"
    expression = "resource.name == \"${google_firestore_database.sessions.id}\""
  }
}

# ADR-035: the ingest job lists and reads approved/ — nothing else. It used
# to hold a project-level roles/storage.objectAdmin "to move documents from
# staging/ to approved/", but approving is a person's decision made with
# their own credentials, never the job's. So: read-only, on this bucket only,
# and only under approved/ (IAM condition; needs uniform bucket-level access,
# infra/modules/gcp/storage.tf). The condition also allows the LIST call, which GCP
# evaluates against the bucket itself (resource.name == the bucket path) — a
# list returns names only, never a staging/ document's contents.
resource "google_storage_bucket_iam_member" "ingestion_approved_reader" {
  bucket = google_storage_bucket.practice_brain.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.ingestion_pipeline.email}"

  condition {
    title       = "approved-content-only"
    description = "List the bucket and read Practice Brain documents under approved/ only (ADR-035)."
    expression  = "resource.name == \"projects/_/buckets/${google_storage_bucket.practice_brain.name}\" || resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.practice_brain.name}/objects/approved/\")"
  }
}

resource "google_project_iam_member" "ingestion_roles" {
  for_each = toset(local.ingestion_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.ingestion_pipeline.email}"
}

# Same gap closure as app_runtime: dataEditor scoped to the dataset, never to
# the whole project.
resource "google_bigquery_dataset_iam_member" "ingestion_practice_brain_editor" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.ingestion_pipeline.email}"
}
