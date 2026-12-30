# Session memory: the LangGraph checkpointer, the call sessions and the
# callers' message counters (front_desk_agent/utils/providers/gcp_adapter.py).
# Every session document carries `expire_at` (24 hours ahead) and the policies below
# delete it after that. Firestore deletes late, usually within a day, so the
# app also ignores expired documents when it reads.
#
# practice_content_versions, in the same database, has no TTL: it says which
# approved content version is live, and holds no session data.

locals {
  # Collection ids: the constants at the top of gcp_adapter.py.
  firestore_ttl_collections = [
    "front_desk_sessions",
    "front_desk_callers",
    "front_desk_checkpoints",
    "front_desk_checkpoint_writes",
    # Bookings (src/booking/idempotency.py, ADR-061). They live for
    # test_data_ttl_days, not 24 hours; with 0 they carry no expire_at.
    "booking_ledger",
  ]
}

resource "google_firestore_database" "sessions" {
  project     = var.project_id
  name        = "${var.app_name}-${var.environment}"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  delete_protection_state = var.environment == "prod" ? "DELETE_PROTECTION_ENABLED" : "DELETE_PROTECTION_DISABLED"
  deletion_policy         = var.environment == "prod" ? "ABANDON" : "DELETE"

  depends_on = [google_project_service.required]
}

resource "google_firestore_field" "session_ttl" {
  for_each = toset(local.firestore_ttl_collections)

  project    = var.project_id
  database   = google_firestore_database.sessions.name
  collection = each.value
  field      = "expire_at"

  ttl_config {}
  index_config {} # never queried: no index on a steadily growing timestamp
}
