# Serverless compute layer (Section 4 of the equivalence table): scales to 0
# instances when idle, HTTP streaming enabled for front desk responses,
# identity through a dedicated service account (no static credentials).

resource "google_cloud_run_v2_service" "app" {
  name     = "${var.app_name}-${var.environment}"
  project  = var.project_id
  location = var.region

  # If container_image is empty, a public placeholder image is used so the
  # initial bootstrap `terraform apply` does not fail. After that, CI/CD
  # replaces it with the real image on every promotion (see infra/README.md).
  template {
    service_account = google_service_account.app_runtime.email

    scaling {
      min_instance_count = var.cloud_run_min_instances
      max_instance_count = var.cloud_run_max_instances
    }

    containers {
      image = var.container_image != "" ? var.container_image : "us-docker.pkg.dev/cloudrun/container/hello"

      resources {
        limits = {
          cpu    = var.cloud_run_cpu
          memory = var.cloud_run_memory
        }
        cpu_idle = true # CPU is only allocated while processing requests (COGS)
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
        name  = "BQ_DATASET"
        value = google_bigquery_dataset.practice_brain.dataset_id
      }
      # No GCS_PRACTICE_BRAIN_BUCKET: the service never reads the bucket
      # (ADR-035) — only the ingest job does (infra/ingest_job.tf).
      env {
        name  = "ENVIRONMENT"
        value = var.environment
      }
      # Version pinning (Layer 1, INC-123): stable Vertex AI model IDs.
      # The Gemini 2.5 family was retired on Vertex AI in Oct 2026 (it returns
      # 404 even though it is still listed in Model Garden); these are the
      # replacements Google recommends. Check each pin's retirement date at
      # https://docs.cloud.google.com/vertex-ai/generative-ai/docs/learn/model-versions
      # — a pin without a tracked retirement date breaks the service on the
      # day the model is retired.
      env {
        name  = "MODEL_GUARD"
        value = "gemini-3.8-flash"
      }
      env {
        name  = "MODEL_SCHEDULER"
        value = "gemini-3.8-flash"
      }
      env {
        name  = "MODEL_POST_GUARD"
        value = "gemini-3.5-flash-lite"
      }
      # INC-123 warm fallback: a second pin per role, the other verified
      # model, so a single retirement cannot take out both. Every use is
      # logged as event=model_fallback and alerted on (monitoring.tf).
      env {
        name  = "MODEL_GUARD_FALLBACK"
        value = "gemini-3.5-flash-lite"
      }
      env {
        name  = "MODEL_SCHEDULER_FALLBACK"
        value = "gemini-3.5-flash-lite"
      }
      env {
        name  = "MODEL_POST_GUARD_FALLBACK"
        value = "gemini-3.8-flash"
      }
      # google-genai / ADK: without these three variables, any genai.Client()
      # created without arguments (and the ADK LlmAgent, which accepts no
      # other mechanism) targets the Gemini Developer API and demands an API key.
      env {
        name  = "GOOGLE_GENAI_USE_VERTEXAI"
        value = "true"
      }
      env {
        name  = "GOOGLE_CLOUD_PROJECT"
        value = var.project_id
      }
      # Gemini is served from "global", not from var.region. ADK only reads the
      # location from GOOGLE_CLOUD_LOCATION; the Guard and Post-Guard read
      # GEMINI_LOCATION (Settings.gemini_location). The embedder passes
      # var.region explicitly, so text-embedding-005 stays regional.
      env {
        name  = "GOOGLE_CLOUD_LOCATION"
        value = "global"
      }
      env {
        name  = "GEMINI_LOCATION"
        value = "global"
      }
      env {
        name  = "DLP_INSPECT_TEMPLATE"
        value = google_data_loss_prevention_inspect_template.pii_phi.id
      }
      env {
        name  = "DLP_DEIDENTIFY_TEMPLATE"
        value = google_data_loss_prevention_deidentify_template.pii_phi.id
      }
      # INC-131: per-turn cost pricing and app-level rate limits
      # (src/observability/cost.py, src/app/rate_limit.py).
      env {
        name  = "MODEL_PRICES_USD_PER_MTOK"
        value = jsonencode(var.model_prices_usd_per_mtok)
      }
      env {
        name  = "RATE_LIMIT_PER_PHONE_PER_MINUTE"
        value = tostring(var.rate_limit_per_phone_per_minute)
      }
      env {
        name  = "RATE_LIMIT_PER_IP_PER_MINUTE"
        value = tostring(var.rate_limit_per_ip_per_minute)
      }
      env {
        name  = "RATE_LIMIT_GLOBAL_PER_MINUTE"
        value = tostring(var.rate_limit_global_per_minute)
      }
      # ADR-036 / INC-131: call sessions and per-call budget (src/app/call_session.py).
      env {
        name  = "CALL_COST_BUDGET_USD"
        value = tostring(var.call_cost_budget_usd)
      }
      env {
        name  = "CALL_MAX_TURNS"
        value = tostring(var.call_max_turns)
      }
      env {
        name  = "CALL_SESSION_IDLE_MINUTES"
        value = tostring(var.call_session_idle_minutes)
      }
      # ADR-038: the demo calendar's time zone (slots are spoken in it).
      env {
        name  = "PRACTICE_TIMEZONE"
        value = var.practice_timezone
      }

      # ADR-040: the booking dialog calls the FastMCP tools over MCP
      # (loopback to this container's /mcp/). "local" = in-process.
      env {
        name  = "BOOKING_TOOLS_TRANSPORT"
        value = var.booking_tools_transport
      }

      ports {
        container_port = 8080
      }

      # Not /healthz: Cloud Run reserves URL paths ending in "z". Deploy an
      # image that serves /health BEFORE applying a change to this path, or
      # the new revision fails its startup probe.
      startup_probe {
        http_get {
          path = "/health"
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        failure_threshold     = 6
      }
    }
  }

  traffic {
    type    = "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST"
    percent = 100
  }

  labels = var.labels

  depends_on = [
    google_project_service.required,
    google_project_iam_member.app_runtime_roles,
  ]

  lifecycle {
    # CI/CD updates the image with `gcloud run services update --image=...`
    # between Terraform applies; this keeps a later `terraform apply` from
    # reverting it. Side effect: changing container_image in tfvars after the
    # first apply has no effect.
    ignore_changes = [template[0].containers[0].image]
  }
}

# No public invoker on purpose: the service is private in every environment.
# Endpoints such as /rag/ingest, /rag/promote and /consent/grant have no auth
# of their own, and every call spends Gemini/DLP/BigQuery budget. Reach it
# with an identity that holds roles/run.invoker, e.g.:
#   gcloud run services proxy <service> --region <region> --port 8080
# To expose it publicly, put an API Gateway or a load balancer with its own
# authentication in front — never grant roles/run.invoker to allUsers.
