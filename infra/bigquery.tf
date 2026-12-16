# Blueprint Layer 2 (Vector Search) and Layer 3 (idempotency).
# The vector index (CREATE VECTOR INDEX) is created via SQL from
# vector_index_ddl() in src/rag/practice_brain.py — Terraform only guarantees
# that the dataset and the tables with the right schema exist first.

resource "google_bigquery_dataset" "practice_brain" {
  dataset_id  = "practice_brain"
  project     = var.project_id
  location    = var.region
  description = "AI Front Desk operational and vector data: embeddings, appointments, idempotency, consent and telemetry."

  labels = var.labels

  depends_on = [google_project_service.required]
}

# practice_brain_embeddings: approved knowledge chunks + embedding vector.
# Mandatory filter on every query: practice_id + is_active = TRUE (Layer 2).
resource "google_bigquery_table" "practice_brain_embeddings" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  table_id   = "practice_brain_embeddings"
  project    = var.project_id

  deletion_protection = var.environment == "prod"

  schema = jsonencode([
    { name = "chunk_id", type = "STRING", mode = "REQUIRED" },
    { name = "practice_id", type = "STRING", mode = "REQUIRED" },
    { name = "version_id", type = "STRING", mode = "REQUIRED" }, # "v1", "v2"... — must match PracticeBrainRow.version_id (str)
    { name = "is_active", type = "BOOLEAN", mode = "REQUIRED" },
    { name = "source_uri", type = "STRING", mode = "REQUIRED" }, # gs://.../approved/...
    { name = "chunk_text", type = "STRING", mode = "REQUIRED" },
    { name = "chunk_index", type = "INTEGER", mode = "REQUIRED" },
    { name = "token_count", type = "INTEGER", mode = "REQUIRED" },
    { name = "embedding", type = "FLOAT64", mode = "REPEATED" }, # text-embedding-005 vector
    { name = "embedding_model", type = "STRING", mode = "REQUIRED" },
    { name = "created_at", type = "TIMESTAMP", mode = "REQUIRED" },
  ])

  labels = var.labels
}

# pms_appointments: planned local mirror of appointments booked in the PMS.
# NOT WRITTEN BY ANY CODE YET: the appointment lives in the PMS (FakeBookingWriter,
# in memory, on GCP); BigQuery keeps only the idempotency_ledger row with the
# confirmation. KNOWN_GAPS §2.
resource "google_bigquery_table" "pms_appointments" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  table_id   = "pms_appointments"
  project    = var.project_id

  deletion_protection = var.environment == "prod"

  schema = jsonencode([
    { name = "appointment_id", type = "STRING", mode = "REQUIRED" },
    { name = "practice_id", type = "STRING", mode = "REQUIRED" },
    { name = "patient_ref", type = "STRING", mode = "REQUIRED" }, # pseudonymized reference, never raw PII
    { name = "provider_id", type = "STRING", mode = "REQUIRED" },
    { name = "slot_start", type = "TIMESTAMP", mode = "REQUIRED" },
    { name = "slot_end", type = "TIMESTAMP", mode = "REQUIRED" },
    { name = "status", type = "STRING", mode = "REQUIRED" }, # booked | cancelled | completed
    { name = "idempotency_token", type = "STRING", mode = "REQUIRED" },
    { name = "created_at", type = "TIMESTAMP", mode = "REQUIRED" },
  ])

  labels = var.labels
}

# idempotency_ledger: prevents duplicate appointments on network retries (post-INC-104).
resource "google_bigquery_table" "idempotency_ledger" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  table_id   = "idempotency_ledger"
  project    = var.project_id

  deletion_protection = var.environment == "prod"

  schema = jsonencode([
    { name = "idempotency_token", type = "STRING", mode = "REQUIRED" },
    { name = "practice_id", type = "STRING", mode = "REQUIRED" },
    { name = "tool_name", type = "STRING", mode = "REQUIRED" },
    { name = "request_hash", type = "STRING", mode = "REQUIRED" }, # payload hash, to detect improper token reuse
    { name = "response_payload", type = "STRING", mode = "NULLABLE" },
    { name = "status", type = "STRING", mode = "REQUIRED" }, # pending | completed | failed
    { name = "created_at", type = "TIMESTAMP", mode = "REQUIRED" },
    { name = "completed_at", type = "TIMESTAMP", mode = "NULLABLE" },
    # Random id written by the MERGE that claims the token; the read-back
    # compares it to decide which concurrent request won (src/booking/idempotency.py).
    # Appended last and NULLABLE so adding it is an in-place schema update.
    { name = "claim_id", type = "STRING", mode = "NULLABLE" },
  ])

  labels = var.labels
}

