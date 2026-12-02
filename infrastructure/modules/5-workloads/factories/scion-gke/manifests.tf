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

# Render declarative Kubernetes manifests for the GKE cluster using Terraform
# templatefile() so no extra Kubernetes provider pin is required in
# infrastructure/versions.yaml and private-endpoint clusters remain cleanly
# separable from GCP control-plane applies.

locals {
  sorted_identity_keys = sort(keys(local.identities))
  sorted_managed_ksas  = sort([for _, id in local.identities : id.ksa_name])
  sorted_gsa_keys      = sort(keys(local.gsa_to_ksa_mappings))

  manifest_namespaces_and_quotas = templatefile(
    "${path.module}/templates/01-namespaces-and-quotas.yaml.tftpl",
    {
      system_namespace  = var.system_namespace
      runtime_namespace = var.runtime_namespace
      agent_quotas      = var.agent_quotas
      agent_limit_range = var.agent_limit_range
    },
  )

  manifest_agent_service_accounts = length(local.sorted_identity_keys) > 0 ? templatefile(
    "${path.module}/templates/02-agent-service-accounts.yaml.tftpl",
    {
      runtime_namespace    = var.runtime_namespace
      identity_mode        = var.identity_mode
      enable_gsa_identity  = local.enable_gsa_identity
      sorted_identity_keys = local.sorted_identity_keys
      identities           = local.identities
    },
  ) : ""

  manifest_spiffe_admission_policy = local.enable_spiffe_identity ? templatefile(
    "${path.module}/templates/03-spiffe-admission-policy.yaml.tftpl",
    {
      runtime_namespace       = var.runtime_namespace
      trust_domain            = module.trust_domain.trust_domain
      managed_ksas            = local.sorted_managed_ksas
      enable_pod_certificates = var.enable_pod_certificates
    },
  ) : ""

  manifest_broker_rbac = templatefile(
    "${path.module}/templates/04-broker-rbac.yaml.tftpl",
    {
      system_namespace  = var.system_namespace
      runtime_namespace = var.runtime_namespace
      broker_gsa_email  = google_service_account.broker.email
    },
  )

  manifest_broker_deployment = templatefile(
    "${path.module}/templates/05-broker-deployment.yaml.tftpl",
    {
      project_id                         = var.project_id
      system_namespace                   = var.system_namespace
      runtime_namespace                  = var.runtime_namespace
      broker_name                        = var.broker_name
      broker_id                          = var.broker_id
      broker_image                       = local.broker_image_by_digest
      agent_image_registry               = var.agent_image_registry
      hub_endpoint                       = var.hub_endpoint
      broker_transport_mode              = var.broker_transport_mode
      broker_transport_audience          = var.broker_transport_audience
      broker_credentials_secret_name     = var.broker_credentials_secret_name
      broker_credentials_connection_name = var.broker_credentials_connection_name
      broker_state_pvc_size              = var.broker_state_pvc_size
      broker_cloud_logging               = var.broker_cloud_logging
      sorted_gsa_keys                    = local.sorted_gsa_keys
      gsa_to_ksa_mappings                = local.gsa_to_ksa_mappings
    },
  )

  rendered_manifests = {
    "01-namespaces-and-quotas.yaml"   = local.manifest_namespaces_and_quotas
    "02-agent-service-accounts.yaml"  = local.manifest_agent_service_accounts
    "03-spiffe-admission-policy.yaml" = local.manifest_spiffe_admission_policy
    "04-broker-rbac.yaml"             = local.manifest_broker_rbac
    "05-broker-deployment.yaml"       = local.manifest_broker_deployment
  }

  combined_manifest = join(
    "\n---\n",
    compact([
      trimspace(local.manifest_namespaces_and_quotas),
      trimspace(local.manifest_agent_service_accounts),
      trimspace(local.manifest_spiffe_admission_policy),
      trimspace(local.manifest_broker_rbac),
      trimspace(local.manifest_broker_deployment),
    ]),
  )
}
