# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# IAP exposure for the in-cluster Scion Hub:
#   - Static internal IP on the Shared VPC factory subnet (layer-2 output factory_subnet_id)
#     attached to a GKE Internal LoadBalancer Service (zero external IPs, no custom DNS).
#   - Cloud Run IAP proxy (scion-hub-iap-proxy, digest-pinned, iap_enabled = true, zero
#     project roles, only IAP's service agent granted roles/run.invoker) reaching the GKE
#     ILB over Direct VPC egress (covered by Layer 2's allow-factory-gke-internal rule).
#   - Optional isolated Gateway API HTTPRoute matching ONLY POST /api/v1/webhooks/github
#     for GitHub App HMAC-SHA256 webhooks without bypassing IAP on any other Hub path.

locals {
  programmatic_clients = distinct(compact(concat(
    var.iap_programmatic_clients,
    var.transport_oidc_audience != "" ? [var.transport_oidc_audience] : [],
  )))
}

# Stable internal IP on the Shared VPC factory subnet so Cloud Run TARGET_URL is
# deterministic at plan time and survives Service/Pod replacements.
resource "google_compute_address" "hub_ilb" {
  project      = var.project_id
  region       = var.region
  name         = "${local.instance_name}-ilb-ip"
  address_type = "INTERNAL"
  subnetwork   = var.subnet_id
  purpose      = "GCE_ENDPOINT"
}

resource "kubernetes_service_v1" "hub_ilb" {
  metadata {
    name      = "scion-hub-ilb"
    namespace = var.system_namespace
    labels    = local.k8s_labels
    annotations = {
      "networking.gke.io/load-balancer-type" = "Internal"
    }
  }

  spec {
    type                    = "LoadBalancer"
    load_balancer_ip        = google_compute_address.hub_ilb.address
    external_traffic_policy = "Cluster"
    selector                = local.k8s_selector_labels

    port {
      name        = "http"
      port        = var.hub_port
      target_port = "http"
      protocol    = "TCP"
    }
  }

  # GKE's NEG controller writes cloud.google.com/neg-status (the zonal NEGs behind the internal
  # passthrough LB) after creation; without this every plan wants to remove it (0/1/0 churn). Only
  # that controller-owned key is ignored: the annotations this module sets stay managed.
  lifecycle {
    ignore_changes = [metadata[0].annotations["cloud.google.com/neg-status"]]
  }
}

# Zero-privilege proxy service account: holds no project role, only reverse-proxies HTTP.
resource "google_service_account" "proxy" {
  project      = var.project_id
  account_id   = local.proxy_sa_id
  display_name = "Scion hub GKE IAP proxy (${var.hub_name})"
  description  = "Runs the Cloud Run IAP proxy in front of the GKE Scion Hub ${local.instance_name}; holds no project role."
}

resource "google_project_service_identity" "iap" {
  provider = google-beta
  project  = var.project_id
  service  = "iap.googleapis.com"
}

resource "google_cloud_run_v2_service" "proxy" {
  project             = var.project_id
  location            = var.region
  name                = local.proxy_service
  ingress             = "INGRESS_TRAFFIC_ALL"
  iap_enabled         = true
  deletion_protection = false
  labels              = local.gcp_labels

  template {
    service_account = google_service_account.proxy.email

    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    containers {
      image = local.image_by_digest["proxy"]
      ports {
        container_port = 8080
      }
      env {
        name  = "TARGET_URL"
        value = "http://${google_compute_address.hub_ilb.address}:${var.hub_port}"
      }
      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        cpu_idle = true
      }
    }

    vpc_access {
      egress = "ALL_TRAFFIC"
      network_interfaces {
        subnetwork = var.subnet_id
      }
    }
  }

  depends_on = [kubernetes_service_v1.hub_ilb]
}

resource "google_cloud_run_v2_service_iam_member" "iap_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloud_run_v2_service.proxy.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_project_service_identity.iap.email}"
}

resource "google_iap_web_cloud_run_service_iam_member" "access" {
  for_each               = toset(var.iap_members)
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.proxy.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = each.value
}

