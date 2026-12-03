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

# Enterprise Governed GitHub MCP server on Cloud Run (internal ingress, IAM invoker auth,
# CallerGuard, Secret Manager credential injection, and Agent Registry TOOL_SPEC).

locals {
  github_policy_env = merge(
    {
      OTEL_SERVICE_NAME     = var.service_name
      ALLOWED_READ_REPOS    = join(",", var.allowed_read_repos)
      ALLOWED_WRITE_REPOS   = join(",", var.allowed_write_repos)
      DENIED_WRITE_REPOS    = join(",", var.denied_write_repos)
      ALLOW_PR_APPROVE      = var.allow_pr_approve ? "true" : "false"
      FORCE_DRAFT_PR        = var.force_draft_pr ? "true" : "false"
      GITHUB_MAX_DIFF_BYTES = tostring(var.max_diff_bytes)
      GITHUB_API_BASE_URL   = var.github_api_base_url
    },
    var.caller_tool_policy_json != "" ? { CALLER_TOOL_POLICY = var.caller_tool_policy_json } : {},
    var.github_auth_mode == "github_app" ? merge(
      {
        GITHUB_APP_ID              = var.github_app_id
        GITHUB_APP_INSTALLATION_ID = var.github_app_installation_id
      },
      length(var.github_app_scoped_repositories) > 0 ? {
        GITHUB_APP_SCOPED_REPOSITORIES = join(",", var.github_app_scoped_repositories)
      } : {},
    ) : {},
  )

  github_secret_env_vars = (
    var.github_auth_mode == "github_app"
    ? {
      GITHUB_APP_PRIVATE_KEY = {
        secret  = var.github_app_private_key_secret_id
        version = var.github_app_private_key_secret_version
      }
    }
    : var.github_auth_mode == "token"
    ? {
      GITHUB_TOKEN = {
        secret  = var.github_token_secret_id
        version = var.github_token_secret_version
      }
    }
    : {}
  )
}

# Validate auth-mode credential references at plan time so misconfigured deployments fail closed.
resource "terraform_data" "auth_contract" {
  lifecycle {
    precondition {
      condition = (
        var.github_auth_mode != "github_app" || (
          trimspace(var.github_app_id) != "" &&
          trimspace(var.github_app_installation_id) != "" &&
          trimspace(var.github_app_private_key_secret_id) != ""
        )
      )
      error_message = "github_auth_mode='github_app' requires github_app_id, github_app_installation_id, and github_app_private_key_secret_id (Secret Manager secret ID)."
    }

    precondition {
      condition     = var.github_auth_mode != "token" || trimspace(var.github_token_secret_id) != ""
      error_message = "github_auth_mode='token' requires github_token_secret_id (Secret Manager secret ID)."
    }
  }
}

module "mcp_service" {
  source = "../../services/mcp-service"

  service_name             = var.service_name
  display_name             = var.display_name
  description              = var.description
  project_id               = var.project_id
  governance_project_id    = var.governance_project_id
  region                   = var.region
  environment              = var.environment
  network_id               = var.network_id
  subnet_id                = var.subnet_id
  container_image          = var.container_image
  tools_spec_path          = var.tools_spec_path
  internal_hostname        = var.internal_hostname
  invoker_service_accounts = var.invoker_service_accounts
  custom_audiences         = var.custom_audiences
  min_instances            = var.min_instances
  max_instances            = var.max_instances
  cpu_limit                = var.cpu_limit
  memory_limit             = var.memory_limit
  otlp_endpoint            = var.otlp_endpoint
  extra_env_vars           = local.github_policy_env
  secret_env_vars          = local.github_secret_env_vars
  caller_allowlist         = var.caller_allowlist
  identity_refs            = var.identity_refs
  extra_allowed_callers    = var.extra_allowed_callers

  depends_on = [terraform_data.auth_contract]
}
