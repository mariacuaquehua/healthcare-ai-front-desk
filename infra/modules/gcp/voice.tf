# ADR-052: a second Cloud Run service for real phone calls (Twilio), off by
# default. It is the only public service, a limited exception to ADR-023:
# Twilio has no Google identity, so Google cannot check who calls.
#
# What protects it instead:
#   - TWILIO_ONLY: the app answers 404 to everything outside /twilio/;
#   - every /twilio/ request needs Twilio's signature (the auth token) or,
#     for a trial account, which sends none, a secret key in the URL
#     (enable_twilio_webhook_key, ADR-053);
#   - TWILIO_ALLOWED_CALLERS: only the listed phones are answered;
#   - one instance at most, which also caps the cost.
#
# Before enabling: deploy an image with TWILIO_ONLY to the main service (this
# one runs the same image) and upload the twilio-auth-token secret.

locals {
  voice_count = var.enable_twilio_voice ? 1 : 0
  voice_name  = "${var.app_name}-voice-${var.environment}"
  # Known before the service exists: Twilio signs this exact address, so the
  # app must be told it.
  voice_url = one([
    for p in data.google_project.voice : "https://${local.voice_name}-${p.number}.${var.region}.run.app"
  ])

  voice_env = {
    PUBLIC_BASE_URL            = local.voice_url
    TWILIO_ONLY                = "true"
    TWILIO_ALLOWED_CALLERS     = jsonencode(var.twilio_allowed_callers)
    TWILIO_WEBHOOK_KEY_ENABLED = tostring(var.enable_twilio_webhook_key)
    # "gather" (ADR-047): trial accounts block ConversationRelay.
    TWILIO_VOICE_MODE   = "gather"
    TWILIO_SPEECH_HINTS = var.twilio_speech_hints
    # ADR-066: Twilio speaks at once. ADR-060: or Gemini Live.
    TWILIO_VOICE  = var.twilio_voice
    VOICE_SPEAKER = var.voice_speaker
    MODEL_VOICE   = var.model_voice
    # /mcp/ is closed here too, so the booking tools run in-process.
    BOOKING_TOOLS_TRANSPORT = "local"
  }
}

data "google_project" "voice" {
  count      = local.voice_count
  project_id = var.project_id
}

resource "google_cloud_run_v2_service" "voice" {
  count = local.voice_count

  name     = local.voice_name
  project  = var.project_id
  location = var.region

  deletion_protection = false

  template {
    service_account = google_service_account.app_runtime.email

    scaling {
      min_instance_count = 0
      max_instance_count = 1 # a slow turn waits in this process's memory
    }

    containers {
      # The image the main service runs now.
      image = google_cloud_run_v2_service.app.template[0].containers[0].image

      resources {
        limits = {
          cpu    = var.cloud_run_cpu
          memory = var.cloud_run_memory
        }
        cpu_idle          = false # a slow turn keeps running between requests
        startup_cpu_boost = true
      }

      dynamic "env" {
        for_each = local.voice_env
        content {
          name  = env.key
          value = env.value
        }
      }
      env {
        name = "TWILIO_AUTH_TOKEN"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.app_secret["twilio-auth-token"].secret_id
            version = "latest"
          }
        }
      }
      # Everything else is the main service's own settings.
      dynamic "env" {
        for_each = {
          for e in google_cloud_run_v2_service.app.template[0].containers[0].env : e.name => e.value
          if !contains(concat(keys(local.voice_env), ["TWILIO_AUTH_TOKEN"]), e.name)
        }
        content {
          name  = env.key
          value = env.value
        }
      }

      ports {
        container_port = 8080
      }

      # Only an image that knows TWILIO_ONLY answers here. An older one would
      # leave every endpoint open, so it must never start.
      startup_probe {
        http_get {
          path = "/twilio/health"
        }
        initial_delay_seconds = 5
        period_seconds        = 5
        failure_threshold     = 24 # two minutes: the first start took over 30 s
      }
    }
  }

  labels = var.labels

  lifecycle {
    precondition {
      condition     = length(var.twilio_allowed_callers) > 0
      error_message = "Set twilio_allowed_callers: with an empty list the voice service answers nobody."
    }
  }

  depends_on = [google_project_iam_member.app_runtime_roles]
}

# Public on purpose, this service only (see the top of the file). Created
# after the service passed its startup probe.
resource "google_cloud_run_v2_service_iam_member" "voice_public" {
  count = local.voice_count

  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.voice[0].name
  role     = "roles/run.invoker"
  member   = "allUsers"
}
