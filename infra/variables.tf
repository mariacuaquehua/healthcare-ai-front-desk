variable "project_id" {
  description = "GCP project ID where all resources are created."
  type        = string
}

variable "region" {
  description = "Primary GCP region for Cloud Run, BigQuery dataset location (multi-region ok), GCS, etc."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment name, used as a resource-naming suffix (dev, staging, prod)."
  type        = string
  default     = "dev"
}

variable "app_name" {
  description = "Base name for the application and its resources."
  type        = string
  default     = "healthcare-ai-front-desk"
}

variable "container_image" {
  description = "Fully qualified container image (Artifact Registry) to deploy to Cloud Run. Updated by CI/CD on each promoted build."
  type        = string
  default     = "" # left empty on first apply; CI/CD supplies this via -var on subsequent applies
}

variable "cloud_run_min_instances" {
  description = "Minimum Cloud Run instances. 0 lets the service scale to zero (no idle cost)."
  type        = number
  default     = 0
}

variable "cloud_run_max_instances" {
  description = "Maximum Cloud Run instances, to cap COGS under traffic spikes."
  type        = number
  default     = 10
}

variable "cloud_run_cpu" {
  type    = string
  default = "1"
}

variable "cloud_run_memory" {
  type    = string
  default = "1Gi"
}

variable "alert_notification_email" {
  description = "Email address for Cloud Monitoring anomaly alerts (latency p95, cost per turn)."
  type        = string
  default     = ""
}

variable "enable_turn_alerting" {
  description = "Create the INC-131 log-based metrics and alert policies in monitoring.tf."
  type        = bool
  default     = true
}

variable "latency_p95_alert_ms" {
  description = "Alert when p95 turn latency over 5 min exceeds this (Quality Bar: 1500)."
  type        = number
  default     = 1500
}

variable "cost_per_turn_alert_usd" {
  description = "Alert when p95 estimated cost per turn over 5 min exceeds this (USD). Tune once real prices are set."
  type        = number
  default     = 0.01
}

variable "turns_per_5min_alert" {
  description = "Alert when more than this many turns happen in 5 min (runaway client / retry loop)."
  type        = number
  default     = 200
}

variable "model_fallbacks_per_5min_alert" {
  description = "Alert when more than this many model fallbacks happen in 5 min (INC-123). Low on purpose: a retired pin makes every turn fall back."
  type        = number
  default     = 3
}

variable "model_prices_usd_per_mtok" {
  description = "Model -> [input_usd_per_million_tokens, output_usd_per_million_tokens], from the current Vertex AI pricing page. Passed to the app as MODEL_PRICES_USD_PER_MTOK. Models missing here are reported as unpriced, never silently free."
  type        = map(list(number))
  default     = {}
}

variable "rate_limit_per_phone_per_minute" {
  description = "Turns per minute per caller phone number, per Cloud Run instance."
  type        = number
  default     = 20
}

variable "rate_limit_per_ip_per_minute" {
  description = "Turns per minute per client IP, per Cloud Run instance."
  type        = number
  default     = 60
}

variable "rate_limit_global_per_minute" {
  description = "Hard cap of turns per minute per Cloud Run instance. Worst case across the service: cloud_run_max_instances x this."
  type        = number
  default     = 300
}

variable "call_cost_budget_usd" {
  description = "INC-131: estimated spend after which one call is handed to a human with no further model calls."
  type        = number
  default     = 0.5
}

variable "call_max_turns" {
  description = "INC-131: turns after which one call is handed to a human. Works even if model prices are not configured."
  type        = number
  default     = 60
}

variable "call_session_idle_minutes" {
  description = "ADR-036: a call session ends after this many minutes with no turns (its budget and booking milestones go with it)."
  type        = number
  default     = 30
}

variable "booking_completion_rate_alert" {
  description = "INC-123: alert when, of the calls that tried to book in the window, fewer than this share (0-1) completed a booking. Set it from the observed baseline."
  type        = number
  default     = 0.7
}

variable "booking_alert_min_calls" {
  description = "INC-123: the completion alert stays silent until at least this many calls tried to book in the window — a few calls are not a signal."
  type        = number
  default     = 10
}

variable "booking_alert_window" {
  description = "INC-123: window the booking completion rate is measured over (PromQL duration, e.g. 6h). Longer = quieter at low volume, slower to detect."
  type        = string
  default     = "6h"
}

variable "ingest_schedule" {
  description = "Cron schedule of the Practice Brain ingest job (ADR-035). Default: every Monday at 06:00."
  type        = string
  default     = "0 6 * * 1"
}

variable "ingest_schedule_time_zone" {
  description = "IANA time zone for ingest_schedule."
  type        = string
  default     = "America/Los_Angeles"
}

variable "enable_ingest_schedule" {
  description = "false pauses the weekly trigger; the job can still be run by hand (gcloud run jobs execute)."
  type        = bool
  default     = true
}

variable "ingest_max_versions_per_run" {
  description = "Most new versions one ingest run may ingest — caps embeddings spend if a bulk copy into approved/ goes wrong."
  type        = number
  default     = 10
}

variable "practice_timezone" {
  description = "IANA time zone of the practice: open times are offered and spoken in it (ADR-038)."
  type        = string
  default     = "America/Los_Angeles"
}

variable "booking_tools_transport" {
  description = "How the booking dialog reaches its scheduling tools (ADR-040): \"mcp\" = the FastMCP tools over the MCP protocol on loopback, \"local\" = in-process (same policy, no protocol)."
  type        = string
  default     = "mcp"

  validation {
    condition     = contains(["mcp", "local"], var.booking_tools_transport)
    error_message = "booking_tools_transport must be \"mcp\" or \"local\"."
  }
}

variable "enable_cd" {
  description = "Create the Workload Identity Federation pool, provider and deployer service account that GitHub Actions uses to build and deploy the image (wif.tf, ADR-039). Off by default."
  type        = bool
  default     = false
}

variable "github_repository" {
  description = "GitHub repository allowed to deploy, as \"owner/repo\". Only its runs on main can impersonate the deployer. Required when enable_cd is true."
  type        = string
  default     = ""
}

variable "artifact_registry_repository" {
  description = "Artifact Registry Docker repository holding the app image (created by hand, infra/README.md). The deployer may push only to it."
  type        = string
  default     = "healthcare-ai"
}

variable "enable_public_edge" {
  description = "Create the Load Balancer + Cloud Armor edge in network.tf (ADR-020). Off by default: the service stays private and IAM-only (ADR-023). Read the checklist at the top of network.tf before enabling."
  type        = bool
  default     = false
}

variable "domain_name" {
  description = "Domain for the public edge's managed HTTPS certificate (e.g. frontdesk.example.com). Only used when enable_public_edge is true; without it no certificate, IP or forwarding rule is created."
  type        = string
  default     = ""
}

variable "labels" {
  description = "Common labels applied to all resources."
  type        = map(string)
  default = {
    app     = "healthcare-ai-front-desk"
    managed = "terraform"
  }
}
