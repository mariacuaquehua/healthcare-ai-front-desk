# The resources used to be declared directly in infra/. These blocks tell
# Terraform they only changed address, so the first plan after the move shows
# them as moved, not destroyed and created. Delete this file once every
# environment has been applied.

moved {
  from = google_project_service.required
  to   = module.gcp.google_project_service.required
}

moved {
  from = google_bigquery_dataset.practice_brain
  to   = module.gcp.google_bigquery_dataset.practice_brain
}

moved {
  from = google_bigquery_table.practice_brain_embeddings
  to   = module.gcp.google_bigquery_table.practice_brain_embeddings
}

moved {
  from = google_bigquery_table.pms_appointments
  to   = module.gcp.google_bigquery_table.pms_appointments
}

moved {
  from = google_bigquery_table.idempotency_ledger
  to   = module.gcp.google_bigquery_table.idempotency_ledger
}

moved {
  from = google_bigquery_table.patients
  to   = module.gcp.google_bigquery_table.patients
}

moved {
  from = google_bigquery_table.turn_telemetry
  to   = module.gcp.google_bigquery_table.turn_telemetry
}

moved {
  from = google_bigquery_table.consent_registry
  to   = module.gcp.google_bigquery_table.consent_registry
}

moved {
  from = google_cloud_run_v2_service.app
  to   = module.gcp.google_cloud_run_v2_service.app
}

moved {
  from = google_data_loss_prevention_inspect_template.pii_phi
  to   = module.gcp.google_data_loss_prevention_inspect_template.pii_phi
}

moved {
  from = google_data_loss_prevention_deidentify_template.pii_phi
  to   = module.gcp.google_data_loss_prevention_deidentify_template.pii_phi
}

moved {
  from = google_service_account.app_runtime
  to   = module.gcp.google_service_account.app_runtime
}

moved {
  from = google_project_iam_member.app_runtime_roles
  to   = module.gcp.google_project_iam_member.app_runtime_roles
}

moved {
  from = google_bigquery_dataset_iam_member.app_runtime_practice_brain_editor
  to   = module.gcp.google_bigquery_dataset_iam_member.app_runtime_practice_brain_editor
}

moved {
  from = google_service_account.ingestion_pipeline
  to   = module.gcp.google_service_account.ingestion_pipeline
}

moved {
  from = google_storage_bucket_iam_member.ingestion_approved_reader
  to   = module.gcp.google_storage_bucket_iam_member.ingestion_approved_reader
}

moved {
  from = google_project_iam_member.ingestion_roles
  to   = module.gcp.google_project_iam_member.ingestion_roles
}

moved {
  from = google_bigquery_dataset_iam_member.ingestion_practice_brain_editor
  to   = module.gcp.google_bigquery_dataset_iam_member.ingestion_practice_brain_editor
}

moved {
  from = google_cloud_run_v2_job.ingest
  to   = module.gcp.google_cloud_run_v2_job.ingest
}

moved {
  from = google_cloud_run_v2_job_iam_member.ingest_scheduler_invoker
  to   = module.gcp.google_cloud_run_v2_job_iam_member.ingest_scheduler_invoker
}

moved {
  from = google_cloud_scheduler_job.ingest_weekly
  to   = module.gcp.google_cloud_scheduler_job.ingest_weekly
}

moved {
  from = google_logging_metric.turn_latency_ms
  to   = module.gcp.google_logging_metric.turn_latency_ms
}

moved {
  from = google_logging_metric.turn_cost_usd
  to   = module.gcp.google_logging_metric.turn_cost_usd
}

moved {
  from = google_logging_metric.turn_count
  to   = module.gcp.google_logging_metric.turn_count
}

moved {
  from = google_monitoring_notification_channel.email
  to   = module.gcp.google_monitoring_notification_channel.email
}

moved {
  from = google_monitoring_alert_policy.turn_latency_p95
  to   = module.gcp.google_monitoring_alert_policy.turn_latency_p95
}

moved {
  from = google_monitoring_alert_policy.turn_cost_anomaly
  to   = module.gcp.google_monitoring_alert_policy.turn_cost_anomaly
}

moved {
  from = google_monitoring_alert_policy.turn_volume_spike
  to   = module.gcp.google_monitoring_alert_policy.turn_volume_spike
}

moved {
  from = google_logging_metric.model_fallback_count
  to   = module.gcp.google_logging_metric.model_fallback_count
}

