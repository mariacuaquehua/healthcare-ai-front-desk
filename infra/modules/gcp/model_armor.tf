# Model Armor: the runtime firewall in front of the models. Like the DLP
# templates, what is blocked is decided here, not in the app code.
#
# Responsible-AI filters stay off on purpose: callers describe injuries and
# bleeding, and a "dangerous content" match would take a caller away from
# the emergency path. PHI is already removed by Cloud DLP before this runs.

resource "google_model_armor_template" "front_desk" {
  project     = var.project_id
  location    = var.region
  template_id = "${var.app_name}-${var.environment}"

  filter_config {
    pi_and_jailbreak_filter_settings {
      filter_enforcement = "ENABLED"
      confidence_level   = "MEDIUM_AND_ABOVE"
    }
    malicious_uri_filter_settings {
      filter_enforcement = "ENABLED"
    }
  }

  template_metadata {
    # Prompts are never written to the logs.
    log_sanitize_operations = false
    log_template_operations = true
  }

  labels = var.labels

  depends_on = [google_project_service.required]
}
