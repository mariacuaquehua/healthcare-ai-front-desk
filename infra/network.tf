# ADR-020: public edge (Load Balancer + Cloud Armor) in front of Cloud Run.
#
# DISABLED BY DEFAULT (enable_public_edge = false): nothing in this file is
# created unless you turn it on, and it has never been applied. Today the
# service is private and reached only through IAM (ADR-023), which costs
# nothing. Enable this edge when a real external caller exists — the Post-MVP
# telephony webhook — not before: the forwarding rule and the Cloud Armor
# policy cost roughly USD 20–25/month even with no traffic.
#
# Why this shape and not "put everything in a private VPC" (the AWS instinct):
# in AWS almost everything lives inside your VPC. In GCP, Cloud Run and the
# managed services used here (BigQuery, Vertex AI, Secret Manager, DLP) do NOT
# run inside any VPC — they are Google multi-tenant APIs protected by IAM, not
# by network isolation. What you CAN control is the ENTRY PATH: nobody calls
# the *.run.app URL directly; everything goes through an HTTPS Load Balancer
# with Cloud Armor (rate limiting + preconfigured WAF rules) in front.
#
# Before enabling it:
#   1. Add "compute.googleapis.com" to local.required_apis in apis.tf.
#   2. Set domain_name to a domain you control and point its DNS A record at
#      the address in the lb_ip_address output (the managed certificate only
#      provisions once DNS resolves).
#   3. Restrict Cloud Run ingress in cloud_run.tf to
#      INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER, so *.run.app is no longer
#      reachable directly.
#   4. Decide who may invoke the service. A Load Balancer does not
#      authenticate callers, so a public edge means granting roles/run.invoker
#      to allUsers (reversing ADR-023) and relying on app-layer auth —
#      webhook signature verification — which is not built yet
#      (docs/KNOWN_GAPS.md §6). Without it, do not enable this edge.

locals {
  public_edge_count = var.enable_public_edge ? 1 : 0
  https_edge_count  = var.enable_public_edge && var.domain_name != "" ? 1 : 0
}

resource "google_compute_network" "vpc" {
  count = local.public_edge_count

  project                 = var.project_id
  name                    = "${var.app_name}-vpc-${var.environment}"
  auto_create_subnetworks = false
  description             = "Project VPC — today it only backs the Load Balancer; there are no private-IP resources yet (see the Serverless VPC Access connector note below)."
}

resource "google_compute_subnetwork" "primary" {
  count = local.public_edge_count

  project       = var.project_id
  name          = "${var.app_name}-subnet-${var.environment}"
  network       = google_compute_network.vpc[0].id
  region        = var.region
  ip_cidr_range = "10.10.0.0/24"

  # Enables Private Google Access for when something in this subnet (e.g. a
  # Serverless VPC Access connector) needs to call Google APIs without going
  # out to the public internet.
  private_ip_google_access = true
}

# NOTE (explicit decision, not an omission): no Serverless VPC Access
# connector is created. It only makes sense when Cloud Run needs to reach a
# resource with a PRIVATE IP inside this VPC (e.g. Cloud SQL). No such
# resource exists — BigQuery and Vertex AI are called as Google APIs, not as
# something "inside" the VPC. Adding it now would be complexity with no real
# consumer (YAGNI). If a private-IP resource is added later, add the
# connector then, using this same subnet.

# --- Cloud Armor: what actually filters abusive public traffic ---
# Rate limiting + preconfigured (OWASP) rules — this protects against the
# real INC-131 scenario (cost abuse) at the edge, before a single request
# reaches the container.
resource "google_compute_security_policy" "edge" {
  count = local.public_edge_count

  project     = var.project_id
  name        = "${var.app_name}-edge-policy-${var.environment}"
  description = "Rate limiting + preconfigured WAF rules in front of the public edge."

  # Per-IP rate limit: a conservative threshold suited to a portfolio demo,
  # not to real production traffic.
  rule {
    action   = "rate_based_ban"
    priority = 1000
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 60
        interval_sec = 60
      }
      ban_duration_sec = 300
    }
    description = "At most 60 requests/min per IP; 5-minute ban when exceeded."
  }

  # Preconfigured rule: blocks the most common SQL injection patterns.
  rule {
    action   = "deny(403)"
    priority = 2000
    match {
      expr {
        expression = "evaluatePreconfiguredExpr('sqli-stable')"
      }
    }
    description = "Blocks known SQL injection patterns (Google-managed rule)."
  }

  # Default rule: allow (the real filtering happens in the higher-priority
  # rules above).
  rule {
    action   = "allow"
    priority = 2147483647
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    description = "Default rule, required by the API."
  }
}

# --- Serverless NEG: the bridge between the Load Balancer and Cloud Run ---
resource "google_compute_region_network_endpoint_group" "cloud_run_neg" {
  count = local.public_edge_count

  project               = var.project_id
  name                  = "${var.app_name}-neg-${var.environment}"
  network_endpoint_type = "SERVERLESS"
  region                = var.region

  cloud_run {
    service = google_cloud_run_v2_service.app.name
  }
}

resource "google_compute_backend_service" "app" {
  count = local.public_edge_count

  project               = var.project_id
  name                  = "${var.app_name}-backend-${var.environment}"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  security_policy       = google_compute_security_policy.edge[0].id

  backend {
    group = google_compute_region_network_endpoint_group.cloud_run_neg[0].id
  }
}

resource "google_compute_url_map" "app" {
  count = local.public_edge_count

  project         = var.project_id
  name            = "${var.app_name}-urlmap-${var.environment}"
  default_service = google_compute_backend_service.app[0].id
}

# Google-managed certificate, HTTPS proxy, static IP and forwarding rule —
# only created when a real domain is supplied (HTTPS needs one).
resource "google_compute_managed_ssl_certificate" "app" {
  count = local.https_edge_count

  project = var.project_id
  name    = "${var.app_name}-cert-${var.environment}"

  managed {
    domains = [var.domain_name]
  }
}

resource "google_compute_target_https_proxy" "app" {
  count = local.https_edge_count

  project          = var.project_id
  name             = "${var.app_name}-https-proxy-${var.environment}"
  url_map          = google_compute_url_map.app[0].id
  ssl_certificates = [google_compute_managed_ssl_certificate.app[0].id]
}

resource "google_compute_global_address" "app" {
  count = local.https_edge_count

  project = var.project_id
  name    = "${var.app_name}-lb-ip-${var.environment}"
}

resource "google_compute_global_forwarding_rule" "app_https" {
  count = local.https_edge_count

  project               = var.project_id
  name                  = "${var.app_name}-fwd-https-${var.environment}"
  target                = google_compute_target_https_proxy.app[0].id
  port_range            = "443"
  ip_address            = google_compute_global_address.app[0].id
  load_balancing_scheme = "EXTERNAL_MANAGED"
}