resource "google_iap_settings" "programmatic_clients" {
  provider = google-beta
  count    = length(local.programmatic_clients) > 0 ? 1 : 0

  name = "projects/${data.google_project.factory.number}/iap_web/cloud_run-${var.region}/services/${google_cloud_run_v2_service.proxy.name}"

  access_settings {
    oauth_settings {
      programmatic_clients = local.programmatic_clients
    }
  }
}

# Optional zero-privilege transport SA (only needed when out-of-cluster brokers/agents
# connect through IAP; in-cluster GKE workloads talk directly to scion-hub.scion-system.svc).
resource "google_service_account" "transport" {
  count        = var.transport_oidc_audience != "" ? 1 : 0
  project      = var.project_id
  account_id   = local.transport_sa_id
  display_name = "Scion hub GKE IAP transport (${var.hub_name})"
  description  = "Zero-privilege transport SA impersonated by ${local.instance_name} to mint IAP OIDC tokens for remote agents."
}

resource "google_iap_web_cloud_run_service_iam_member" "transport_access" {
  count                  = var.transport_oidc_audience != "" ? 1 : 0
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.proxy.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "serviceAccount:${google_service_account.transport[0].email}"
}

resource "google_service_account_iam_member" "hub_mint_transport_tokens" {
  count              = var.transport_oidc_audience != "" ? 1 : 0
  service_account_id = google_service_account.transport[0].name
  role               = "roles/iam.serviceAccountOpenIdTokenCreator"
  member             = "serviceAccount:${var.hub_service_account_email}"
}

# Dedicated zero-GCP-privilege headless admin SA for `esmeralda factory --auth sa` (bootstrap,
# status, sync, and `start --role full` with zero browser, OAuth client secret, or Scion token).
# Included in `server.hub.admin_emails` so Scion auto-provisions it as super-admin on its first
# IAP request. Holds NO GCP project role — only IAP access on this proxy; only human/group
# `iap_members` (never agent SAs) plus self-sign (for CI/Cloud Run jobs) may sign JWTs for it.
resource "google_service_account" "bootstrap_admin" {
  project      = var.project_id
  account_id   = local.admin_sa_id
  display_name = "Scion hub GKE headless admin (${var.hub_name})"
  description  = "Zero-GCP-privilege headless admin SA for ${local.instance_name} (esmeralda factory --auth sa); holds no GCP project role."
}

resource "google_iap_web_cloud_run_service_iam_member" "bootstrap_admin_access" {
  project                = var.project_id
  location               = var.region
  cloud_run_service_name = google_cloud_run_v2_service.proxy.name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "serviceAccount:${google_service_account.bootstrap_admin.email}"
}

resource "google_service_account_iam_member" "bootstrap_admin_token_creators" {
  for_each           = toset(var.iap_members)
  service_account_id = google_service_account.bootstrap_admin.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = each.value
}

resource "google_service_account_iam_member" "bootstrap_admin_self_sign" {
  service_account_id = google_service_account.bootstrap_admin.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.bootstrap_admin.email}"
}

# Optional isolated Gateway API HTTPRoute exposing ONLY POST /api/v1/webhooks/github
# (protected by Scion Hub's HMAC-SHA256 webhook signature verifier; never exposes any
# other Hub route outside IAP).
resource "kubernetes_manifest" "github_webhook_route" {
  count = var.webhook_gateway_name != "" ? 1 : 0

  manifest = {
    apiVersion = "gateway.networking.k8s.io/v1"
    kind       = "HTTPRoute"
    metadata = {
      name      = "scion-hub-github-webhook"
      namespace = var.system_namespace
      labels    = local.k8s_labels
    }
    spec = merge(
      {
        parentRefs = [
          {
            name      = var.webhook_gateway_name
            namespace = var.webhook_gateway_namespace != "" ? var.webhook_gateway_namespace : var.system_namespace
          },
        ]
        rules = [
          {
            matches = [
              {
                method = "POST"
                path = {
                  type  = "Exact"
                  value = "/api/v1/webhooks/github"
                }
              },
            ]
            backendRefs = [
              {
                name = kubernetes_service_v1.hub_internal.metadata[0].name
                port = var.hub_port
              },
            ]
          },
        ]
      },
      length(var.webhook_hostnames) > 0 ? { hostnames = var.webhook_hostnames } : {},
    )
  }
}
