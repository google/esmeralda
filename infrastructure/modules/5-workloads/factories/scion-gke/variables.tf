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
  description = "GCP service project ID where the GKE Autopilot cluster and role service accounts are created."
  type        = string
}

variable "region" {
  description = "GCP region for the regional GKE Autopilot cluster (must match the Shared VPC subnet region)."
  type        = string
}

variable "cluster_name" {
  description = "Name of the GKE Autopilot cluster hosting Scion coding agent Pods."
  type        = string
  default     = "gke-scion-runtime"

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
  description = "Resource ID / self-link of Esmeralda's Shared VPC workload subnet (from layer-2-networking output subnet_id)."
  type        = string
}

variable "pod_secondary_range_name" {
  description = "Optional name of the secondary IP range on the Shared VPC subnet reserved for GKE Pods. Leave null to let Autopilot allocate automatically."
  type        = string
  default     = null
}

variable "services_secondary_range_name" {
  description = "Optional name of the secondary IP range on the Shared VPC subnet reserved for GKE Services. Leave null to let Autopilot allocate automatically."
  type        = string
  default     = null
}

variable "release_channel" {
  description = "GKE release channel (RAPID, REGULAR, or STABLE)."
  type        = string
  default     = "REGULAR"

  validation {
    condition     = contains(["RAPID", "REGULAR", "STABLE"], var.release_channel)
    error_message = "release_channel must be one of RAPID, REGULAR, or STABLE."
  }
}

variable "enable_private_endpoint" {
  description = "When true, disables the public control-plane endpoint so kubectl/broker access goes strictly over private networking."
  type        = bool
  default     = false
}

variable "master_ipv4_cidr_block" {
  description = "Optional /28 CIDR block for the GKE control plane peering range. Leave null to let GKE allocate automatically."
  type        = string
  default     = null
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
  description = "Kubernetes Gateway API channel on GKE Autopilot (CHANNEL_STANDARD or CHANNEL_DISABLED)."
  type        = string
  default     = "CHANNEL_STANDARD"

  validation {
    condition     = contains(["CHANNEL_STANDARD", "CHANNEL_DISABLED"], var.gateway_api_channel)
    error_message = "gateway_api_channel must be CHANNEL_STANDARD or CHANNEL_DISABLED."
  }
}

variable "enable_secret_manager_csi" {
  description = "Enable the Secret Manager CSI provider add-on on GKE Autopilot for Scion runtime secrets."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = "Prevent accidental Terraform destruction of the GKE Autopilot cluster."
  type        = bool
  default     = true
}

variable "runtime_namespace" {
  description = "Kubernetes namespace where Scion runtime broker schedules coding agent Pods and per-role KSAs."
  type        = string
  default     = "scion-agents"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.runtime_namespace))
    error_message = "runtime_namespace must be a valid DNS-1123 Kubernetes namespace label."
  }
}

variable "role_sa_prefix" {
  description = "Prefix for module-managed per-role GCP Service Account IDs (<prefix>-<role>)."
  type        = string
  default     = "sa-scion"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,15}$", var.role_sa_prefix))
    error_message = "role_sa_prefix must be lowercase alphanumeric/hyphens and at most 16 characters so <prefix>-<role> fits GCP's 30-char limit."
  }
}

variable "factory_roles" {
  description = "Map of Scion factory roles to their Kubernetes ServiceAccount names and optional pre-existing GCP ServiceAccount emails. Each role receives a scoped roles/iam.workloadIdentityUser binding."
  type = map(object({
    ksa_name           = string
    display_name       = string
    existing_gsa_email = optional(string, null)
  }))
  default = {
    builder = {
      ksa_name     = "scion-builder"
      display_name = "Scion Factory Builder Agent"
    }
    reviewer = {
      ksa_name     = "scion-reviewer"
      display_name = "Scion Factory Reviewer Agent"
    }
    lead = {
      ksa_name     = "scion-lead"
      display_name = "Scion Factory Lead Orchestrator"
    }
    dev-tester = {
      ksa_name     = "scion-dev-tester"
      display_name = "Scion Factory Dev Tester Agent"
    }
  }

  validation {
    condition = alltrue([
      for role_key, cfg in var.factory_roles :
      can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", role_key)) &&
      can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", cfg.ksa_name))
    ])
    error_message = "Each factory_roles key and ksa_name must be a valid lowercase DNS-1123 label."
  }
}

variable "labels" {
  description = "Resource labels applied to the GKE Autopilot cluster."
  type        = map(string)
  default = {
    managed-by = "terraform"
    component  = "scion-gke-runtime"
  }
}
