# INC-131 — per-turn telemetry + cost/latency anomaly alerting.
#
# Source of truth: the one `turn_telemetry` JSON log line that /agents/turn
# writes per turn (src/app/main.py). Cloud Run ships stdout to Cloud Logging,
# so these log-based metrics need no change to the app's ADR-016 opt-in for
# the Cloud Monitoring custom-metrics sink.
#
# Cost note: user-defined log-based metrics are billed as Cloud Monitoring
# chargeable metrics. At demo volume (tens of turns/day) this should sit
# inside the free allotment — check current Cloud Monitoring pricing before
# enabling in a high-traffic environment. Set enable_turn_alerting = false to
# create nothing from this file.

locals {
  turn_telemetry_filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
    "jsonPayload.event=\"turn_telemetry\"",
  ])
  turn_alerts_enabled = var.enable_turn_alerting ? 1 : 0
  alert_channels      = var.enable_turn_alerting && var.alert_notification_email != "" ? [google_monitoring_notification_channel.email[0].id] : []
}

# --- Log-based metrics ---------------------------------------------------------

resource "google_logging_metric" "turn_latency_ms" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "turn_latency_ms"
  filter  = local.turn_telemetry_filter

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "DISTRIBUTION"
    unit         = "ms"
    display_name = "Turn latency (ms)"
    labels {
      key        = "route"
      value_type = "STRING"
    }
  }
  value_extractor = "EXTRACT(jsonPayload.latency_ms)"
  label_extractors = {
    "route" = "EXTRACT(jsonPayload.route)"
  }

  # 10 ms .. ~40 s, enough resolution around the 800/1500 ms targets.
  bucket_options {
    exponential_buckets {
      num_finite_buckets = 40
      growth_factor      = 1.25
      scale              = 10
    }
  }
}

resource "google_logging_metric" "turn_cost_usd" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "turn_cost_usd"
  filter  = local.turn_telemetry_filter

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "DISTRIBUTION"
    unit         = "USD"
    display_name = "Estimated cost per turn (USD)"
    labels {
      key        = "route"
      value_type = "STRING"
    }
  }
  value_extractor = "EXTRACT(jsonPayload.est_cost_usd)"
  label_extractors = {
    "route" = "EXTRACT(jsonPayload.route)"
  }

  # $0.000001 .. ~$1 per turn.
  bucket_options {
    exponential_buckets {
      num_finite_buckets = 40
      growth_factor      = 1.5
      scale              = 0.000001
    }
  }
}

# Plain counter of turns: a volume spike (retry loop, runaway client) is the
# other half of a cost spike — per-turn cost can look normal while the
# number of turns explodes.
resource "google_logging_metric" "turn_count" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "turn_count"
  filter  = local.turn_telemetry_filter

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "Turns"
  }
}

# --- Notification channel ----------------------------------------------------

resource "google_monitoring_notification_channel" "email" {
  count        = var.enable_turn_alerting && var.alert_notification_email != "" ? 1 : 0
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment} alerts"
  type         = "email"
  labels = {
    email_address = var.alert_notification_email
  }
}

# --- Alert policies ------------------------------------------------------------

resource "google_monitoring_alert_policy" "turn_latency_p95" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: turn latency p95 above ${var.latency_p95_alert_ms} ms"
  combiner     = "OR"

  conditions {
    display_name = "p95 turn latency over 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.turn_latency_ms[0].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.latency_p95_alert_ms
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_PERCENTILE_95"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "Quality Bar: p95 < 1,500 ms. Filter logs by jsonPayload.event=\"turn_telemetry\" AND jsonPayload.over_p95_target=true to find the slow turns; request_id links every log line of a turn."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "turn_cost_anomaly" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: cost per turn above ${var.cost_per_turn_alert_usd} USD"
  combiner     = "OR"

  conditions {
    display_name = "p95 estimated cost per turn over 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.turn_cost_usd[0].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.cost_per_turn_alert_usd
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_DELTA"
        cross_series_reducer = "REDUCE_PERCENTILE_95"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "INC-131: per-turn cost anomaly (e.g. a prompt/context blow-up or a model swap). Check jsonPayload.input_tokens / model_calls on turn_telemetry lines. If jsonPayload.unpriced_models is not empty, prices are missing in var.model_prices_usd_per_mtok and cost is UNDER-reported."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "turn_volume_spike" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: more than ${var.turns_per_5min_alert} turns in 5 min"
  combiner     = "OR"

  conditions {
    display_name = "turns per 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.turn_count[0].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.turns_per_5min_alert
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "INC-131: volume spike — a runaway client or retry loop. The app rate limiter (src/app/rate_limit.py) caps it per instance; jsonPayload.event=\"turn_rate_limited\" lines show which limit is firing."
    mime_type = "text/markdown"
  }
}

# --- INC-123: model fallbacks ----------------------------------------------------
#
# One `model_fallback` log line per step down a model chain (primary ->
# pinned fallback -> deterministic rules), written by
# src/observability/fallbacks.py. A retired pinned model makes EVERY turn
# fall back, so this fires within minutes instead of hiding behind the
# regex path as Gemini 2.5's retirement did.

resource "google_logging_metric" "model_fallback_count" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "model_fallback_count"
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
    "jsonPayload.event=\"model_fallback\"",
  ])

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "Model fallbacks"
    labels {
      key        = "component"
      value_type = "STRING"
    }
    labels {
      key        = "to_model"
      value_type = "STRING"
    }
  }
  label_extractors = {
    "component" = "EXTRACT(jsonPayload.component)"
    "to_model"  = "EXTRACT(jsonPayload.to_model)"
  }
}

