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

# Phase 3A: Private GKE Standard cluster on Esmeralda's Shared VPC for the Scion
# Kubernetes runtime broker (NO Secure Web Proxy / NO Agent Gateway / NO Ambient
# networking yet — those are added in Phase 3C).
#
# Key design properties:
#   - GKE Standard on the RAPID release channel (min_master_version >= 1.37.2)
#     with Dataplane V2, Workload Identity Federation, and Fleet membership.
#   - Two dedicated Shielded COS node pools:
#       * `system`: hosts scion-system (in-cluster Scion runtime broker).
#       * `agents`: tainted (scion.dev/pool=agents:NoSchedule), scales 0..N
#         total nodes (default 0-2 in dev) so idle clusters cost zero agent nodes.
#   - No legacy Envoy sidecar, no gVisor RuntimeClass (incompatible with future
#     Phase 3C ambient networking), and no legacy role-based service accounts.

locals {
  cluster_location = coalesce(var.cluster_location, var.region)
  fleet_project    = var.fleet_host_project_id != "" ? var.fleet_host_project_id : var.project_id
  cluster_labels = merge(var.labels, {
    env = var.environment
  })
}

resource "google_container_cluster" "scion" {
  project  = var.project_id
  name     = var.cluster_name
  location = local.cluster_location

  # Manage dedicated node pools explicitly rather than a default pool (GKE >= 1.36.4 supports
  # creating node-pool-less clusters directly by setting initial_node_count = 0).
  initial_node_count = 0

  network    = var.network_id
  subnetwork = var.subnet_id

  release_channel {
    channel = var.release_channel
  }

  min_master_version = var.min_master_version

  # Dataplane V2 (eBPF datapath + native NetworkPolicy enforcement).
  datapath_provider = "ADVANCED_DATAPATH"

  # VPC-native alias IP allocation on the Shared VPC factory subnet's secondary ranges.
  networking_mode = "VPC_NATIVE"
  ip_allocation_policy {
    cluster_secondary_range_name  = var.pod_secondary_range_name
    services_secondary_range_name = var.services_secondary_range_name
  }

  # Private nodes only (zero external node IPs); outbound egress uses the Shared VPC
  # Cloud NAT in Phase 3A (replaced by dedicated SWP + Agent Gateway in Phase 3C).
  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = var.enable_private_endpoint
    master_ipv4_cidr_block  = var.master_ipv4_cidr_block
  }

  # Workload Identity Federation pool (required for both SPIFFE Agent Identity and GSA fallback).
  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # GKE Fleet membership (prerequisite for GKE Agent Identity and Phase 3C governance).
  fleet {
    project = local.fleet_project
  }

  # Kubernetes Gateway API CRDs (prereq for Phase 3C egress/ingress and Stage 2 Hub ingress).
  gateway_api_config {
    channel = var.gateway_api_channel
  }

  # Secret Manager CSI provider add-on for Scion runtime secrets.
  secret_manager_config {
    enabled = var.enable_secret_manager_csi
  }

  enable_shielded_nodes = true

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
  resource_labels     = local.cluster_labels
}

# ------------------------------------------------------------------------------
# System node pool (scion-system: in-cluster Scion runtime broker & add-ons)
# ------------------------------------------------------------------------------

resource "google_container_node_pool" "system" {
  project  = var.project_id
  name     = "system"
  location = local.cluster_location
  cluster  = google_container_cluster.scion.name

  autoscaling {
    total_min_node_count = var.system_pool.min_nodes
    total_max_node_count = var.system_pool.max_nodes
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type    = var.system_pool.machine_type
    disk_size_gb    = var.system_pool.disk_size_gb
    disk_type       = var.system_pool.disk_type
    spot            = var.system_pool.spot
    image_type      = "COS_CONTAINERD"
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    labels = merge(local.cluster_labels, {
      "scion.dev/pool" = "system"
    })
    tags = [var.node_network_tag]

    # Route Pod metadata requests through the GKE Metadata Server (blocks node metadata).
    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}

# ------------------------------------------------------------------------------
# Dedicated agent node pool (scion-agents: scales from 0, isolated by taint)
# ------------------------------------------------------------------------------

resource "google_container_node_pool" "agents" {
  project  = var.project_id
  name     = "agents"
  location = local.cluster_location
  cluster  = google_container_cluster.scion.name

  autoscaling {
    total_min_node_count = var.agent_pool.min_nodes
    total_max_node_count = var.agent_pool.max_nodes
  }

  management {
    auto_repair  = true
    auto_upgrade = true
  }

  node_config {
    machine_type    = var.agent_pool.machine_type
    disk_size_gb    = var.agent_pool.disk_size_gb
    disk_type       = var.agent_pool.disk_type
    spot            = var.agent_pool.spot
    image_type      = "COS_CONTAINERD"
    service_account = google_service_account.nodes.email
    oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]

    labels = merge(local.cluster_labels, {
      "scion.dev/pool" = "agents"
    })
    tags = [var.node_network_tag]

    taint {
      key    = "scion.dev/pool"
      value  = "agents"
      effect = "NO_SCHEDULE"
    }

    # Route Pod metadata requests through the GKE Metadata Server (required for both
    # GKE Agent Identity SPIFFE tokens and Workload Identity GSA fallback).
    workload_metadata_config {
      mode = "GKE_METADATA"
    }

    shielded_instance_config {
      enable_secure_boot          = true
      enable_integrity_monitoring = true
    }

    metadata = {
      disable-legacy-endpoints = "true"
    }
  }
}
