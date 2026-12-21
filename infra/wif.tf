# CD identity (ADR-039): GitHub Actions deploys with Workload Identity
# Federation — no service account key exists anywhere.
#
# GitHub's OIDC token for a run is exchanged for a short-lived token of the
# `deployer` service account, and ONLY for runs of var.github_repository on
# refs/heads/main (attribute_condition below): a fork, a pull request or
# another branch cannot get it.
#
# Scope = build and deploy the image, nothing else (product decision):
#   - push images to the one Artifact Registry repository;
#   - update the image of THIS Cloud Run service and THIS ingest job
#     (roles/run.developer on each resource, not on the project);
#   - "act as" their two runtime service accounts, which Cloud Run requires
#     to deploy a revision that runs as them.
# It cannot change IAM, BigQuery, DLP, monitoring or the Terraform state:
# infrastructure is still planned and applied by a person (RUNBOOK §3.3).
#
# Off by default (enable_cd = false), so a fresh copy of this repository
# creates none of it. A deleted pool keeps its id for 30 days: re-creating
# it under the same id fails until then.

locals {
  cd_enabled = var.enable_cd ? 1 : 0
}

resource "google_project_service" "sts" {
  count = local.cd_enabled

  project            = var.project_id
  service            = "sts.googleapis.com" # token exchange for Workload Identity Federation
  disable_on_destroy = false
}

resource "google_iam_workload_identity_pool" "github" {
  count = local.cd_enabled

  project                   = var.project_id
  workload_identity_pool_id = "github-${var.environment}"
  display_name              = "GitHub Actions (${var.environment})"
  description               = "CD for ${var.github_repository} (ADR-039)"

  depends_on = [google_project_service.sts, google_project_service.required]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  count = local.cd_enabled

  project                            = var.project_id
  workload_identity_pool_id          = google_iam_workload_identity_pool.github[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "github-oidc"
  display_name                       = "GitHub OIDC"

  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }

  attribute_mapping = {
    "google.subject"       = "assertion.sub"
    "attribute.repository" = "assertion.repository"
    "attribute.ref"        = "assertion.ref"
  }

  # Only this repository, only main. Checked by Google on every exchange.
  attribute_condition = "assertion.repository == \"${var.github_repository}\" && assertion.ref == \"refs/heads/main\""

  lifecycle {
    precondition {
      condition     = can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
      error_message = "enable_cd = true needs github_repository as \"owner/repo\"."
    }
  }
}

resource "google_service_account" "deployer" {
  count = local.cd_enabled

  project      = var.project_id
  account_id   = "${local.sa_prefix}-deploy-${var.environment}"
  display_name = "CD deployer — ${var.app_name} (${var.environment})"
  description  = "Used only by GitHub Actions through Workload Identity Federation (ADR-039). No keys."
}

# GitHub runs of the repository may impersonate the deployer (the provider's
# condition already limits them to main).
resource "google_service_account_iam_member" "deployer_wif" {
  count = local.cd_enabled

  service_account_id = google_service_account.deployer[0].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github[0].name}/attribute.repository/${var.github_repository}"
}

# Push images to the existing repository (created by hand, infra/README.md).
resource "google_artifact_registry_repository_iam_member" "deployer_push" {
  count = local.cd_enabled

  project    = var.project_id
  location   = var.region
  repository = var.artifact_registry_repository
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.deployer[0].email}"
}

resource "google_cloud_run_v2_service_iam_member" "deployer_service" {
  count = local.cd_enabled

  project  = var.project_id
  location = google_cloud_run_v2_service.app.location
  name     = google_cloud_run_v2_service.app.name
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer[0].email}"
}

resource "google_cloud_run_v2_job_iam_member" "deployer_job" {
  count = local.cd_enabled

  project  = var.project_id
  location = google_cloud_run_v2_job.ingest.location
  name     = google_cloud_run_v2_job.ingest.name
  role     = "roles/run.developer"
  member   = "serviceAccount:${google_service_account.deployer[0].email}"
}

# Deploying a revision that runs as a service account requires actAs on it.
resource "google_service_account_iam_member" "deployer_acts_as_runtime" {
  count = local.cd_enabled

  service_account_id = google_service_account.app_runtime.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[0].email}"
}

resource "google_service_account_iam_member" "deployer_acts_as_ingestion" {
  count = local.cd_enabled

  service_account_id = google_service_account.ingestion_pipeline.name
  role               = "roles/iam.serviceAccountUser"
  member             = "serviceAccount:${google_service_account.deployer[0].email}"
}
