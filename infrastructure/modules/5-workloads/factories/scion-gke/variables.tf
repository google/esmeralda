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
  description = "GCP service project ID (factory project) where the GKE Standard cluster and broker/node service accounts are created."
  type        = string
}

variable "org_id" {
  description = "Optional GCP Organization ID (from env.yaml org_id) used to derive the Agent Identity SPIFFE trust domain without a folder hierarchy lookup."
  type        = string
  default     = ""
}

variable "environment" {
  description = "Environment label (e.g., dev, prd)."
  type        = string
  default     = "dev"
}

variable "region" {
  description = "GCP region of the Shared VPC factory subnet (e.g., us-central1)."
  type        = string
  default     = "us-central1"
}

variable "cluster_location" {
  description = "Optional GKE cluster location (region such as us-central1, or a single zone such as us-central1-c for a lean zonal dev cluster). Defaults to var.region."
  type        = string
  default     = null
}

variable "cluster_name" {
  description = "Name of the GKE Standard cluster hosting the Scion Kubernetes runtime broker and coding agent Pods."
  type        = string
  default     = "gke-scion-factory"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,38}[a-z0-9]$", var.cluster_name))
    error_message = "cluster_name must be 2-40 characters, lowercase alphanumeric with hyphens, starting with a letter."
  }
}

variable "network_id" {
  description = "Resource ID / self-link of Esmeralda's Shared VPC network (from layer-2-networking output network_id)."
  type        = string
}

variable "subnet_id" {
  description = "Resource ID / self-link of the factory Shared VPC subnet (from layer-2-networking output factory_subnet_id)."
  type        = string
}

variable "pod_secondary_range_name" {
  description = "Name of the secondary IP range on the factory subnet reserved for GKE Pods (from layer-2-networking output factory_gke_pods_range_name)."
  type        = string
}

variable "services_secondary_range_name" {
  description = "Name of the secondary IP range on the factory subnet reserved for GKE Services (from layer-2-networking output factory_gke_services_range_name)."
  type        = string
}

variable "master_ipv4_cidr_block" {
  description = "/28 CIDR block for the private GKE control-plane peering range (must match layer-2-networking output factory_gke_master_cidr)."
  type        = string
  default     = "172.16.14.0/28"

  validation {
    condition     = can(cidrhost(var.master_ipv4_cidr_block, 0)) && endswith(var.master_ipv4_cidr_block, "/28")
    error_message = "master_ipv4_cidr_block must be a valid /28 IPv4 CIDR block."
  }
}

variable "node_network_tag" {
  description = "Network tag applied to GKE nodes (must match layer-2-networking output factory_gke_node_tag so control-plane and internal firewall rules apply)."
  type        = string
  default     = "factory-gke-node"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,61}[a-z0-9]$", var.node_network_tag))
    error_message = "node_network_tag must be a valid GCE network tag."
  }
}

variable "release_channel" {
  description = "GKE release channel (RAPID required for GKE 1.37+ Agent Identity and MutatingAdmissionPolicy)."
  type        = string
  default     = "RAPID"

  validation {
    condition     = contains(["RAPID", "REGULAR", "STABLE"], var.release_channel)
    error_message = "release_channel must be RAPID, REGULAR, or STABLE."
  }
}

variable "min_master_version" {
  description = "Minimum GKE control-plane version (set >= 1.37.2-gke.1042000 for GKE Agent Identity and MutatingAdmissionPolicy, or null to track the release channel default)."
  type        = string
  default     = "1.37.2-gke.1042000"
}

variable "fleet_host_project_id" {
  description = "GCP project ID that hosts the GKE Fleet membership. Defaults to var.project_id when empty."
  type        = string
  default     = ""
}

variable "enable_private_endpoint" {
  description = "When true, disables the public control-plane endpoint so kubectl access goes strictly over private networking."
  type        = bool
  default     = false
}

variable "master_authorized_networks" {
  description = "Authorized CIDR blocks allowed to reach the GKE control-plane endpoint."
  type = list(object({
    cidr_block   = string
    display_name = string
  }))
  default = []
}

