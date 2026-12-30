output "cloud_run_url" {
  description = "Cloud Run service URL (private: reach it through `gcloud run services proxy`)."
  value       = google_cloud_run_v2_service.app.uri
}

output "practice_brain_bucket" {
  description = "Name of the GCS bucket holding staging/ and approved/."
  value       = google_storage_bucket.practice_brain.name
}

output "patient_dataset" {
  description = "BigQuery dataset of the patient registry. The agent has no role on it."
  value       = google_bigquery_dataset.patient_registry.dataset_id
}

output "bigquery_dataset" {
  description = "BigQuery dataset holding the operational and vector tables."
  value       = google_bigquery_dataset.practice_brain.dataset_id
}

output "app_runtime_service_account" {
  description = "Least-privilege service account used by Cloud Run at runtime."
  value       = google_service_account.app_runtime.email
}

output "ingestion_pipeline_service_account" {
  description = "Service account the weekly ingest job runs as (ADR-035)."
  value       = google_service_account.ingestion_pipeline.email
}

output "cloud_run_service_name" {
  description = "Cloud Run service name (for gcloud run services update / proxy)."
  value       = google_cloud_run_v2_service.app.name
}

output "ingest_job_name" {
  description = "Cloud Run Job that ingests and promotes approved content (ADR-035)."
  value       = google_cloud_run_v2_job.ingest.name
}

output "cd_workload_identity_provider" {
  description = "ADR-039: value for the GitHub secret WIF_PROVIDER (null while enable_cd = false)."
  value       = var.enable_cd ? google_iam_workload_identity_pool_provider.github[0].name : null
}

output "cd_deployer_service_account" {
  description = "ADR-039: value for the GitHub secret DEPLOY_SERVICE_ACCOUNT (null while enable_cd = false)."
  value       = var.enable_cd ? google_service_account.deployer[0].email : null
}

output "ingest_scheduler_name" {
  description = "Cloud Scheduler job that runs the ingest job weekly (ADR-035)."
  value       = google_cloud_scheduler_job.ingest_weekly.name
}

output "secret_ids" {
  description = "IDs of the Secret Manager secrets (values must be uploaded separately, never through Terraform)."
  value       = { for k, s in google_secret_manager_secret.app_secret : k => s.secret_id }
}

# `.id` (projects/.../inspectTemplates/<id>), not `.name`: the provider's
# `.name` is only the numeric template id, which the DLP API rejects
# ("expected to be a full resource name").
output "dlp_inspect_template_name" {
  description = "Full resource name of the Cloud DLP InspectTemplate (Phase 2, ADR-008)."
  value       = google_data_loss_prevention_inspect_template.pii_phi.id
}

output "lb_ip_address" {
  description = "Public IP of the Load Balancer edge (ADR-020); point the domain's DNS A record here. Null while enable_public_edge is false or domain_name is empty."
  value       = one(google_compute_global_address.app[*].address)
}

output "dlp_deidentify_template_name" {
  description = "Full resource name of the Cloud DLP DeidentifyTemplate (Phase 2, ADR-008)."
  value       = google_data_loss_prevention_deidentify_template.pii_phi.id
}

output "twilio_voice_webhook" {
  description = "ADR-052: address for Twilio's \"A call comes in\" (HTTP POST). Null while enable_twilio_voice is false."
  value       = var.enable_twilio_voice ? "${local.voice_url}/twilio/voice" : null
}
