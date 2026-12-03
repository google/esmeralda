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

# ====================================================================
# AGENT FACTORY GKE SHARED VPC NETWORKING (PHASE 3A — NO SWP YET)
# --------------------------------------------------------------------
# Gated by var.enable_agent_factory && var.enable_factory_gke (both off
# by default for GKE). Adds:
#   1. Secondary IP ranges (Pods + Services) on sb-esmeralda-factory-<env>
#      (attached dynamically in main.tf).
#   2. Standard GKE Shared VPC IAM bindings on the host project and
#      factory subnet for the factory project's GKE service agent and
#      Google APIs service agent (cloudservices).
#   3. Control-plane -> node and intra-cluster firewall rules scoped to
#      the factory GKE node tag, plus Pod CIDR -> Hub VM (tcp:8443) for
#      Stage 1 coexistence with the Hub VM over internal VPC TLS.
#
# Phase 3C extension hook: dedicated Secure Web Proxy (SWP), CAS CA pool,
# TLS inspection policy, and Agent Gateway resources will be added behind
# a separate Phase 3C toggle so Phase 3A preserves standard Cloud NAT
# egress without introducing fixed SWP cost.
# ====================================================================

locals {
  factory_gke_enabled = var.enable_agent_factory && var.enable_factory_gke

  factory_gke_pods_range_name     = "factory-gke-pods-${var.environment}"
  factory_gke_services_range_name = "factory-gke-services-${var.environment}"

  factory_gke_secondary_ranges = local.factory_gke_enabled ? [
    {
      range_name    = local.factory_gke_pods_range_name
      ip_cidr_range = var.factory_gke_pods_cidr
    },
    {
      range_name    = local.factory_gke_services_range_name
      ip_cidr_range = var.factory_gke_services_cidr
    },
  ] : []

  factory_project_number = local.factory_gke_enabled ? data.google_project.factory[0].number : ""
  factory_gke_service_agent_resolved = local.factory_gke_enabled ? (
    var.factory_gke_service_agent != ""
    ? var.factory_gke_service_agent
    : "service-${local.factory_project_number}@container-engine-robot.iam.gserviceaccount.com"
  ) : ""
  factory_cloudservices_sa = local.factory_gke_enabled ? "${local.factory_project_number}@cloudservices.gserviceaccount.com" : ""
}

data "google_project" "factory" {
  count      = local.factory_gke_enabled ? 1 : 0
  project_id = var.factory_project_id
}

# GKE service agent: networkUser on the factory subnet (primary + secondary ranges).
resource "google_compute_subnetwork_iam_member" "factory_gke_robot_network_user" {
  count      = local.factory_gke_enabled ? 1 : 0
  project    = var.net_host_project_id
  region     = var.region
  subnetwork = google_compute_subnetwork.factory[0].name
  role       = "roles/compute.networkUser"
  member     = "serviceAccount:${local.factory_gke_service_agent_resolved}"

  depends_on = [google_compute_shared_vpc_service_project.factory]
}

# Google APIs service agent (cloudservices): networkUser on the factory subnet so GKE Standard
# Managed Instance Groups can provision node VMs in the Shared VPC subnet.
resource "google_compute_subnetwork_iam_member" "factory_gke_cloudservices_network_user" {
  count      = local.factory_gke_enabled ? 1 : 0
  project    = var.net_host_project_id
  region     = var.region
  subnetwork = google_compute_subnetwork.factory[0].name
  role       = "roles/compute.networkUser"
  member     = "serviceAccount:${local.factory_cloudservices_sa}"

  depends_on = [google_compute_shared_vpc_service_project.factory]
}

# GKE service agent: hostServiceAgentUser on the Shared VPC host project so GKE can manage
# shared networking bindings for the service project's cluster.
resource "google_project_iam_member" "factory_gke_host_service_agent_user" {
  count   = local.factory_gke_enabled ? 1 : 0
  project = var.net_host_project_id
  role    = "roles/container.hostServiceAgentUser"
  member  = "serviceAccount:${local.factory_gke_service_agent_resolved}"

  depends_on = [google_compute_shared_vpc_service_project.factory]
}

# Private GKE control plane -> worker nodes (kubelet, admission webhooks, metrics, Dataplane V2).
resource "google_compute_firewall" "factory_gke_master_to_nodes" {
  count         = local.factory_gke_enabled ? 1 : 0
  project       = var.net_host_project_id
  name          = "allow-factory-gke-master-to-nodes-${var.environment}"
  network       = local.target_vpc_id
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = [var.factory_gke_master_cidr]
  target_tags   = [var.factory_gke_node_tag]

  allow {
    protocol = "tcp"
    ports    = ["443", "8443", "9443", "10250", "15017"]
  }
}

# Intra-cluster node-to-node and pod-to-pod traffic on the Shared VPC, scoped to factory GKE nodes.
resource "google_compute_firewall" "factory_gke_nodes_and_pods_internal" {
  count         = local.factory_gke_enabled ? 1 : 0
  project       = var.net_host_project_id
  name          = "allow-factory-gke-internal-${var.environment}"
  network       = local.target_vpc_id
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = [var.factory_subnet_cidr, var.factory_gke_pods_cidr]
  target_tags   = [var.factory_gke_node_tag]

  allow {
    protocol = "tcp"
  }
  allow {
    protocol = "udp"
  }
  allow {
    protocol = "icmp"
  }
}

# Stage 1 coexistence: allow GKE Pods (in-cluster broker and agents) to reach the Hub VM on
# tcp:8443 (internal VPC TLS terminator -> loopback :8080) alongside the Cloud Run IAP proxy.
resource "google_compute_firewall" "factory_gke_pods_to_hub" {
  count         = local.factory_gke_enabled ? 1 : 0
  project       = var.net_host_project_id
  name          = "allow-factory-gke-pods-to-hub-${var.environment}"
  network       = local.target_vpc_id
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = [var.factory_gke_pods_cidr]
  target_tags   = [var.factory_hub_tag]

  allow {
    protocol = "tcp"
    ports    = ["8443"]
  }
}