variable "gateway_api_channel" {
  description = "Kubernetes Gateway API channel (CHANNEL_STANDARD or CHANNEL_DISABLED)."
  type        = string
  default     = "CHANNEL_STANDARD"

  validation {
    condition     = contains(["CHANNEL_STANDARD", "CHANNEL_DISABLED"], var.gateway_api_channel)
    error_message = "gateway_api_channel must be CHANNEL_STANDARD or CHANNEL_DISABLED."
  }
}

variable "enable_secret_manager_csi" {
  description = "Enable the Secret Manager CSI provider add-on on GKE for Scion runtime secrets."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Prevent accidental Terraform destruction of the GKE cluster (set false only for ephemeral dev spikes)."
  type        = bool
  default     = true
}

# ------------------------------------------------------------------------------
# Node pools (configurable for lean dev vs multi-team prd)
# ------------------------------------------------------------------------------

variable "system_pool" {
  description = "Node pool hosting scion-system workloads (in-cluster Scion runtime broker and cluster system components). Uses total_min/max_node_count so clusters stay bounded (lean e2-standard-2 default for dev; scale up for prd)."
  type = object({
    machine_type = optional(string, "e2-standard-2")
    min_nodes    = optional(number, 1)
    max_nodes    = optional(number, 2)
    disk_size_gb = optional(number, 50)
    disk_type    = optional(string, "pd-balanced")
    spot         = optional(bool, false)
  })
  default = {}

  validation {
    condition     = var.system_pool.min_nodes >= 1 && var.system_pool.max_nodes >= var.system_pool.min_nodes
    error_message = "system_pool requires min_nodes >= 1 and max_nodes >= min_nodes."
  }
}

variable "agent_pool" {
  description = "Dedicated tainted node pool (scion.dev/pool=agents:NoSchedule) for Scion coding agent Pods. Defaults to 0-2 total nodes for lean dev."
  type = object({
    machine_type = optional(string, "e2-standard-4")
    min_nodes    = optional(number, 0)
    max_nodes    = optional(number, 2)
    disk_size_gb = optional(number, 100)
    disk_type    = optional(string, "pd-balanced")
    spot         = optional(bool, false)
  })
  default = {}

  validation {
    condition     = var.agent_pool.min_nodes >= 0 && var.agent_pool.max_nodes >= var.agent_pool.min_nodes
    error_message = "agent_pool requires min_nodes >= 0 and max_nodes >= min_nodes."
  }
}

# ------------------------------------------------------------------------------
# Namespaces, ResourceQuota, LimitRange, and Identity Mode
# ------------------------------------------------------------------------------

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
  description = "ResourceQuota caps applied to the scion-agents namespace to bound concurrent agent Pods and compute spend (lean defaults for dev; scale up for prd)."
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
  description = "Default per-container LimitRange requests and limits applied in the scion-agents namespace."
  type = object({
    default_request_cpu    = optional(string, "500m")
    default_request_memory = optional(string, "1Gi")
    default_limit_cpu      = optional(string, "2")
    default_limit_memory   = optional(string, "4Gi")
  })
  default = {}
}

variable "identity_mode" {
  description = "Pod identity mode for coding agents in scion-agents: \"spiffe\" (GKE Agent Identity via MutatingAdmissionPolicy, recommended target), \"gsa\" (Workload Identity KSA->GSA fallback), or \"both\" (dual mode for validation spikes)."
  type        = string
  default     = "spiffe"

  validation {
    condition     = contains(["spiffe", "gsa", "both"], var.identity_mode)
    error_message = "identity_mode must be \"spiffe\", \"gsa\", or \"both\"."
  }
}

variable "enable_pod_certificates" {
  description = "When true in spiffe/both identity_mode, MutatingAdmissionPolicy also injects iam.gke.io/inject-podcertificates=true (needed for mTLS / Phase 3C Agent Gateway; kept false in Phase 3A for unbound ID tokens)."
  type        = bool
  default     = false
}

variable "factory_identities" {
  description = "Catalog-compiled map of <team>/<agent> => { team, agent, owner_team, service_account_id, gsa_email? } (matching catalog/.resolved/<env>.json factory_identities). Each entry gets a KSA in runtime_namespace, deterministic SPIFFE principal output, Scion GSA->KSA mapping, and (in gsa/both mode) a scoped roles/iam.workloadIdentityUser binding."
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

# ------------------------------------------------------------------------------
# In-cluster Scion Kubernetes runtime broker (connects outbound to Hub)
# ------------------------------------------------------------------------------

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
  description = "Optional stable broker UUID written to settings.yaml server.broker.broker_id (populated after `scion hub brokers join-token create` or left empty until registration)."
  type        = string
  default     = ""
}

