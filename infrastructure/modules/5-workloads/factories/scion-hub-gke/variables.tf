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
  description = "Agent factory GCP project ID (layer-1 output factory_project_id)."
  type        = string
}

variable "region" {
  description = "Region of the factory subnet, GKE ILB, and Cloud Run IAP proxy."
  type        = string
}

variable "environment" {
  description = "Environment name (dev or prd) used in GCP resource labels."
  type        = string
}

variable "cluster_endpoint" {
  description = "Control-plane endpoint IP/hostname of the GKE Standard cluster (from factories/scion-gke output cluster_endpoint)."
  type        = string
}

variable "cluster_ca_certificate" {
  description = "Base64-encoded cluster CA certificate (from factories/scion-gke output cluster_ca_certificate)."
  type        = string
  default     = ""
  sensitive   = true
}

variable "subnet_id" {
  description = "Shared VPC factory subnet self-link/ID (layer-2 output factory_subnet_id) used by the static GKE ILB IP and the Cloud Run IAP proxy's Direct VPC egress."
  type        = string
}

variable "system_namespace" {
  description = "Kubernetes namespace hosting the Scion Hub Deployment and internal ClusterIP Service (created by factories/scion-gke-k8s)."
  type        = string
  default     = "scion-system"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.system_namespace))
    error_message = "system_namespace must be a valid DNS-1123 Kubernetes namespace label."
  }
}

variable "hub_name" {
  description = "Short Hub deployment name: names the Cloud Run IAP proxy (scion-hub-<hub_name>-iap-proxy), static ILB IP, and hub display name."
  type        = string
  default     = "gke"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,19}$", var.hub_name))
    error_message = "hub_name must start with a letter and use at most 20 lower-case letters, digits or hyphens."
  }
}

variable "hub_id" {
  description = "Optional explicit stable hub_id written to settings.yaml server.hub.hub_id and Pod annotation scion.io/hub-id. Defaults to scion-hub-<hub_name>."
  type        = string
  default     = ""
}

variable "hub_service_account_email" {
  description = "Layer-3 GCP Service Account email (factory_hub_sa_email) bound to KSA scion-hub via GKE Workload Identity."
  type        = string
}

variable "hub_image" {
  description = "Artifact Registry image reference for the Scion Hub container (tag or @sha256: digest; reuses the non-root scion-broker binary image by default, resolved to an immutable digest at plan time)."
  type        = string
}

variable "proxy_image" {
  description = "Artifact Registry image reference for the Scion Cloud Run IAP proxy (tag or @sha256: digest, resolved to an immutable digest at plan time)."
  type        = string
}

variable "agent_image_registry" {
  description = "Optional container image registry prefix written to settings.yaml image_registry."
  type        = string
  default     = ""
}

variable "hub_port" {
  description = "HTTP port the Scion Hub API and embedded Web UI listen on."
  type        = number
  default     = 8080

  validation {
    condition     = var.hub_port >= 1024 && var.hub_port <= 65535
    error_message = "hub_port must be an unprivileged TCP port between 1024 and 65535."
  }
}

variable "hub_storage_mode" {
  description = "Persistent storage backend for the Scion Hub: \"pvc\" (SQLite on a ReadWriteOnce pd-balanced PVC, lean dev default and lossless hub.db migration path) or \"cloudsql\" (Cloud SQL for PostgreSQL via IAM Auth Proxy sidecar + GCS blobs + Secret Manager for prd HA)."
  type        = string
  default     = "pvc"

  validation {
    condition     = contains(["pvc", "cloudsql"], var.hub_storage_mode)
    error_message = "hub_storage_mode must be \"pvc\" or \"cloudsql\"."
  }
}

variable "hub_pvc_size" {
  description = "Size of the PersistentVolumeClaim backing /home/scion/.scion in pvc storage mode."
  type        = string
  default     = "10Gi"
}

variable "hub_pvc_storage_class" {
  description = "Kubernetes StorageClass name for the Hub PVC in pvc mode (standard-rwo maps to pd-balanced on GKE)."
  type        = string
  default     = "standard-rwo"
}

variable "hub_replicas" {
  description = "Replica count for the scion-hub Deployment. Must be 1 in pvc mode; may be >= 1 in cloudsql mode."
  type        = number
  default     = 1

  validation {
    condition     = var.hub_replicas >= 1 && var.hub_replicas == floor(var.hub_replicas)
    error_message = "hub_replicas must be a positive integer."
  }
}

variable "cloudsql_instance_connection_name" {
  description = "Cloud SQL instance connection name (<project>:<region>:<instance>), required when hub_storage_mode is \"cloudsql\"."
  type        = string
  default     = ""

  validation {
    condition     = var.cloudsql_instance_connection_name == "" || can(regex("^[a-z0-9-]+:[a-z0-9-]+:[a-z0-9-]+$", var.cloudsql_instance_connection_name))
    error_message = "cloudsql_instance_connection_name must be empty or match <project>:<region>:<instance>."
  }
}

variable "cloudsql_db_name" {
  description = "PostgreSQL database name when hub_storage_mode is \"cloudsql\"."
  type        = string
  default     = "scion"
}

variable "cloudsql_db_user" {
  description = "Optional PostgreSQL IAM role name when hub_storage_mode is \"cloudsql\". When empty, derived from hub_service_account_email by stripping .gserviceaccount.com."
  type        = string
  default     = ""
}

variable "cloudsql_private_ip" {
  description = "When true in cloudsql mode, the Cloud SQL Auth Proxy connects over the instance's private IP (--private-ip)."
  type        = bool
  default     = true
}