moved {
  from = google_monitoring_alert_policy.model_fallbacks
  to   = module.gcp.google_monitoring_alert_policy.model_fallbacks
}

moved {
  from = google_logging_metric.call_budget_exceeded_count
  to   = module.gcp.google_logging_metric.call_budget_exceeded_count
}

moved {
  from = google_monitoring_alert_policy.call_budget_exceeded
  to   = module.gcp.google_monitoring_alert_policy.call_budget_exceeded
}

moved {
  from = google_logging_metric.call_booking_milestone
  to   = module.gcp.google_logging_metric.call_booking_milestone
}

moved {
  from = google_monitoring_alert_policy.booking_completion_drop
  to   = module.gcp.google_monitoring_alert_policy.booking_completion_drop
}

moved {
  from = google_logging_metric.booking_ledger_stuck_count
  to   = module.gcp.google_logging_metric.booking_ledger_stuck_count
}

moved {
  from = google_monitoring_alert_policy.booking_ledger_stuck
  to   = module.gcp.google_monitoring_alert_policy.booking_ledger_stuck
}

moved {
  from = google_compute_network.vpc
  to   = module.gcp.google_compute_network.vpc
}

moved {
  from = google_compute_subnetwork.primary
  to   = module.gcp.google_compute_subnetwork.primary
}

moved {
  from = google_compute_security_policy.edge
  to   = module.gcp.google_compute_security_policy.edge
}

moved {
  from = google_compute_region_network_endpoint_group.cloud_run_neg
  to   = module.gcp.google_compute_region_network_endpoint_group.cloud_run_neg
}

moved {
  from = google_compute_backend_service.app
  to   = module.gcp.google_compute_backend_service.app
}

moved {
  from = google_compute_url_map.app
  to   = module.gcp.google_compute_url_map.app
}

moved {
  from = google_compute_managed_ssl_certificate.app
  to   = module.gcp.google_compute_managed_ssl_certificate.app
}

moved {
  from = google_compute_target_https_proxy.app
  to   = module.gcp.google_compute_target_https_proxy.app
}

moved {
  from = google_compute_global_address.app
  to   = module.gcp.google_compute_global_address.app
}

moved {
  from = google_compute_global_forwarding_rule.app_https
  to   = module.gcp.google_compute_global_forwarding_rule.app_https
}

moved {
  from = google_secret_manager_secret.app_secret
  to   = module.gcp.google_secret_manager_secret.app_secret
}

moved {
  from = random_id.bucket_suffix
  to   = module.gcp.random_id.bucket_suffix
}

moved {
  from = google_storage_bucket.practice_brain
  to   = module.gcp.google_storage_bucket.practice_brain
}

moved {
  from = google_storage_bucket_object.staging_placeholder
  to   = module.gcp.google_storage_bucket_object.staging_placeholder
}

moved {
  from = google_storage_bucket_object.approved_placeholder
  to   = module.gcp.google_storage_bucket_object.approved_placeholder
}

moved {
  from = google_storage_bucket_object.golden_eval_placeholder
  to   = module.gcp.google_storage_bucket_object.golden_eval_placeholder
}

moved {
  from = google_project_service.sts
  to   = module.gcp.google_project_service.sts
}

moved {
  from = google_iam_workload_identity_pool.github
  to   = module.gcp.google_iam_workload_identity_pool.github
}

moved {
  from = google_iam_workload_identity_pool_provider.github
  to   = module.gcp.google_iam_workload_identity_pool_provider.github
}

moved {
  from = google_service_account.deployer
  to   = module.gcp.google_service_account.deployer
}

moved {
  from = google_service_account_iam_member.deployer_wif
  to   = module.gcp.google_service_account_iam_member.deployer_wif
}

moved {
  from = google_artifact_registry_repository_iam_member.deployer_push
  to   = module.gcp.google_artifact_registry_repository_iam_member.deployer_push
}

moved {
  from = google_cloud_run_v2_service_iam_member.deployer_service
  to   = module.gcp.google_cloud_run_v2_service_iam_member.deployer_service
}

moved {
  from = google_cloud_run_v2_job_iam_member.deployer_job
  to   = module.gcp.google_cloud_run_v2_job_iam_member.deployer_job
}

moved {
  from = google_service_account_iam_member.deployer_acts_as_runtime
  to   = module.gcp.google_service_account_iam_member.deployer_acts_as_runtime
}

moved {
  from = google_service_account_iam_member.deployer_acts_as_ingestion
  to   = module.gcp.google_service_account_iam_member.deployer_acts_as_ingestion
}