variable "broker_image" {
  description = "Artifact Registry image reference for the in-cluster Scion runtime broker container (tag or @sha256: digest; tag references are resolved to an immutable digest at plan time)."
  type        = string
  default     = ""
}

variable "agent_image_registry" {
  description = "Container image registry prefix written to broker settings.yaml image_registry (e.g. us-central1-docker.pkg.dev/<cicd-project>/<repo>)."
  type        = string
  default     = ""
}

variable "image_registry_project_id" {
  description = "Optional GCP project ID hosting the Artifact Registry repository for agent and broker images (grants roles/artifactregistry.reader to the GKE node SA on image_registry_repository when both are set)."
  type        = string
  default     = ""
}

variable "image_registry_repository" {
  description = "Optional Artifact Registry repository ID holding the factory images (used with image_registry_project_id to grant scoped reader access to the GKE node SA)."
  type        = string
  default     = ""
}

variable "hub_endpoint" {
  description = "URL of the Scion Hub the in-cluster broker dials outbound over WebSocket (Stage 1: scion-hub-iac Cloud Run IAP URL)."
  type        = string
  default     = ""
}

variable "hub_proxy_service_name" {
  description = "Optional Cloud Run IAP proxy service name fronting the Scion Hub VM (from factories/scion-hub output proxy_service_name). When non-empty, grants roles/iap.httpsResourceAccessor to the broker GSA (sa-scion-gke-brk-<env>) on that Cloud Run IAP resource."
  type        = string
  default     = ""
}

variable "manage_hub_iap_programmatic_client" {
  description = "When true (default) and hub_proxy_service_name, broker_transport_mode=\"iap\", and broker_transport_audience are set, manages google_iap_settings access_settings.oauth_settings.programmatic_clients on the Hub Cloud Run IAP resource so the broker can traverse IAP with a custom OAuth 2.0 Client ID. Set false if configured out-of-band via `gcloud iap settings set`."
  type        = bool
  default     = true
}

variable "broker_transport_mode" {
  description = "Optional Scion broker transport auth mode when connecting to an IAP- or Cloud Run-protected Hub (\"\", \"iap\", or \"cloudrun_invoker\"). Sets SCION_TRANSPORT_MODE on the broker Deployment."
  type        = string
  default     = ""

  validation {
    condition     = contains(["", "iap", "cloudrun_invoker"], var.broker_transport_mode)
    error_message = "broker_transport_mode must be \"\", \"iap\", or \"cloudrun_invoker\"."
  }
}

variable "broker_transport_audience" {
  description = "Optional OIDC audience for broker transport auth (custom OAuth2 Client ID for iap mode, or Hub URL for cloudrun_invoker mode). Sets SCION_TRANSPORT_AUDIENCE on the broker Deployment."
  type        = string
  default     = ""
}

variable "broker_credentials_secret_name" {
  description = "Optional name of an out-of-band Kubernetes Secret in system_namespace containing hub-credentials JSON (mounted read-only when set). When empty, credentials written by `scion runtime-broker join` persist on the broker PVC."
  type        = string
  default     = ""
}

variable "broker_credentials_connection_name" {
  description = "Filename key (without .json) inside broker_credentials_secret_name for the Hub connection file."
  type        = string
  default     = "hub"
}

variable "broker_state_pvc_size" {
  description = "PersistentVolumeClaim size mounted at /home/scion/.scion in the broker Pod so join credentials and local broker state survive restarts."
  type        = string
  default     = "5Gi"
}

variable "broker_cloud_logging" {
  description = "Enable SCION_CLOUD_LOGGING=true on the in-cluster broker Deployment."
  type        = bool
  default     = true
}

variable "labels" {
  description = "Resource labels applied to the GKE cluster and node pools."
  type        = map(string)
  default = {
    managed-by = "terraform"
    component  = "scion-gke-runtime"
  }
}
