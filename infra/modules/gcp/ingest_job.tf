# ADR-035: the weekly Practice Brain ingest job (src/rag/ingest_job.py).
#
# Cloud Scheduler (every Monday 06:00 America/Los_Angeles by default)
#   -> runs this Cloud Run Job, as the ingestion_pipeline service account
#   -> lists approved/ in the practice_brain bucket, ingests AND promotes
#      the latest approved version of each practice that is newer than what
#      is live (approving is publishing). Rollback: remove the bad version
#      from approved/, then /rag/promote the previous one.
#
# Same container image as the service (the job's code lives in src/), a
# different command and a different identity. On demand:
#   gcloud run jobs execute <app>-ingest-<env> --region <region>
#
# Cost: a run with nothing new is one bucket listing and one small BigQuery
# query, seconds of CPU — inside the free tiers. Vertex AI embeddings are only
# paid when a new version is ingested, capped per run by
# INGEST_MAX_VERSIONS_PER_RUN.

resource "google_cloud_run_v2_job" "ingest" {
  name     = "${var.app_name}-ingest-${var.environment}"
  project  = var.project_id
  location = var.region

  deletion_protection = var.environment == "prod"

  template {
    task_count = 1

    template {
      service_account = google_service_account.ingestion_pipeline.email
      max_retries     = 1
      timeout         = "1800s" # waits until Vertex AI Search has indexed a new version

      containers {
        image   = var.container_image != "" ? var.container_image : "us-docker.pkg.dev/cloudrun/container/job"
        command = ["python", "-m", "src.rag.ingest_job"]

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }

        env {
          name  = "GCP_PROJECT_ID"
          value = var.project_id
        }
        env {
          name  = "GCP_REGION"
          value = var.region
        }
        env {
          name  = "CLOUD_PROVIDER"
          value = "gcp"
        }
        env {
          name  = "FIRESTORE_DATABASE"
          value = google_firestore_database.sessions.name
        }
        env {
          name  = "VERTEX_SEARCH_DATA_STORE"
          value = google_discovery_engine_data_store.practice_brain.name
        }
        env {
          name  = "BQ_DATASET"
          value = google_bigquery_dataset.practice_brain.dataset_id
        }
        env {
          name  = "GCS_PRACTICE_BRAIN_BUCKET"
          value = google_storage_bucket.practice_brain.name
        }
        env {
          name  = "ENVIRONMENT"
          value = var.environment
        }
        env {
          name  = "INGEST_MAX_VERSIONS_PER_RUN"
          value = tostring(var.ingest_max_versions_per_run)
        }
      }
    }
  }

  labels = var.labels

  depends_on = [
    google_project_service.required,
    google_project_iam_member.ingestion_roles,
    google_bigquery_dataset_iam_member.ingestion_practice_brain_editor,
    google_storage_bucket_iam_member.ingestion_approved_reader,
  ]

  lifecycle {
    # Same as the service: the image is updated between applies with
    #   gcloud run jobs update <job> --image=... --region <region>
    ignore_changes = [template[0].template[0].containers[0].image]
  }
}

# Cloud Scheduler calls the Run API as the ingestion_pipeline service
# account, which may run THIS job and nothing else.
resource "google_cloud_run_v2_job_iam_member" "ingest_scheduler_invoker" {
  project  = var.project_id
  location = google_cloud_run_v2_job.ingest.location
  name     = google_cloud_run_v2_job.ingest.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.ingestion_pipeline.email}"
}

resource "google_cloud_scheduler_job" "ingest_weekly" {
  name        = "${var.app_name}-ingest-weekly-${var.environment}"
  project     = var.project_id
  region      = var.region
  description = "Weekly Practice Brain ingest + promote from approved/ (ADR-035)."
  schedule    = var.ingest_schedule
  time_zone   = var.ingest_schedule_time_zone
  paused      = !var.enable_ingest_schedule

  attempt_deadline = "320s"

  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "https://${var.region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${var.project_id}/jobs/${google_cloud_run_v2_job.ingest.name}:run"

    oauth_token {
      service_account_email = google_service_account.ingestion_pipeline.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [
    google_project_service.required,
    google_cloud_run_v2_job_iam_member.ingest_scheduler_invoker,
  ]
}
