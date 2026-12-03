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

output "system_namespace" {
  description = "Kubernetes namespace hosting the in-cluster Scion runtime broker."
  value       = kubernetes_namespace_v1.system.metadata[0].name
}

output "runtime_namespace" {
  description = "Kubernetes namespace hosting Scion coding agent Pods and per-(team x agent) KSAs."
  value       = kubernetes_namespace_v1.agents.metadata[0].name
}

output "broker_deployment_name" {
  description = "Name of the in-cluster Scion runtime broker Deployment in system_namespace."
  value       = kubernetes_deployment_v1.broker.metadata[0].name
}

output "broker_image" {
  description = "Digest-pinned container image reference deployed on the in-cluster Scion runtime broker."
  value       = local.broker_image_by_digest
}

output "agent_harness_image" {
  description = "Digest-pinned gemini-cli harness image reference configured in broker harness_overrides (empty when unset)."
  value       = local.agent_harness_image_by_digest
}

output "agent_shell_image" {
  description = "Digest-pinned shell harness image reference configured in broker harness_overrides (empty when unset)."
  value       = local.agent_shell_image_by_digest
}

output "managed_agent_ksas" {
  description = "Sorted list of per-(team x agent) Kubernetes ServiceAccounts managed in runtime_namespace."
  value       = local.managed_ksas
}

output "admission_policy_name" {
  description = "Name of the MutatingAdmissionPolicy stamping SPIFFE identity and internal CA onto managed fa-* Pods (empty when disabled)."
  value       = local.enable_admission_policy ? "${var.runtime_namespace}-spiffe-identity" : ""
}
