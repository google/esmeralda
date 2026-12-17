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

variable "project_id" {
  description = "GCP Project ID hosting the GKE Standard cluster (factory project)."
  type        = string
}

variable "cluster_endpoint" {
  description = "Control-plane endpoint IP/hostname of the GKE cluster (from factories/scion-gke output cluster_endpoint)."
  type        = string
}

variable "cluster_ca_certificate" {
  description = "Base64-encoded cluster CA certificate (from factories/scion-gke output cluster_ca_certificate)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "system_namespace" {
  description = "Kubernetes namespace hosting the in-cluster Scion runtime broker."
  type        = string
  default     = "scion-system"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.system_namespace))
    error_message = "system_namespace must be a valid DNS-1123 Kubernetes namespace label."
  }
}

variable "runtime_namespace" {
  description = "Kubernetes namespace where the Scion broker schedules coding agent Pods and per-(team x agent) KSAs."
  type        = string
  default     = "scion-agents"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.runtime_namespace))
    error_message = "runtime_namespace must be a valid DNS-1123 Kubernetes namespace label."
  }
}

variable "agent_quotas" {
  description = "ResourceQuota caps applied to the runtime_namespace to bound concurrent agent Pods and compute spend."
  type = object({
    max_pods        = optional(number, 8)
    requests_cpu    = optional(string, "8")
    requests_memory = optional(string, "16Gi")
    limits_cpu      = optional(string, "16")
    limits_memory   = optional(string, "32Gi")
  })
  default = {}

  validation {
    condition     = var.agent_quotas.max_pods >= 1
    error_message = "agent_quotas.max_pods must be at least 1."
  }
}

variable "agent_limit_range" {
  description = "Default per-container LimitRange requests and limits applied in runtime_namespace."
  type = object({
    default_request_cpu    = optional(string, "500m")
    default_request_memory = optional(string, "1Gi")
    default_limit_cpu      = optional(string, "2")
    default_limit_memory   = optional(string, "4Gi")
  })
  default = {}
}

variable "identity_mode" {
  description = "Pod identity mode for coding agents in runtime_namespace: \"spiffe\", \"gsa\", or \"both\"."
  type        = string
  default     = "spiffe"

  validation {
    condition     = contains(["spiffe", "gsa", "both"], var.identity_mode)
    error_message = "identity_mode must be \"spiffe\", \"gsa\", or \"both\"."
  }
}

variable "agent_identity_trust_domain" {
  description = "SPIFFE Agent Identity trust domain for the factory project (from factories/scion-gke output agent_identity_trust_domain)."
  type        = string
  default     = ""
}

variable "enable_pod_certificates" {
  description = "When true in spiffe/both mode, MutatingAdmissionPolicy also injects iam.gke.io/inject-podcertificates=true (Phase 3C mTLS)."
  type        = bool
  default     = false
}

variable "internal_ca_cert_pem" {
  description = "Esmeralda internal Root CA PEM (from layer-3-security output internal_ca_cert_pem). Published to ConfigMap/esmeralda-internal-ca in runtime_namespace and auto-mounted into managed fa-* Pods via MutatingAdmissionPolicy."
  type        = string
  default     = ""
}

variable "factory_identities" {
  description = "Catalog-compiled map of <team>/<agent> => { team, agent, owner_team, service_account_id, gsa_email? }."
  type = map(object({
    team               = string
    agent              = string
    owner_team         = string
    service_account_id = string
    gsa_email          = optional(string, "")
  }))
  default = {}

  validation {
    condition = alltrue([
      for k, cfg in var.factory_identities :
      can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", cfg.service_account_id))
    ])
    error_message = "Every factory_identities entry must have a valid DNS-1123 service_account_id (KSA name)."
  }
}

variable "broker_service_account_email" {
  description = "GCP Service Account email bound via Workload Identity to KSA scion-broker (from factories/scion-gke output broker_service_account_email)."
  type        = string
}

