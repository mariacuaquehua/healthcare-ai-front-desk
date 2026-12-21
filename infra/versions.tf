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

  # Remote state in GCS, so CD (GitHub Actions) and any second machine see
  # the same state, with locking built in. Partial configuration: the bucket
  # name holds the project id, so it lives in infra/backend.hcl (gitignored,
  # copy backend.hcl.example) and is passed at init:
  #
  #   terraform -chdir=infra init -backend-config=backend.hcl
  #
  # The bucket is created once with gcloud (infra/README.md, "Remote state"),
  # not by this root: a backend cannot provision itself, and keeping it out
  # of this state means a `destroy` can never delete the state it runs on.
  # CI runs `init -backend=false`, so it needs neither the bucket nor creds.
  backend "gcs" {
    prefix = "healthcare-ai-front-desk/state"
  }
}

provider "google" {
  project               = var.project_id
  region                = var.region
  user_project_override = true
  billing_project       = var.project_id
}
