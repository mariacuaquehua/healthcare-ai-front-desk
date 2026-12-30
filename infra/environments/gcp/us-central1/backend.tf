terraform {
  # Remote state in GCS, so CD (GitHub Actions) and any second machine see
  # the same state, with locking built in. Partial configuration: the bucket
  # name holds the project id, so it lives in backend.hcl in this folder (gitignored,
  # copy backend.hcl.example) and is passed at init:
  #
  #   terraform -chdir=infra/environments/gcp/us-central1 init -backend-config=backend.hcl
  #
  # The bucket is created once with gcloud (README.md, "Deploy your own copy"),
  # not by this root: a backend cannot provision itself, and keeping it out
  # of this state means a `destroy` can never delete the state it runs on.
  # CI runs `init -backend=false`, so it needs neither the bucket nor creds.
  backend "gcs" {
    prefix = "healthcare-ai-front-desk/state"
  }
}
