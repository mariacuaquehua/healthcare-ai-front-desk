# API enablement layer (Blueprint Section 5: "GCP API enablement").
# Every API used by design layers 1-4 is enabled here, declaratively.

locals {
  required_apis = [
    "run.googleapis.com",                # Cloud Run (serverless compute)
    "aiplatform.googleapis.com",         # Vertex AI (Gemini, text-embedding-005, Model Garden warm fallback)
    "bigquery.googleapis.com",           # BigQuery (operational tables)
    "bigqueryconnection.googleapis.com", # BigQuery <-> Vertex AI connections for remote embeddings
    "storage.googleapis.com",            # Cloud Storage (staging/approved, Golden Eval Dataset)
    "secretmanager.googleapis.com",      # Secret Manager (PMS, Jira/ServiceNow credentials)
    "dlp.googleapis.com",                # Cloud DLP (PII/PHI redaction: SSN, PAN)
    "iam.googleapis.com",                # Cloud IAM (least-privilege service accounts)
    "iamcredentials.googleapis.com",
    "artifactregistry.googleapis.com", # Docker image registry for Cloud Run
    "cloudbuild.googleapis.com",       # Image builds (GitHub Actions -> Cloud Build or Buildpacks)
    "logging.googleapis.com",          # Cloud Logging (per-turn telemetry)
    "monitoring.googleapis.com",       # Cloud Monitoring (p50/p95 latency, cost per turn, alerts)
    "cloudscheduler.googleapis.com",   # Weekly Practice Brain ingest job trigger (ADR-035)
    "firestore.googleapis.com",        # Call sessions and LangGraph checkpoints, 24h TTL
    "discoveryengine.googleapis.com",  # Vertex AI Search (Practice Brain retrieval)
    "modelarmor.googleapis.com",       # Model Armor (prompt injection screening)
    "cloudresourcemanager.googleapis.com"
  ]
}

resource "google_project_service" "required" {
  for_each = toset(local.required_apis)

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}
