# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

variable "service_name" {
  description = "Short canonical identifier of the governed GitHub MCP service"
  type        = string
  default     = "github-mcp"
}

variable "display_name" {
  description = "Human-readable display name for logs and service account descriptions"
  type        = string
  default     = "GitHub MCP"
}

variable "description" {
  description = "Description published on the central governance Agent Registry MCP entry"
  type        = string
  default     = "Enterprise governed GitHub MCP server with least-privilege repository allowlists and server-side GitHub App installation tokens."

  validation {
    condition     = length(trimspace(var.description)) > 0 && length(var.description) <= 2048
    error_message = "description must be non-empty and at most 2048 characters."
  }
}

variable "project_id" {
  description = "GCP project ID hosting the Cloud Run MCP service and its Secret Manager secrets"
  type        = string
}

variable "governance_project_id" {
  description = "Central governance project hosting the Agent Registry"
  type        = string
}

variable "region" {
  description = "Region where the Cloud Run service is deployed"
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Active deployment environment name (dev or prd)"
  type        = string
  default     = "dev"
}

variable "network_id" {
  description = "Self-link of the Shared VPC"
  type        = string
}

variable "subnet_id" {
  description = "Self-link of the backend subnetwork inside the Shared VPC"
  type        = string
}

variable "container_image" {
  description = "Artifact Registry container image URI (resolved to an immutable @sha256 digest in mcp-service)"
  type        = string
}

variable "tools_spec_path" {
  description = "Path to apps/mcps/github-mcp/tools.json published in the central Agent Registry"
  type        = string
}

variable "internal_hostname" {
  description = "Internal entry point hostname of the GitHub MCP server (e.g. github-mcp.esmeralda.internal)"
  type        = string
}

variable "invoker_service_accounts" {
  description = "Identities granted roles/run.invoker on github-mcp (service account emails, principal://, or <unit>:<output> refs)"
  type        = list(string)
}

variable "custom_audiences" {
  description = "Optional explicit custom OIDC audiences accepted by the Cloud Run service"
  type        = list(string)
  default     = []
}

variable "min_instances" {
  description = "Minimum warm Cloud Run instances"
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "Maximum Cloud Run instances"
  type        = number
  default     = 5
}

variable "cpu_limit" {
  description = "CPU limit allocated to the container"
  type        = string
  default     = "1"
}

variable "memory_limit" {
  description = "Memory limit allocated to the container"
  type        = string
  default     = "512Mi"
}

variable "otlp_endpoint" {
  description = "OTLP collector endpoint (empty exports directly to Google Cloud Telemetry API)"
  type        = string
  default     = ""
}

variable "caller_allowlist" {
  description = "Catalog CallerGuard allowlist (policy + callers); null disables CallerGuard"
  type = object({
    policy = object({
      unmapped_caller   = string
      declared_mismatch = string
    })
    callers = list(object({
      principal    = string
      caller       = optional(string)
      team         = optional(string)
      cost_centers = optional(list(string), [])
      shared       = optional(bool, false)
    }))
  })
  default = null
}

variable "identity_refs" {
  description = "Values of <unit>:<output> references used in caller_allowlist and invoker_service_accounts"
  type        = map(string)
  default     = {}
}

variable "extra_allowed_callers" {
  description = "Additional CallerGuard principals outside the compiled catalog list"
  type = list(object({
    principal    = string
    caller       = optional(string)
    team         = optional(string)
    cost_centers = optional(list(string), [])
    shared       = optional(bool, false)
  }))
  default = []
}

# ------------------------------------------------------------------------------
# GitHub governance policy & server-side authentication variables
# ------------------------------------------------------------------------------

variable "allowed_read_repos" {
  description = "Exact owner/repo allowlist for read tools (wildcards forbidden; empty fails closed)"
  type        = list(string)
  default     = []

  validation {
    condition = alltrue([
      for r in var.allowed_read_repos : can(regex("^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$", r))
    ])
    error_message = "Every entry in allowed_read_repos must be an exact 'owner/repo' slug without wildcards."
  }
}

variable "allowed_write_repos" {
  description = "Exact owner/repo allowlist for write tools (e.g. fork repository only; empty fails closed)"
  type        = list(string)
  default     = []

  validation {
    condition = alltrue([
      for r in var.allowed_write_repos : can(regex("^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$", r))
    ])
    error_message = "Every entry in allowed_write_repos must be an exact 'owner/repo' slug without wildcards."
  }
}

variable "denied_write_repos" {
  description = "Explicit write denylist that always overrides allowed_write_repos (e.g. upstream repository)"
  type        = list(string)
  default     = ["google/esmeralda"]

  validation {
    condition = alltrue([
      for r in var.denied_write_repos : can(regex("^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$", r))
    ])
    error_message = "Every entry in denied_write_repos must be an exact 'owner/repo' slug without wildcards."
  }
}

variable "allow_pr_approve" {
  description = "Permit github_create_pr_review(event='APPROVE'). Must stay false so agents cannot self-approve PRs."
  type        = bool
  default     = false
}

variable "force_draft_pr" {
  description = "When true, github_create_pr refuses non-draft pull requests."
  type        = bool
  default     = false
}

variable "max_diff_bytes" {
  description = "Maximum UTF-8 byte size returned by github_get_pr_diff (1024..524288)"
  type        = number
  default     = 65536

  validation {
    condition     = var.max_diff_bytes >= 1024 && var.max_diff_bytes <= 524288
    error_message = "max_diff_bytes must be between 1024 and 524288."
  }
}

variable "caller_tool_policy_json" {
  description = "Optional JSON map restricting allowed tools and repos per verified CallerGuard caller"
  type        = string
  default     = ""
}

variable "github_api_base_url" {
  description = "GitHub REST API base URL (HTTPS required)"
  type        = string
  default     = "https://api.github.com"

  validation {
    condition     = can(regex("^https://[^/\\s]+", var.github_api_base_url))
    error_message = "github_api_base_url must be an https:// URL."
  }
}

variable "github_auth_mode" {
  description = "Server-side GitHub credential mode: 'github_app' (recommended), 'token' (Secret Manager PAT), or 'public_readonly'"
  type        = string
  default     = "github_app"

  validation {
    condition     = contains(["github_app", "token", "public_readonly"], var.github_auth_mode)
    error_message = "github_auth_mode must be one of: github_app, token, public_readonly."
  }
}

variable "github_app_id" {
  description = "GitHub App numeric ID (required when github_auth_mode = 'github_app')"
  type        = string
  default     = ""
}

variable "github_app_installation_id" {
  description = "GitHub App installation ID (required when github_auth_mode = 'github_app')"
  type        = string
  default     = ""
}

variable "github_app_scoped_repositories" {
  description = "Optional repository names (without owner) to scope minted GitHub App installation tokens"
  type        = list(string)
  default     = []
}

variable "github_app_private_key_secret_id" {
  description = "Secret Manager secret ID in var.project_id holding the GitHub App PEM private key (never plaintext in Terraform)"
  type        = string
  default     = ""
}

variable "github_app_private_key_secret_version" {
  description = "Secret Manager version for github_app_private_key_secret_id"
  type        = string
  default     = "latest"
}

variable "github_token_secret_id" {
  description = "Secret Manager secret ID in var.project_id holding a fallback GitHub token (when github_auth_mode = 'token')"
  type        = string
  default     = ""
}

variable "github_token_secret_version" {
  description = "Secret Manager version for github_token_secret_id"
  type        = string
  default     = "latest"
}
