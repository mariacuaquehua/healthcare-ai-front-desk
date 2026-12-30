# Blueprint Layer 2: Practice Brain — staging/ -> approved/ approval flow
# (ADR-034/035). Documents land in staging/<practice_id>/v<N>.md; an
# approver copies what passes review to approved/<practice_id>/v<N>.md; the
# weekly ingest job (infra/modules/gcp/ingest_job.tf) reads ONLY approved/ — enforced by
# an IAM condition on this bucket (infra/modules/gcp/iam.tf), not just by code. The app
# service itself has no access to this bucket.

resource "random_id" "bucket_suffix" {
  byte_length = 3
}

resource "google_storage_bucket" "practice_brain" {
  name     = "${var.app_name}-practice-brain-${var.environment}-${random_id.bucket_suffix.hex}"
  project  = var.project_id
  location = var.region

  uniform_bucket_level_access = true
  force_destroy               = var.environment != "prod"

  versioning {
    enabled = true # lets individual "approved" documents be audited/reverted
  }

  lifecycle_rule {
    condition {
      age            = 90
      matches_prefix = ["staging/"]
    }
    action {
      type = "Delete" # staging documents not approved within 90 days are purged
    }
  }

  labels = var.labels

  depends_on = [google_project_service.required]
}

# Logical folders (GCS has no real folders; they are created as "placeholder"
# objects so the structure is visible in the console/CLI right after apply).
resource "google_storage_bucket_object" "staging_placeholder" {
  name    = "staging/.keep"
  bucket  = google_storage_bucket.practice_brain.name
  content = "placeholder"
}

resource "google_storage_bucket_object" "approved_placeholder" {
  name    = "approved/.keep"
  bucket  = google_storage_bucket.practice_brain.name
  content = "placeholder"
}

resource "google_storage_bucket_object" "golden_eval_placeholder" {
  name    = "golden-eval-dataset/.keep"
  bucket  = google_storage_bucket.practice_brain.name
  content = "placeholder"
}