variable "broker_name" {
  description = "Logical name of the in-cluster Scion runtime broker."
  type        = string
  default     = "scion-gke-broker"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,38}[a-z0-9]$", var.broker_name))
    error_message = "broker_name must be lowercase alphanumeric with hyphens."
  }
}

variable "broker_id" {
  description = "Optional stable broker UUID written to settings.yaml server.broker.broker_id."
  type        = string
  default     = ""
}

variable "broker_image" {
  description = "Artifact Registry image reference for the in-cluster Scion runtime broker container (tag or @sha256: digest; tag references are resolved to an immutable digest at plan time)."
  type        = string
}

variable "agent_image_registry" {
  description = "Container image registry prefix written to broker settings.yaml and SCION_IMAGE_REGISTRY."
  type        = string
  default     = ""
}

variable "agent_harness_image" {
  description = "Optional Artifact Registry image reference for the gemini-cli agent harness (tag or @sha256: digest; tag references are resolved to an immutable digest at plan time and pinned via profiles.*.harness_overrides.gemini-cli.image)."
  type        = string
  default     = ""
}

variable "agent_shell_image" {
  description = "Optional Artifact Registry image reference for the shell harness (tag or @sha256: digest; tag references are resolved to an immutable digest at plan time and pinned via profiles.*.harness_overrides.shell.image)."
  type        = string
  default     = ""
}

variable "agent_antigravity_image" {
  description = "Optional Artifact Registry image reference for Scion's built-in antigravity harness-config (Esmeralda's scion-antigravity image: Antigravity CLI in Enterprise LLM Gateway mode behind the localhost llm-gateway proxy). Tag or @sha256: digest; tag references are resolved to an immutable digest at plan time and pinned via profiles.*.harness_overrides.antigravity.image. Empty: no override (agents can't use the antigravity harness governed)."
  type        = string
  default     = ""
}

variable "shared_dir_storage_class" {
  description = "Optional ReadWriteMany Kubernetes StorageClass for Scion project shared-dir PVCs (e.g. standard-rwx / Filestore or NFS). Empty by default so GKE never auto-provisions Filestore unless explicitly opted in."
  type        = string
  default     = ""
}

variable "shared_dir_size" {
  description = "Optional PVC storage request size when shared_dir_storage_class is set (e.g. \"10Gi\" or \"1Ti\")."
  type        = string
  default     = ""
}

variable "hub_endpoint" {
  description = "URL of the Scion Hub the in-cluster broker dials outbound over WebSocket."
  type        = string
  default     = ""
}

variable "broker_transport_mode" {
  description = "Optional Scion broker transport auth mode (\"\", \"iap\", or \"cloudrun_invoker\")."
  type        = string
  default     = ""

  validation {
    condition     = contains(["", "iap", "cloudrun_invoker"], var.broker_transport_mode)
    error_message = "broker_transport_mode must be \"\", \"iap\", or \"cloudrun_invoker\"."
  }
}

variable "broker_transport_audience" {
  description = "Optional OIDC audience for broker -> Hub transport authentication (OAuth 2.0 Client ID for IAP)."
  type        = string
  default     = ""
}

variable "broker_credentials_secret_name" {
  description = "Optional Kubernetes Secret name in system_namespace holding pre-provisioned Hub HMAC credentials."
  type        = string
  default     = ""
}

variable "broker_credentials_connection_name" {
  description = "Filename key under /home/scion/.scion/hub-credentials/<name>.json when broker_credentials_secret_name is set."
  type        = string
  default     = "default"
}

variable "broker_state_pvc_size" {
  description = "Size of the PersistentVolumeClaim backing /home/scion/.scion on the broker pod."
  type        = string
  default     = "5Gi"
}

variable "broker_cloud_logging" {
  description = "Enable Google Cloud Logging export from the in-cluster Scion runtime broker."
  type        = bool
  default     = true
}

variable "agent_telemetry" {
  description = "Enable broker-level GCP telemetry defaults in settings.yaml (Cloud Logging, Monitoring, and Trace in var.project_id, excluding agent.user.prompt) for parity with the VM hub."
  type        = bool
  default     = true
}
