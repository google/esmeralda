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

# Private GKE Autopilot cluster on Esmeralda's Shared VPC for the Scion GKE
# runtime broker.
#
# Autopilot enforces Shielded GKE Nodes, Workload Identity, and Dataplane V2
# (built-in eBPF NetworkPolicy enforcement) by default. Coding agent Pods run
# with `runtimeClassName: gvisor` (GKE Sandbox) and per-role Workload Identity
# bindings (builder, reviewer, lead, dev-tester).

locals {
  # Roles whose GCP Service Accounts are created by this module (when no
  # pre-existing service account email is supplied by the caller).
  managed_roles = {
    for role_key, cfg in var.factory_roles : role_key => cfg
    if cfg.existing_gsa_email == null
  }

  # Resolved GCP Service Account email for every factory role.
  role_gsa_emails = {
    for role_key, cfg in var.factory_roles : role_key => (
      cfg.existing_gsa_email != null
      ? cfg.existing_gsa_email
      : google_service_account.role[role_key].email
    )
  }

  # Resolved GCP Service Account resource name (projects/<project>/serviceAccounts/<email>).
  role_gsa_names = {
    for role_key, cfg in var.factory_roles : role_key => (
      cfg.existing_gsa_email != null
      ? "projects/${var.project_id}/serviceAccounts/${cfg.existing_gsa_email}"
      : google_service_account.role[role_key].name
    )
  }

  # Workload Identity member strings bound to each role's GCP Service Account.
  role_workload_identity_members = {
    for role_key, cfg in var.factory_roles :
    role_key => "serviceAccount:${var.project_id}.svc.id.goog[${var.runtime_namespace}/${cfg.ksa_name}]"
  }
}

resource "google_container_cluster" "scion" {
  project  = var.project_id
  name     = var.cluster_name
  location = var.region

  enable_autopilot = true

  network    = var.network_id
  subnetwork = var.subnet_id

  release_channel {
    channel = var.release_channel
  }

  # Zero external node IPs: every Autopilot node uses RFC 1918 addresses on
  # Esmeralda's Shared VPC and reaches Google APIs via Private Google Access /
  # PSC endpoints.
  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = var.enable_private_endpoint
    master_ipv4_cidr_block  = var.master_ipv4_cidr_block
  }

  # Optional explicit secondary IP ranges on the Shared VPC host subnet.
  dynamic "ip_allocation_policy" {
    for_each = (
      var.pod_secondary_range_name != null || var.services_secondary_range_name != null
    ) ? [1] : []
    content {
      cluster_secondary_range_name  = var.pod_secondary_range_name
      services_secondary_range_name = var.services_secondary_range_name
    }
  }

  # Explicit Workload Identity pool declaration (Autopilot enables it by
  # default; stating the pool makes the trust domain contract explicit).
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # Enable Kubernetes Gateway API (HTTPRoute / Gateway) on Autopilot.
  gateway_api_config {
    channel = var.gateway_api_channel
  }

  # Secret Manager CSI driver support for Scion runtime secrets.
  secret_manager_config {
    enabled = var.enable_secret_manager_csi
  }

  dynamic "master_authorized_networks_config" {
    for_each = length(var.master_authorized_networks) > 0 ? [1] : []
    content {
      dynamic "cidr_blocks" {
        for_each = var.master_authorized_networks
        content {
          cidr_block   = cidr_blocks.value.cidr_block
          display_name = cidr_blocks.value.display_name
        }
      }
    }
  }

  deletion_protection = var.deletion_protection
  resource_labels     = var.labels
}

# ------------------------------------------------------------------------------
# Per-role GCP Service Accounts and Workload Identity IAM bindings
# ------------------------------------------------------------------------------

resource "google_service_account" "role" {
  for_each = local.managed_roles

  project      = var.project_id
  account_id   = "${var.role_sa_prefix}-${each.key}"
  display_name = each.value.display_name
  description  = "Scion GKE Autopilot runtime identity for the ${each.key} role."
}

# Scoped per-KSA Workload Identity bindings (never project-wide). Each role's
# Kubernetes ServiceAccount in `var.runtime_namespace` may impersonate only its
# own GCP ServiceAccount.
resource "google_service_account_iam_member" "role_workload_identity_user" {
  for_each = var.factory_roles

  service_account_id = local.role_gsa_names[each.key]
  role               = "roles/iam.workloadIdentityUser"
  member             = local.role_workload_identity_members[each.key]

  depends_on = [google_container_cluster.scion]
}

# Minimal observability baseline for module-managed role service accounts
# (additive IAM members only; never authoritative *_iam_binding).
resource "google_project_iam_member" "role_log_writer" {
  for_each = local.managed_roles

  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.role[each.key].email}"
}

resource "google_project_iam_member" "role_metric_writer" {
  for_each = local.managed_roles

  project = var.project_id
  role    = "roles/monitoring.metricWriter"
  member  = "serviceAccount:${google_service_account.role[each.key].email}"
}