# patients: the registry the booking dialog checks before booking (ADR-038).
# Minimum necessary: no name, no birth date, no phone. identity_hash =
# sha256(practice_id|first|last|date_of_birth), names normalized
# (src/booking/patients.py: identity_hash). The app only reads it (SELECT
# by practice_id + identity_hash); rows are added by staff with
# scripts/patient_record.py. New callers are never registered by the agent.
resource "google_bigquery_table" "patients" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  table_id   = "patients"
  project    = var.project_id

  deletion_protection = var.environment == "prod"

  clustering = ["practice_id", "identity_hash"]

  schema = jsonencode([
    { name = "patient_id", type = "STRING", mode = "REQUIRED" },
    { name = "practice_id", type = "STRING", mode = "REQUIRED" },
    { name = "identity_hash", type = "STRING", mode = "REQUIRED" },
    { name = "status", type = "STRING", mode = "REQUIRED" }, # active | inactive
    { name = "created_at", type = "TIMESTAMP", mode = "REQUIRED" },
  ])

  labels = var.labels
}

# turn_telemetry: planned BigQuery sink for per-turn latency, tokens and cost (Layer 4).
# NOT WRITTEN BY ANY CODE YET: turn_telemetry is a structured log line, read by the
# log-based metrics in monitoring.tf and by scripts/success_metrics.py. KNOWN_GAPS §11.
resource "google_bigquery_table" "turn_telemetry" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  table_id   = "turn_telemetry"
  project    = var.project_id

  deletion_protection = var.environment == "prod"

  time_partitioning {
    type  = "DAY"
    field = "turn_timestamp"
  }

  schema = jsonencode([
    { name = "turn_id", type = "STRING", mode = "REQUIRED" },
    { name = "session_id", type = "STRING", mode = "REQUIRED" },
    { name = "practice_id", type = "STRING", mode = "REQUIRED" },
    { name = "turn_timestamp", type = "TIMESTAMP", mode = "REQUIRED" },
    { name = "latency_guard_ms", type = "INTEGER", mode = "NULLABLE" },
    { name = "latency_rag_ms", type = "INTEGER", mode = "NULLABLE" },
    { name = "latency_llm_ms", type = "INTEGER", mode = "NULLABLE" },
    { name = "latency_mcp_ms", type = "INTEGER", mode = "NULLABLE" },
    { name = "latency_total_ms", type = "INTEGER", mode = "REQUIRED" },
    { name = "model_used", type = "STRING", mode = "REQUIRED" }, # pinned model ID, e.g. gemini-3.8-flash
    { name = "input_tokens", type = "INTEGER", mode = "NULLABLE" },
    { name = "output_tokens", type = "INTEGER", mode = "NULLABLE" },
    { name = "cost_usd", type = "FLOAT64", mode = "NULLABLE" },
    { name = "route", type = "STRING", mode = "REQUIRED" }, # faq | complex_flow | escalation
    { name = "prompt_injection_flagged", type = "BOOLEAN", mode = "NULLABLE" },
    { name = "error", type = "STRING", mode = "NULLABLE" },
  ])

  labels = var.labels
}

# consent_registry: EXPLICIT outbound SMS/call consent per phone number
# (post-INC-138). Queried by BigQueryConsentGate (src/booking/consent.py)
# before any send. An inbound call NEVER creates a record here: inbound
# consent is not outbound consent.
resource "google_bigquery_table" "consent_registry" {
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id
  table_id   = "consent_registry"
  project    = var.project_id

  deletion_protection = var.environment == "prod"

  schema = jsonencode([
    { name = "phone_number", type = "STRING", mode = "REQUIRED" }, # E.164, e.g. +15551234567
    { name = "consent_type", type = "STRING", mode = "REQUIRED" }, # informational | marketing
    { name = "granted_at", type = "TIMESTAMP", mode = "REQUIRED" },
    { name = "source", type = "STRING", mode = "REQUIRED" }, # where it came from: pms | web_form | ...
  ])

  labels = var.labels
}
