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

output "cluster_id" {
  description = "Fully qualified resource ID of the GKE Autopilot cluster."
  value       = google_container_cluster.scion.id
}

output "cluster_name" {
  description = "Name of the GKE Autopilot cluster."
  value       = google_container_cluster.scion.name
}

output "cluster_location" {
  description = "Region of the GKE Autopilot cluster."
  value       = google_container_cluster.scion.location
}

output "cluster_endpoint" {
  description = "Control-plane endpoint IP of the GKE Autopilot cluster."
  value       = google_container_cluster.scion.endpoint
}

output "cluster_ca_certificate" {
  description = "Base64-encoded cluster CA certificate."
  value       = try(google_container_cluster.scion.master_auth[0].cluster_ca_certificate, null)
  sensitive   = true
}

output "workload_identity_pool" {
  description = "Workload Identity pool for the cluster (<project_id>.svc.id.goog)."
  value       = "${var.project_id}.svc.id.goog"
}

output "runtime_namespace" {
  description = "Kubernetes namespace bound to the Scion factory role ServiceAccounts."
  value       = var.runtime_namespace
}

output "role_service_accounts" {
  description = "Map of factory role name (builder, reviewer, lead, dev-tester) to its resolved GCP Service Account email. Pass these emails into llm-gateway allowed_callers and Agent Registry caller grants."
  value       = local.role_gsa_emails
}

output "workload_identity_members" {
  description = "Map of factory role name to the bound Workload Identity member string (serviceAccount:<project>.svc.id.goog[<namespace>/<ksa>])."
  value       = local.role_workload_identity_members
}
