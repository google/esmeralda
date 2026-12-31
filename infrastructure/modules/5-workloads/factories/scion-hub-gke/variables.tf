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
  description = "Optional explicit stable hub_id written to settings.yaml server.hub.hub_id. Omitted in pvc mode when empty so Scion Hub reads /home/scion/.scion/hub-id from the PVC (preserving hub-scoped secrets across VM -> GKE cutover); defaults to scion-hub-<hub_name> in cloudsql HA mode."
  type        = string
  default     = ""
}

variable "hub_launch_timeout" {
  description = "Whole-launch budget for asynchronous agent creates written to settings.yaml server.hub.launch_timeout (Go duration, >= 30s; default \"15m\" to cover cold GKE agent-pool scale-up and image pulls)."
  type        = string
  default     = "15m"

  validation {
    condition     = can(regex("^[0-9]+(s|m|h)$", var.hub_launch_timeout))
    error_message = "hub_launch_timeout must be a Go duration such as \"15m\" or \"600s\"."
  }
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

variable "tls_proxy_image" {
  description = "Artifact Registry image reference for the pure-Go in-pod TLS reverse proxy sidecar (scion-hub-tls-proxy; tag or @sha256: digest, resolved to an immutable digest at plan time). Required when internal_tls_secret_id is set."
  type        = string
  default     = ""
}

variable "internal_tls_secret_id" {
  description = "Optional Layer-3 Secret Manager secret ID (factory_hub_tls_secret_id, format projects/<project>/secrets/<name>) holding the JSON leaf+CA cert and private key for in-cluster TLS (:8443 -> 127.0.0.1:8080) mounted via GKE Secret Manager CSI."
  type        = string
  default     = ""

  validation {
    condition     = var.internal_tls_secret_id == "" || can(regex("^projects/[a-z0-9-]+/secrets/[A-Za-z0-9_-]+$", var.internal_tls_secret_id))
    error_message = "internal_tls_secret_id must be empty or match projects/<project>/secrets/<secret_id>."
  }
}

variable "hub_tls_port" {
  description = "Internal HTTPS port exposed by the tls-proxy sidecar and ClusterIP Service/scion-hub when internal_tls_secret_id is set."
  type        = number
  default     = 8443

  validation {
    condition     = var.hub_tls_port >= 1024 && var.hub_tls_port <= 65535
    error_message = "hub_tls_port must be an unprivileged TCP port between 1024 and 65535."
  }
}

variable "tls_proxy_health_port" {
  description = "Plain-HTTP /healthz probe port exposed by the tls-proxy sidecar for kubelet readiness/liveness checks (blocked from cross-Pod ingress by NetworkPolicy)."
  type        = number
  default     = 8444

  validation {
    condition     = var.tls_proxy_health_port >= 1024 && var.tls_proxy_health_port <= 65535
    error_message = "tls_proxy_health_port must be an unprivileged TCP port between 1024 and 65535."
  }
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
  description = "CIDR ranges or IP addresses trusted for X-Forwarded-* headers (the factory subnet CIDR for the Cloud Run IAP proxy; loopback 127.0.0.1/32 and ::1/128 are appended automatically when internal_tls_secret_id is set). Never include the GKE Pods CIDR so untrusted agent Pods cannot forge X-Forwarded-Proto: https."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.trusted_proxies : can(regex("^[0-9a-fA-F:.]+(/[0-9]{1,3})?$", cidr))])
    error_message = "trusted_proxies entries must be IP addresses or CIDR ranges."
  }
}

variable "iap_proxy_source_cidrs" {
  description = "CIDR ranges permitted by Dataplane V2 NetworkPolicy to reach plaintext Hub HTTP :8080 (Cloud Run IAP proxy Direct VPC egress and GKE node SNAT on the factory subnet). Defaults to var.trusted_proxies when empty; never include GKE Pod CIDRs."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.iap_proxy_source_cidrs : can(regex("^[0-9.]+(/[0-9]{1,2})?$", cidr))])
    error_message = "iap_proxy_source_cidrs entries must be IPv4 addresses or CIDRs."
  }
}

variable "webhook_source_cidrs" {
  description = "Optional proxy-only subnet IPv4 CIDRs permitted by NetworkPolicy to reach :8080 when webhook_gateway_name is set."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.webhook_source_cidrs : can(regex("^[0-9.]+(/[0-9]{1,2})?$", cidr))])
    error_message = "webhook_source_cidrs entries must be IPv4 addresses or CIDRs."
  }
}

variable "agent_endpoint_override" {
  description = "Optional explicit server.hub.agent_endpoint URL. Defaults to https://scion-hub.<system_namespace>.svc.cluster.local:<hub_tls_port> when internal_tls_secret_id is set (required by Scion v0.4.0-preview.5 on the kubernetes runtime)."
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

variable "tls_proxy_resources" {
  description = "Container CPU/memory requests and limits for the pure-Go tls-proxy sidecar container."
  type = object({
    requests_cpu    = optional(string, "25m")
    requests_memory = optional(string, "32Mi")
    limits_cpu      = optional(string, "250m")
    limits_memory   = optional(string, "128Mi")
  })
  default = {}
}
