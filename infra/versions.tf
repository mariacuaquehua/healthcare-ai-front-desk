terraform {
  required_version = ">= 1.7.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.40"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # Remote state is recommended for team/CI use. Uncomment and fill in once
  # the bootstrap bucket exists (create it once by hand or via a separate
  # "bootstrap" Terraform root, since a backend can't provision itself).
  #
  # backend "gcs" {
  #   bucket = "REPLACE_WITH_TF_STATE_BUCKET"
  #   prefix = "healthcare-ai-front-desk/state"
  # }
}

provider "google" {
  project               = var.project_id
  region                = var.region
  user_project_override = true
  billing_project       = var.project_id
}