resource "google_monitoring_alert_policy" "model_fallbacks" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: more than ${var.model_fallbacks_per_5min_alert} model fallbacks in 5 min"
  combiner     = "OR"

  conditions {
    display_name = "model fallbacks per 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.model_fallback_count[0].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = var.model_fallbacks_per_5min_alert
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "INC-123: a pinned model is failing. Check jsonPayload.from_model / error_message on event=\"model_fallback\" lines. A 404 means the pin was retired: move MODEL_* in cloud_run.tf to the replacement listed on the Vertex AI model-versions page. to_model=\"deterministic_rules\" means BOTH pins failed and the Guard/Post-Guard are running on regex only."
    mime_type = "text/markdown"
  }
}

# --- INC-131: per-call budget ------------------------------------------------------
#
# A hold loop is many cheap turns in ONE call: each turn looks normal to the
# per-turn cost alert. src/app/call_session.py adds up spend and turns per
# call session (call_id) and hands the call to a human past either cap,
# writing one `call_budget_exceeded` line per blocked turn. Unlike the
# booking alert below, one hit is enough: a single looping call IS the
# incident, whatever the volume.

resource "google_logging_metric" "call_budget_exceeded_count" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "call_budget_exceeded_count"
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
    "jsonPayload.event=\"call_budget_exceeded\"",
  ])

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "Calls handed off by the per-call budget"
    labels {
      key        = "cap"
      value_type = "STRING"
    }
  }
  label_extractors = {
    "cap" = "EXTRACT(jsonPayload.cap)"
  }
}

resource "google_monitoring_alert_policy" "call_budget_exceeded" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: a call hit its budget (${var.call_max_turns} turns / ${var.call_cost_budget_usd} USD)"
  combiner     = "OR"

  conditions {
    display_name = "call budget exceeded in 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.call_budget_exceeded_count[0].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "INC-131: a call was handed to a human because it hit its per-call budget — the signature of a hold or retry loop. jsonPayload.cap says which cap (turns or cost). Find all the call's turns with jsonPayload.call_ref (same value on call_budget_exceeded and turn_telemetry lines; call_turns, call_spent_usd show the build-up). Repeated hits from one practice point at a client-side loop."
    mime_type = "text/markdown"
  }
}

# --- INC-123: booking completion per CALL -------------------------------------------
#
# INC-123's damage was a 6.2-point drop in booking completion that went
# unnoticed for 5 days. The goal is that calls that come in to book end up
# booked, so the unit is the CALL, not the turn: each call session writes
# one `call_booking_milestone` line when it first tries to book
# (milestone="attempted") and one when it first gets a confirmation
# (milestone="completed"). A caller who needed two tries is one success.
#
# The alert fires only when BOTH hold over var.booking_alert_window:
# - at least var.booking_alert_min_calls calls tried to book (a few calls
#   are not a signal — one unlucky call out of three is not an incident);
# - fewer than var.booking_completion_rate_alert of them completed.
# PromQL because a threshold condition cannot combine a ratio with a
# minimum volume, and because a window with zero completions must count as
# 0% (`or vector(0)`), not as "no data".

locals {
  booking_milestone_series = "logging_googleapis_com:user_call_booking_milestone{monitored_resource=\"cloud_run_revision\",service_name=\"${google_cloud_run_v2_service.app.name}\",milestone=\"%s\"}"
  booking_calls_attempted  = "sum(increase(${format(local.booking_milestone_series, "attempted")}[${var.booking_alert_window}]))"
  booking_calls_completed  = "(sum(increase(${format(local.booking_milestone_series, "completed")}[${var.booking_alert_window}])) or vector(0))"
}

