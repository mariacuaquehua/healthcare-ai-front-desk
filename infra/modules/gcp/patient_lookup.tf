# The patients' data apart from the agent (ADR-067).
#
#   patient_registry  the table `patients`. The agent has NO role here.
#   patient_lookup    only functions, no tables. The agent can call them.
#
# Each function answers about ONE patient or ONE phone number. BigQuery runs it
# with its own authorization on the data ("authorized routine"), so the agent's
# identity can ask "whose code is this?" and cannot list, change, delete or
# export the table, whatever its code or a model tries.
#
# Separation is by identity: BigQuery does not live inside a VPC. A network
# perimeter (VPC Service Controls, ADR-021) needs a Google Cloud organization.

resource "google_bigquery_dataset" "patient_registry" {
  dataset_id  = "patient_registry"
  project     = var.project_id
  location    = var.region
  description = "Patient registry. Read by staff and by the functions of patient_lookup, never by the agent."

  labels = var.labels

  depends_on = [google_project_service.required]
}

resource "google_bigquery_dataset" "patient_lookup" {
  dataset_id  = "patient_lookup"
  project     = var.project_id
  location    = var.region
  description = "Functions that the agent may call. No tables here."

  labels = var.labels

  depends_on = [google_project_service.required]
}

locals {
  patients_table = "`${var.project_id}.${google_bigquery_table.patients.dataset_id}.${google_bigquery_table.patients.table_id}`"
  consent_table  = "`${var.project_id}.${google_bigquery_table.consent_registry.dataset_id}.${google_bigquery_table.consent_registry.table_id}`"

  # Two rows are enough to know that a match is not unique.
  patient_functions = {
    find_patient_by_code     = "patient_code"
    find_patient_by_identity = "identity_hash"
  }
}

resource "google_bigquery_routine" "find_patient" {
  for_each = local.patient_functions

  project      = var.project_id
  dataset_id   = google_bigquery_dataset.patient_lookup.dataset_id
  routine_id   = each.key
  routine_type = "TABLE_VALUED_FUNCTION"
  language     = "SQL"

  arguments {
    name          = "wanted_practice"
    argument_kind = "FIXED_TYPE"
    data_type     = jsonencode({ typeKind = "STRING" })
  }
  arguments {
    name          = "wanted_value"
    argument_kind = "FIXED_TYPE"
    data_type     = jsonencode({ typeKind = "STRING" })
  }

  definition_body = "SELECT patient_id, status FROM ${local.patients_table} WHERE practice_id = wanted_practice AND ${each.value} = wanted_value LIMIT 2"

  return_table_type = jsonencode({
    columns = [
      { name = "patient_id", type = { typeKind = "STRING" } },
      { name = "status", type = { typeKind = "STRING" } },
    ]
  })
}

resource "google_bigquery_routine" "find_consent" {
  project      = var.project_id
  dataset_id   = google_bigquery_dataset.patient_lookup.dataset_id
  routine_id   = "find_consent"
  routine_type = "TABLE_VALUED_FUNCTION"
  language     = "SQL"

  arguments {
    name          = "wanted_phone"
    argument_kind = "FIXED_TYPE"
    data_type     = jsonencode({ typeKind = "STRING" })
  }
  arguments {
    name          = "wanted_type"
    argument_kind = "FIXED_TYPE"
    data_type     = jsonencode({ typeKind = "STRING" })
  }

  definition_body = "SELECT COUNT(*) AS n FROM ${local.consent_table} WHERE phone_number = wanted_phone AND consent_type = wanted_type"

  return_table_type = jsonencode({
    columns = [{ name = "n", type = { typeKind = "INT64" } }]
  })
}

# The functions, not the agent, may read the data. Changing a function drops
# its authorization, so it is granted again with the new version.
resource "google_bigquery_dataset_access" "find_patient_reads_registry" {
  for_each = google_bigquery_routine.find_patient

  project    = var.project_id
  dataset_id = google_bigquery_dataset.patient_registry.dataset_id

  routine {
    project_id = each.value.project
    dataset_id = each.value.dataset_id
    routine_id = each.value.routine_id
  }

  lifecycle {
    replace_triggered_by = [google_bigquery_routine.find_patient[each.key].definition_body]
  }
}

resource "google_bigquery_dataset_access" "find_consent_reads_registry" {
  project    = var.project_id
  dataset_id = google_bigquery_dataset.practice_brain.dataset_id

  routine {
    project_id = google_bigquery_routine.find_consent.project
    dataset_id = google_bigquery_routine.find_consent.dataset_id
    routine_id = google_bigquery_routine.find_consent.routine_id
  }

  lifecycle {
    replace_triggered_by = [google_bigquery_routine.find_consent.definition_body]
  }
}

# The agent's only BigQuery data role: on the dataset that has no tables.
resource "google_bigquery_dataset_iam_member" "app_runtime_patient_lookup" {
  project    = var.project_id
  dataset_id = google_bigquery_dataset.patient_lookup.dataset_id
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.app_runtime.email}"
}
