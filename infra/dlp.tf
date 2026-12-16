# Phase 2: Cloud DLP (Sensitive Data Protection) — ADR-008.
#
# The rules for what to detect and how to transform it live here, as
# versioned Terraform resources, NEVER hardcoded in the app code. The code
# (src/guards/redaction.py) only references these templates by name;
# audit/compliance reviews this file, not every microservice.
#
# Deliberately minimal scope (Quality Bar #3 — minimum-necessary): only the
# infoTypes PearlDesk actually handles in a front desk call, not DLP's full
# catalog of ~150 infoTypes.

resource "google_data_loss_prevention_inspect_template" "pii_phi" {
  parent       = "projects/${var.project_id}/locations/global"
  display_name = "${var.app_name}-pii-phi-${var.environment}"
  description  = "Minimum infoTypes from Quality Bar #3: name, phone, DOB, email, SSN, card."

  inspect_config {
    info_types { name = "PERSON_NAME" }
    info_types { name = "PHONE_NUMBER" }
    info_types { name = "DATE_OF_BIRTH" }
    info_types { name = "US_SOCIAL_SECURITY_NUMBER" }
    info_types { name = "EMAIL_ADDRESS" }
    info_types { name = "CREDIT_CARD_NUMBER" }

    min_likelihood = "LIKELY"
  }
}

resource "google_data_loss_prevention_deidentify_template" "pii_phi" {
  parent       = "projects/${var.project_id}/locations/global"
  display_name = "${var.app_name}-pii-phi-deidentify-${var.environment}"
  description  = "Masks every detected infoType. Reversible tokenization for the PMS is a future improvement (requires Cloud KMS) — see infra/README.md."

  deidentify_config {
    info_type_transformations {
      transformations {
        primitive_transformation {
          replace_with_info_type_config = true
        }
      }
    }
  }
}
