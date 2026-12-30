# Practice Brain retrieval: Vertex AI Search, which replaced BigQuery Vector
# Search. One structured document per approved chunk (practice_id, version_id,
# source_uri, chunk_text), written by the ingest job.
#
# The practice_brain_embeddings table in bigquery.tf is no longer read or
# written. It stays until the new search is verified, then can be removed.

resource "google_discovery_engine_data_store" "practice_brain" {
  project           = var.project_id
  location          = "global"
  data_store_id     = "${var.app_name}-${var.environment}"
  display_name      = "Practice Brain (${var.environment})"
  industry_vertical = "GENERIC"
  content_config    = "NO_CONTENT"
  solution_types    = ["SOLUTION_TYPE_SEARCH"]

  # The schema below is the default schema.
  skip_default_schema_creation = true

  depends_on = [google_project_service.required]
}

# Declared instead of auto-detected: a search filter on a field that is not
# indexable fails, and the practice and version filters are what keep one
# practice's answers away from another's callers.
resource "google_discovery_engine_schema" "practice_brain" {
  project       = var.project_id
  location      = google_discovery_engine_data_store.practice_brain.location
  data_store_id = google_discovery_engine_data_store.practice_brain.data_store_id
  schema_id     = "default_schema"

  json_schema = jsonencode({
    "$schema" = "https://json-schema.org/draft/2020-12/schema"
    type      = "object"
    properties = {
      practice_id = { type = "string", indexable = true, retrievable = true }
      version_id  = { type = "string", indexable = true, retrievable = true }
      source_uri  = { type = "string", retrievable = true }
      chunk_text  = { type = "string", searchable = true, retrievable = true }
    }
  })
}
