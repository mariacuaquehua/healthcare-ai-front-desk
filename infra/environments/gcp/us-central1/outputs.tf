output "cloud_run_url" {
  description = "Cloud Run service URL (private: reach it through `gcloud run services proxy`)."
  value       = module.gcp.cloud_run_url
}

output "practice_brain_bucket" {
  description = "Name of the GCS bucket holding staging/ and approved/."
  value       = module.gcp.practice_brain_bucket
}

output "patient_dataset" {
  description = "BigQuery dataset of the patient registry. The agent has no role on it."
  value       = module.gcp.patient_dataset
}

output "bigquery_dataset" {
  description = "BigQuery dataset holding the operational and vector tables."
  value       = module.gcp.bigquery_dataset
}

output "app_runtime_service_account" {
  description = "Least-privilege service account used by Cloud Run at runtime."
  value       = module.gcp.app_runtime_service_account
}

output "ingestion_pipeline_service_account" {
  description = "Service account the weekly ingest job runs as (ADR-035)."
  value       = module.gcp.ingestion_pipeline_service_account
}

output "cloud_run_service_name" {
  description = "Cloud Run service name (for gcloud run services update / proxy)."
  value       = module.gcp.cloud_run_service_name
}

output "ingest_job_name" {
  description = "Cloud Run Job that ingests and promotes approved content (ADR-035)."
  value       = module.gcp.ingest_job_name
}

output "cd_workload_identity_provider" {
  description = "ADR-039: value for the GitHub secret WIF_PROVIDER (null while enable_cd = false)."
  value       = module.gcp.cd_workload_identity_provider
}

output "cd_deployer_service_account" {
  description = "ADR-039: value for the GitHub secret DEPLOY_SERVICE_ACCOUNT (null while enable_cd = false)."
  value       = module.gcp.cd_deployer_service_account
}

output "ingest_scheduler_name" {
  description = "Cloud Scheduler job that runs the ingest job weekly (ADR-035)."
  value       = module.gcp.ingest_scheduler_name
}

output "secret_ids" {
  description = "IDs of the Secret Manager secrets (values must be uploaded separately, never through Terraform)."
  value       = module.gcp.secret_ids
}

output "dlp_inspect_template_name" {
  description = "Full resource name of the Cloud DLP InspectTemplate (Phase 2, ADR-008)."
  value       = module.gcp.dlp_inspect_template_name
}

output "lb_ip_address" {
  description = "Public IP of the Load Balancer edge (ADR-020); point the domain's DNS A record here. Null while enable_public_edge is false or domain_name is empty."
  value       = module.gcp.lb_ip_address
}

output "dlp_deidentify_template_name" {
  description = "Full resource name of the Cloud DLP DeidentifyTemplate (Phase 2, ADR-008)."
  value       = module.gcp.dlp_deidentify_template_name
}

output "twilio_voice_webhook" {
  description = "ADR-052: address for Twilio's \"A call comes in\" (HTTP POST). Null while enable_twilio_voice is false."
  value       = module.gcp.twilio_voice_webhook
}
