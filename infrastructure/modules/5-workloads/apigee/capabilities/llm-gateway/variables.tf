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

variable "org_id" {
  description = "Apigee organization ID (organizations/<org> or <org>)."
  type        = string
}

variable "apigee_env_name" {
  description = "Apigee environment name where the llm-gateway proxy is deployed."
  type        = string
}

variable "apigee_env_id" {
  description = "Apigee environment resource ID (organizations/<org>/environments/<env>)."
  type        = string
}

variable "service_account" {
  description = "Service account the deployed proxy uses to mint its southbound Google access token for Vertex AI."
  type        = string
}

variable "proxy_name" {
  description = "Name of the Apigee API proxy for agent-to-model traffic."
  type        = string
  default     = "llm-gateway"
}

variable "bundle_source_dir" {
  description = "Optional override path to the llm-gateway bundle directory."
  type        = string
  default     = null
}

variable "gateway_host" {
  description = "Host agents call the gateway on (served by Apigee through the entry point). The caller ID token audience is https://<gateway_host>."
  type        = string
  default     = "apigee.esmeralda.internal"

  validation {
    condition     = can(regex("^[a-z0-9.-]+$", var.gateway_host))
    error_message = "gateway_host must be a bare hostname (no scheme, port or path)."
  }
}

variable "allowed_callers" {
  description = "Other verified caller principals allowed to call models (service accounts, e.g. the test VM's or the factory agents' SAs): the email (or subject) of the Google ID token they send. Agents go in agent_principals."
  type        = list(string)
  default     = []
}

variable "caller_workloads" {
  description = "Optional mapping of non-agent caller principal (e.g. service account email) => workload name recorded in usage records. Merged with agent_principals into the caller_workloads KVM entry."
  type        = map(string)
  default     = {}

  validation {
    condition = alltrue([
      for principal, name in var.caller_workloads :
      !can(regex("[,=]", principal)) && can(regex("^[a-z0-9][a-z0-9-]*$", name))
    ])
    error_message = "caller_workloads keys must not contain commas or '=' and values must be workload names (lowercase letters, digits and dashes)."
  }
}

variable "agent_principals" {
  description = "Agents allowed to call models, agent name => its Agent Identity principal (principal://agents.global.<org|proj>-<n>.system.id.goog/..., the agent unit's agent_identity_principal output). The gateway verifies their unbound Agent Identity ID tokens against each trust domain's issuer, and records the agent name as the usage record's workload."
  type        = map(string)
  default     = {}

  validation {
    condition = alltrue([
      for principal in values(var.agent_principals) :
      can(regex("^principal://agents\\.global\\.(org|proj)-[0-9]+\\.system\\.id\\.goog/[^,=]+$", principal))
    ])
    error_message = "agent_principals values must be Agent Identity principals: principal://agents.global.<org|proj>-<number>.system.id.goog/<resource> (no commas or '=')."
  }

  validation {
    condition     = alltrue([for name in keys(var.agent_principals) : can(regex("^[a-z0-9][a-z0-9-]*$", name))])
    error_message = "agent_principals keys must be agent names (lowercase letters, digits and dashes)."
  }
}

variable "model_projects" {
  description = "Projects whose Vertex AI models agents may call through the gateway (the project in the request path). The proxy service account gets roles/aiplatform.user on each."
  type        = list(string)
  default     = []
}

variable "allowed_locations" {
  description = "Vertex AI locations agents may call. The southbound host is derived from the location (global -> aiplatform.googleapis.com)."
  type        = list(string)
  default     = ["us-central1", "global"]

  validation {
    condition     = alltrue([for location in var.allowed_locations : can(regex("^[a-z0-9-]+$", location))])
    error_message = "allowed_locations entries must be Vertex AI location IDs (lowercase letters, digits and dashes)."
  }
}

variable "allowed_models" {
  description = "Publisher models agents may call: exact IDs, `prefix*` patterns or `*`."
  type        = list(string)
  default     = ["gemini-*"]
}

variable "quota_tokens_per_interval" {
  description = "LLMTokenQuota per verified caller: tokens (input + output) allowed per quota_time_unit."
  type        = number
  default     = 1000000

  validation {
    condition     = var.quota_tokens_per_interval > 0
    error_message = "quota_tokens_per_interval must be positive."
  }
}

variable "quota_time_unit" {
  description = "LLMTokenQuota interval unit: minute, hour, day or month."
  type        = string
  default     = "minute"

  validation {
    condition     = contains(["minute", "hour", "day", "month"], var.quota_time_unit)
    error_message = "quota_time_unit must be one of: minute, hour, day, month."
  }
}

variable "grant_vertex_access" {
  description = "Grant roles/aiplatform.user on model_projects to the proxy service account (disable when IAM is managed elsewhere)."
  type        = bool
  default     = true
}

variable "caller_teams" {
  description = "Agent factory callers whose run origin headers are checked (JS-Validate-Run-Origin): verified principal (service account email) => the team that pays for it (its catalog principal_teams row), that team's cost centres (the first is the default) and the team that owns the agent. Callers not listed are exempt."
  type = map(object({
    team         = string
    cost_centers = list(string)
    owner_team   = optional(string, "")
  }))
  default = {}

  validation {
    condition = alltrue([
      for principal, t in var.caller_teams :
      can(regex("^[^,=/|\\s]+$", principal)) &&
      can(regex("^[a-z0-9][a-z0-9-]*$", t.team)) &&
      alltrue([for cc in t.cost_centers : can(regex("^[a-z0-9][a-z0-9-]*$", cc))]) &&
      (t.owner_team == "" || can(regex("^[a-z0-9][a-z0-9-]*$", t.owner_team)))
    ])
    error_message = "caller_teams keys must not contain commas, '=', '/', '|' or spaces; teams and cost centres must be lowercase names (letters, digits and dashes)."
  }
}

variable "run_origin_mode" {
  description = "What the gateway does with an agent factory call whose declared payer, cost centre or run headers don't match the catalog: off (no check), flag (allow, mark billing.status = rejected_would_be in the usage record) or enforce (403)."
  type        = string
  default     = "off"

  validation {
    condition     = contains(["off", "flag", "enforce"], var.run_origin_mode)
    error_message = "run_origin_mode must be one of: off, flag, enforce."
  }
}
