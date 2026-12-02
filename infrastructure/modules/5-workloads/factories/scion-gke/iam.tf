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

# ------------------------------------------------------------------------------
# Agent Identity trust domain & per-(team x agent) SPIFFE / WI identity wiring
# ------------------------------------------------------------------------------

module "trust_domain" {
  source = "../../../_shared/agent_identity_trust_domain"

  project_id = var.project_id
  org_id     = var.org_id
}

locals {
  enable_spiffe_identity = contains(["spiffe", "both"], var.identity_mode)
  enable_gsa_identity    = contains(["gsa", "both"], var.identity_mode)

  # Normalized per-(team x agent) catalog identities with resolved GSA emails, KSA names,
  # Workload Identity member strings, and deterministic GKE Agent Identity SPIFFE principals.
  identities = {
    for key, cfg in var.factory_identities : key => {
      team               = cfg.team
      agent              = cfg.agent
      owner_team         = cfg.owner_team
      ksa_name           = cfg.service_account_id
      gsa_email          = cfg.gsa_email != "" ? cfg.gsa_email : "${cfg.service_account_id}@${var.project_id}.iam.gserviceaccount.com"
      gsa_resource_name  = "projects/${var.project_id}/serviceAccounts/${cfg.gsa_email != "" ? cfg.gsa_email : "${cfg.service_account_id}@${var.project_id}.iam.gserviceaccount.com"}"
      wi_member          = "serviceAccount:${var.project_id}.svc.id.goog[${var.runtime_namespace}/${cfg.service_account_id}]"
      spiffe_path        = "resources/container/projects/${module.trust_domain.project_number}/locations/${local.cluster_location}/clusters/${var.cluster_name}/ns/${var.runtime_namespace}/sa/${cfg.service_account_id}"
      spiffe_id          = "spiffe://${module.trust_domain.trust_domain}/resources/container/projects/${module.trust_domain.project_number}/locations/${local.cluster_location}/clusters/${var.cluster_name}/ns/${var.runtime_namespace}/sa/${cfg.service_account_id}"
      principal          = "principal://${module.trust_domain.trust_domain}/resources/container/projects/${module.trust_domain.project_number}/locations/${local.cluster_location}/clusters/${var.cluster_name}/ns/${var.runtime_namespace}/sa/${cfg.service_account_id}"
    }
  }

  # GSA email -> KSA name mapping for Scion's kubernetes_service_account_mappings setting.
  # Keeps existing `scion start --service-account $FACTORY_SA_<AGENT>` delegation unchanged.
  gsa_to_ksa_mappings = {
    for _, id in local.identities : lower(id.gsa_email) => id.ksa_name
  }

  # Least-privilege node SA roles (never roles/editor or the default Compute Engine SA).
  node_sa_roles = [
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/monitoring.viewer",
    "roles/stackdriver.resourceMetadata.writer",
  ]

  broker_sa_roles = [
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ]
}

# ------------------------------------------------------------------------------
# Dedicated GKE node Service Account (least privilege)
# ------------------------------------------------------------------------------

resource "google_service_account" "nodes" {
  project      = var.project_id
  account_id   = "sa-scion-gke-nodes-${var.environment}"
  display_name = "Scion GKE Nodes (${var.environment})"
  description  = "Least-privilege node service account for the Scion GKE Standard cluster."
}

resource "google_project_iam_member" "nodes" {
  for_each = toset(local.node_sa_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.nodes.email}"
}

resource "google_artifact_registry_repository_iam_member" "nodes_ar_reader" {
  count = var.image_registry_project_id != "" && var.image_registry_repository != "" ? 1 : 0

  project    = var.image_registry_project_id
  location   = var.region
  repository = var.image_registry_repository
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:${google_service_account.nodes.email}"
}

# ------------------------------------------------------------------------------
# Dedicated in-cluster Scion Runtime Broker Service Account (scion-system)
# ------------------------------------------------------------------------------

resource "google_service_account" "broker" {
  project      = var.project_id
  account_id   = "sa-scion-gke-brk-${var.environment}"
  display_name = "Scion GKE Runtime Broker (${var.environment})"
  description  = "Workload Identity GSA for the in-cluster Scion Kubernetes runtime broker in ns ${var.system_namespace}."
}

resource "google_project_iam_member" "broker" {
  for_each = toset(local.broker_sa_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.broker.email}"
}

resource "google_service_account_iam_member" "broker_workload_identity_user" {
  service_account_id = google_service_account.broker.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project_id}.svc.id.goog[${var.system_namespace}/scion-broker]"

  depends_on = [google_container_cluster.scion]
}

# Stage 1 Hub VM behind Cloud Run IAP: grant the in-cluster broker GSA programmatic IAP access
# so it can present OIDC transport tokens (SCION_TRANSPORT_MODE=iap) on outbound WebSocket dials.
resource "google_iap_web_cloud_run_service_iam_member" "broker_hub_iap_access" {
  count = var.hub_proxy_service_name != "" ? 1 : 0

  project                = var.project_id
  location               = var.region
  cloud_run_service_name = var.hub_proxy_service_name
  role                   = "roles/iap.httpsResourceAccessor"
  member                 = "serviceAccount:${google_service_account.broker.email}"
}

# Allow the custom OAuth 2.0 Client ID (created once in GCP Console, supplied via
# ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID) for programmatic service-account OIDC authentication
# against the Hub's Cloud Run IAP proxy without storing any OAuth client secret in state.
resource "google_iap_settings" "broker_hub_iap_programmatic_client" {
  provider = google-beta
  count = (
    var.manage_hub_iap_programmatic_client &&
    var.hub_proxy_service_name != "" &&
    var.broker_transport_mode == "iap" &&
    var.broker_transport_audience != ""
  ) ? 1 : 0

  name = "projects/${module.trust_domain.project_number}/iap_web/cloud_run-${var.region}/services/${var.hub_proxy_service_name}"

  access_settings {
    oauth_settings {
      programmatic_clients = [var.broker_transport_audience]
    }
  }
}

# ------------------------------------------------------------------------------
# Per-(team x agent) Workload Identity bindings (I2 GSA fallback or dual mode)
# ------------------------------------------------------------------------------
# Scoped strictly to each KSA in runtime_namespace -> its matching Layer-3 GSA.
# Never grants project-wide impersonation.

resource "google_service_account_iam_member" "agent_workload_identity_user" {
  for_each = local.enable_gsa_identity ? local.identities : {}

  service_account_id = each.value.gsa_resource_name
  role               = "roles/iam.workloadIdentityUser"
  member             = each.value.wi_member

  depends_on = [google_container_cluster.scion]
}
