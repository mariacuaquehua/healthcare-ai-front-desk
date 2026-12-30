# Secret Manager — external credentials (PMS, Jira/ServiceNow) never live in
# plain environment variables or in the repo. Terraform creates the secret
# "container"; the real value is uploaded outside Terraform
# (gcloud secrets versions add) so it never ends up in the state file or in
# git history.

locals {
  app_secrets = {
    twilio-auth-token     = "Twilio auth token: validates X-Twilio-Signature on every webhook."
    pms-api-key           = "Practice Management System credential (appointments)."
    jira-servicenow-token = "Token used to create escalation tickets (escalate_to_human)."
  }
}

resource "google_secret_manager_secret" "app_secret" {
  for_each = local.app_secrets

  project   = var.project_id
  secret_id = "${var.app_name}-${each.key}-${var.environment}"

  replication {
    auto {}
  }

  labels = var.labels

  depends_on = [google_project_service.required]
}

# NOTE: no `google_secret_manager_secret_version` is created here on purpose.
# Upload the real value after the apply with:
#   gcloud secrets versions add <secret_id> --data-file=-