variable "cloudsql_proxy_port" {
  description = "Loopback TCP port the Cloud SQL Auth Proxy listens on inside the Hub pod."
  type        = number
  default     = 5432
}

variable "hub_gcs_bucket" {
  description = "GCS bucket name for Hub blob storage (server.storage.provider = \"gcs\"), required when hub_storage_mode is \"cloudsql\"."
  type        = string
  default     = ""
}

variable "session_secret_name" {
  description = "Name of an operator-managed Kubernetes Secret in system_namespace holding the durable Hub session signing key (never stored in Terraform state or ConfigMaps)."
  type        = string
  default     = "scion-hub-session"

  validation {
    condition     = var.session_secret_name == "" || can(regex("^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$", var.session_secret_name))
    error_message = "session_secret_name must be empty or a valid Kubernetes Secret name."
  }
}

variable "session_secret_key" {
  description = "Key inside session_secret_name bound to SCION_SERVER_SESSION_SECRET via secretKeyRef."
  type        = string
  default     = "SCION_SERVER_SESSION_SECRET"
}

variable "agent_telemetry" {
  description = "Enable Hub GCP telemetry defaults (Cloud Logging/Monitoring/Trace in the factory project; prompts are always excluded)."
  type        = bool
  default     = true
}

variable "default_identity_mode" {
  description = "Hub-wide default GCP identity mode for new agents: block (fail-closed default), assign, or passthrough."
  type        = string
  default     = "block"

  validation {
    condition     = contains(["block", "assign", "passthrough"], var.default_identity_mode)
    error_message = "default_identity_mode must be block, assign, or passthrough."
  }
}

variable "default_harness_config" {
  description = "Default Scion harness configuration name."
  type        = string
  default     = "gemini-cli"
}

variable "iap_members" {
  description = "Human/group principals granted roles/iap.httpsResourceAccessor on the Cloud Run IAP proxy (user:<email> or group:<email>, sourced from ESMERALDA_FACTORY_HUB_MEMBERS, never committed)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.iap_members : can(regex("^(user|group):[^@\\s]+@[^@\\s]+$", m))])
    error_message = "iap_members entries must be user:<email> or group:<email> (no allUsers, allAuthenticatedUsers, domains, or service accounts)."
  }
}

variable "iap_programmatic_clients" {
  description = "Optional list of custom OAuth 2.0 Client IDs registered on the Hub IAP proxy for programmatic CLI access (esmeralda factory --auth iap). Supplied via user-local env vars, never committed."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.iap_programmatic_clients : can(regex("^[A-Za-z0-9._-]+$", c))])
    error_message = "iap_programmatic_clients entries must be valid OAuth 2.0 Client IDs."
  }
}

variable "trusted_proxies" {
  description = "CIDR ranges or IP addresses trusted for X-Forwarded-* headers (the factory subnet CIDR for the Cloud Run IAP proxy, plus loopback 127.0.0.1/32 and ::1/128 when an in-pod TLS terminator is added). Never include the GKE Pods CIDR so untrusted agent Pods cannot forge X-Forwarded-Proto: https."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.trusted_proxies : can(regex("^[0-9a-fA-F:.]+(/[0-9]{1,3})?$", cidr))])
    error_message = "trusted_proxies entries must be IP addresses or CIDR ranges."
  }
}

variable "agent_endpoint_override" {
  description = "Optional explicit server.hub.agent_endpoint URL (set to an https:// URL such as https://scion-hub.<system_namespace>.svc.cluster.local:8443 once fronted by an internal TLS terminator; Scion v0.4.0-preview.5 rejects plaintext non-loopback endpoints on the kubernetes runtime). Defaults to local.internal_hub_url when empty."
  type        = string
  default     = ""

  validation {
    condition     = var.agent_endpoint_override == "" || can(regex("^https?://[A-Za-z0-9._:-]+$", var.agent_endpoint_override))
    error_message = "agent_endpoint_override must be empty or a scheme://host[:port] URL without path, query, or userinfo."
  }
}

variable "transport_oidc_audience" {
  description = "Optional custom OAuth 2.0 Client ID for remote (out-of-cluster) brokers/agents reaching the Hub through IAP. Leave empty when all brokers and agents run in-cluster via internal_hub_url."
  type        = string
  default     = ""

  validation {
    condition     = var.transport_oidc_audience == "" || can(regex("^[A-Za-z0-9._-]+$", var.transport_oidc_audience))
    error_message = "transport_oidc_audience must be empty or a valid OAuth 2.0 Client ID."
  }
}

variable "webhook_gateway_name" {
  description = "Optional GKE Gateway API Gateway name to attach an isolated HTTPRoute matching ONLY POST /api/v1/webhooks/github (HMAC-SHA256 verified by Scion Hub). Empty disables the route."
  type        = string
  default     = ""

  validation {
    condition     = var.webhook_gateway_name == "" || can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.webhook_gateway_name))
    error_message = "webhook_gateway_name must be empty or a valid DNS-1123 Kubernetes resource name."
  }
}

variable "webhook_gateway_namespace" {
  description = "Namespace of webhook_gateway_name (defaults to system_namespace when empty)."
  type        = string
  default     = ""
}

variable "webhook_hostnames" {
  description = "Optional list of hostnames attached to the isolated GitHub webhook HTTPRoute."
  type        = list(string)
  default     = []
}

variable "hub_resources" {
  description = "Container CPU/memory requests and limits for the scion-hub container."
  type = object({
    requests_cpu    = optional(string, "250m")
    requests_memory = optional(string, "512Mi")
    limits_cpu      = optional(string, "1")
    limits_memory   = optional(string, "2Gi")
  })
  default = {}
}
