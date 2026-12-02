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
  description = "Fully qualified resource ID of the GKE Standard cluster."
  value       = google_container_cluster.scion.id
}

output "cluster_name" {
  description = "Name of the GKE Standard cluster."
  value       = google_container_cluster.scion.name
}

output "cluster_location" {
  description = "Region or zone of the GKE Standard cluster."
  value       = google_container_cluster.scion.location
}

output "cluster_endpoint" {
  description = "Control-plane endpoint IP of the GKE Standard cluster."
  value       = google_container_cluster.scion.endpoint
}

output "cluster_ca_certificate" {
  description = "Base64-encoded cluster CA certificate."
  value       = try(google_container_cluster.scion.master_auth[0].cluster_ca_certificate, null)
  sensitive   = true
}

output "workload_identity_pool" {
  description = "Workload Identity Federation pool for the cluster (<project_id>.svc.id.goog)."
  value       = "${var.project_id}.svc.id.goog"
}

output "agent_identity_trust_domain" {
  description = "SPIFFE Agent Identity trust domain for the factory project (agents.global.org-<ORG>.system.id.goog or proj-<NUM>)."
  value       = module.trust_domain.trust_domain
}

output "system_namespace" {
  description = "Kubernetes namespace hosting the in-cluster Scion runtime broker."
  value       = var.system_namespace
}

output "runtime_namespace" {
  description = "Kubernetes namespace hosting Scion coding agent Pods and per-(team x agent) KSAs."
  value       = var.runtime_namespace
}

output "node_service_account_email" {
  description = "Least-privilege GCP Service Account email attached to GKE nodes."
  value       = google_service_account.nodes.email
}

output "broker_service_account_email" {
  description = "Workload Identity GCP Service Account email bound to KSA scion-broker in system_namespace."
  value       = google_service_account.broker.email
}

output "broker_image" {
  description = "Digest-pinned container image reference rendered into the in-cluster Scion broker Deployment."
  value       = local.broker_image_by_digest
}

output "identity_mode" {
  description = "Active Pod identity mode (spiffe, gsa, or both)."
  value       = var.identity_mode
}

output "factory_identity_spiffe_ids" {
  description = "Map of <team>/<agent> to its deterministic GKE Agent Identity SPIFFE ID (spiffe://...)."
  value       = { for k, id in local.identities : k => id.spiffe_id }
}

output "factory_identity_principals" {
  description = "Map of <team>/<agent> to its IAM principal:// form (for llm-gateway agent_principals, caller_teams, and principal_teams)."
  value       = { for k, id in local.identities : k => id.principal }
}

output "factory_identity_ksas" {
  description = "Map of <team>/<agent> to its Kubernetes ServiceAccount name in runtime_namespace."
  value       = { for k, id in local.identities : k => id.ksa_name }
}

output "gsa_to_ksa_mappings" {
  description = "Map of lowercase GSA email -> KSA name for Scion's kubernetes_service_account_mappings setting."
  value       = local.gsa_to_ksa_mappings
}

output "rendered_manifests" {
  description = "Map of ordered Kubernetes manifest filenames to their rendered YAML contents."
  value       = local.rendered_manifests
}

output "combined_manifest" {
  description = "Single multi-document YAML bundle combining all rendered Kubernetes manifests in apply order."
  value       = local.combined_manifest
}
