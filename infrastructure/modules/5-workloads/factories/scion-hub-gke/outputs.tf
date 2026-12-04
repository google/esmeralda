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

output "hub_url" {
  description = "IAP-protected external HTTPS URL of the Scion Hub (Cloud Run IAP proxy deterministic URL)."
  value       = local.hub_url
}

output "internal_hub_url" {
  description = "In-cluster ClusterIP URL for scion-broker and GKE agent Pod callbacks (https://...:8443 when internal_tls_secret_id is set; plain http://...:8080 only when internal TLS is disabled)."
  value       = local.internal_hub_url
}

output "internal_tls_enabled" {
  description = "Whether the in-pod pure-Go TLS reverse proxy sidecar (:8443 -> 127.0.0.1:8080) and Dataplane V2 NetworkPolicy are active."
  value       = local.internal_tls_enabled
}

output "hub_service_name" {
  description = "Kubernetes ClusterIP Service name for the Scion Hub in system_namespace."
  value       = kubernetes_service_v1.hub_internal.metadata[0].name
}

output "hub_proxy_service_name" {
  description = "Cloud Run IAP proxy service name in front of the GKE Scion Hub."
  value       = google_cloud_run_v2_service.proxy.name
}

output "proxy_service_name" {
  description = "Compatibility alias for hub_proxy_service_name (matches factories/scion-hub output name)."
  value       = google_cloud_run_v2_service.proxy.name
}

output "hub_ilb_service_name" {
  description = "Kubernetes Internal LoadBalancer Service name targeted by the Cloud Run IAP proxy."
  value       = kubernetes_service_v1.hub_ilb.metadata[0].name
}

output "hub_ilb_ip" {
  description = "Reserved static internal IP of the GKE Internal LoadBalancer Service on the factory subnet."
  value       = google_compute_address.hub_ilb.address
}

output "iap_audience" {
  description = "IAP JWT audience verified by the Scion Hub (/projects/<number>/locations/<region>/services/<proxy>)."
  value       = local.iap_audience
}

output "hub_service_account_name" {
  description = "Kubernetes ServiceAccount name (bound via Workload Identity to factory_hub_sa_email)."
  value       = kubernetes_service_account_v1.hub.metadata[0].name
}

output "hub_storage_mode" {
  description = "Active Hub persistence backend (pvc or cloudsql)."
  value       = var.hub_storage_mode
}

output "hub_image" {
  description = "Digest-pinned container image reference deployed on the Scion Hub Deployment."
  value       = local.image_by_digest["hub"]
}

output "proxy_image" {
  description = "Digest-pinned container image reference deployed on the Cloud Run IAP proxy."
  value       = local.image_by_digest["proxy"]
}

output "tls_proxy_image" {
  description = "Digest-pinned container image reference deployed on the in-pod TLS reverse proxy sidecar (empty when internal TLS is disabled)."
  value       = lookup(local.image_by_digest, "tls_proxy", "")
}

output "webhook_route_name" {
  description = "Name of the optional isolated POST /api/v1/webhooks/github HTTPRoute (empty when disabled)."
  value       = var.webhook_gateway_name != "" ? "scion-hub-github-webhook" : ""
}

output "factory_admin_sa_email" {
  description = "Zero-GCP-privilege headless admin service account for `esmeralda factory --auth sa` (auto-provisioned as Hub admin via admin_emails)."
  value       = google_service_account.bootstrap_admin.email
}
