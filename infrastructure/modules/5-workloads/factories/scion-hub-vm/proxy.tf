# infrastructure/modules/5-workloads/factories/scion-hub-vm/proxy.tf
#
# Cloud Run IAP proxy in front of the hub VM (Scion extras/cloudrun-iap-proxy, built by Cloud Build
# into the layer-0 repository): IAP is enabled on the service itself, the only invoker is the IAP
# service agent (never allUsers), and Direct VPC egress on the factory subnet reaches the VM's
# internal IP on tcp:8080 (layer-2 firewall rule on the hub's network tag).

# Its own identity, with no project role: it only reverse-proxies HTTP to the VM.
resource "google_service_account" "proxy" {
  project      = var.project_id
  account_id   = local.proxy_sa_id
  display_name = "Scion hub IAP proxy (${var.hub_name})"
  description  = "Runs the Cloud Run IAP proxy of the agent factory hub ${local.instance_name}; holds no project role."
}

# IAP's service agent (service-<number>@gcp-sa-iap.iam.gserviceaccount.com) must exist before it can
# be granted run.invoker on a project where IAP was never used.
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
  labels              = local.labels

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
        value = "http://${google_compute_address.hub.address}:8080"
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

# Dedicated zero-privilege transport SA (server.auth.transport.platform_auth_sa): Scion isolates
# this account so it is never provisioned as a Hub user; the Hub VM impersonates it solely to mint
# OIDC ID tokens for remote agents (e.g. GKE Pods) calling back to the Hub through IAP.
resource "google_service_account" "transport" {
  count        = var.transport_oidc_audience != "" ? 1 : 0
  project      = var.project_id
  account_id   = local.transport_sa_id
  display_name = "Scion hub IAP transport (${var.hub_name})"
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
  display_name = "Scion hub headless admin (${var.hub_name})"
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