resource "google_logging_metric" "call_booking_milestone" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "call_booking_milestone"
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
    "jsonPayload.event=\"call_booking_milestone\"",
  ])

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "Calls by booking milestone (attempted / completed)"
    labels {
      key        = "milestone"
      value_type = "STRING"
    }
    labels {
      key        = "path"
      value_type = "STRING"
    }
  }
  label_extractors = {
    "milestone" = "EXTRACT(jsonPayload.milestone)"
    "path"      = "EXTRACT(jsonPayload.booking_path)"
  }
}

resource "google_monitoring_alert_policy" "booking_completion_drop" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: under ${var.booking_completion_rate_alert * 100}% of booking calls completed (${var.booking_alert_window}, min ${var.booking_alert_min_calls} calls)"
  combiner     = "OR"

  conditions {
    display_name = "completed / attempted booking calls, with minimum volume"
    condition_prometheus_query_language {
      query               = "(${local.booking_calls_completed} / ${local.booking_calls_attempted}) < ${var.booking_completion_rate_alert} and ${local.booking_calls_attempted} >= ${var.booking_alert_min_calls}"
      duration            = "0s"
      evaluation_interval = "300s"
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "INC-123: fewer calls that tried to book ended up booked (ADR-038 booking dialog, path=\"dialog\"). Find where calls stop: count turn_telemetry lines by jsonPayload.booking_step. Many handoff_not_found / retry_name / retry_dob = identification (check model_fallback lines with component=identity_extractor: Cloud DLP down); many retry_offer / handoff_unclear / follow_up = the caller's answers are misread (component=intent_router: the intent agent fell back to rules) or the offered times do not fit; handoff_unavailable / in_progress = the ledger/PMS. Group a failing call's turns by jsonPayload.call_ref."
    mime_type = "text/markdown"
  }

  depends_on = [google_logging_metric.call_booking_milestone]
}

# --- INC-104: idempotency tokens stuck in 'pending' -------------------------------
#
# A token stuck in 'pending' is never re-claimed automatically: the PMS may
# already hold the appointment, and writing again is the incident. Every
# retry of that patient + reason is handed to staff until a person resolves
# it (docs/RUNBOOK.md §7.1). src/booking/scheduling.py logs `booking_ledger`
# with outcome=complete_failed (the moment a token gets stuck) or
# outcome=stale_pending (a retry found one older than
# BOOKING_PENDING_STALE_MINUTES). One is enough to alert: it is a patient
# who cannot book until someone acts.

resource "google_logging_metric" "booking_ledger_stuck_count" {
  count   = local.turn_alerts_enabled
  project = var.project_id
  name    = "booking_ledger_stuck_count"
  filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=\"${google_cloud_run_v2_service.app.name}\"",
    "jsonPayload.event=\"booking_ledger\"",
    "(jsonPayload.outcome=\"complete_failed\" OR jsonPayload.outcome=\"stale_pending\")",
  ])

  metric_descriptor {
    metric_kind  = "DELTA"
    value_type   = "INT64"
    unit         = "1"
    display_name = "Booking idempotency tokens stuck in pending"
    labels {
      key        = "outcome"
      value_type = "STRING"
    }
  }
  label_extractors = {
    "outcome" = "EXTRACT(jsonPayload.outcome)"
  }
}

resource "google_monitoring_alert_policy" "booking_ledger_stuck" {
  count        = local.turn_alerts_enabled
  project      = var.project_id
  display_name = "${var.app_name}-${var.environment}: a booking is stuck in pending (INC-104)"
  combiner     = "OR"

  conditions {
    display_name = "stuck booking tokens in 5 min"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.booking_ledger_stuck_count[0].name}\" AND resource.type=\"cloud_run_revision\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
      trigger {
        count = 1
      }
    }
  }

  notification_channels = local.alert_channels
  documentation {
    content   = "INC-104: an idempotency token is stuck in 'pending', so that patient's retries are handed to staff. outcome=complete_failed: the appointment WAS written (jsonPayload.confirmation_id) but the ledger was not updated. outcome=stale_pending: a retry found a pending token older than the threshold. Resolve per docs/RUNBOOK.md §7.1: check the PMS, then mark the ledger row completed (appointment exists) or failed (it does not). Never delete the row."
    mime_type = "text/markdown"
  }

  depends_on = [google_logging_metric.booking_ledger_stuck_count]
}
