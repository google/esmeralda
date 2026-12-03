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

output "service_uri" {
  description = "Cloud Run URI of the governed GitHub MCP server"
  value       = module.mcp_service.service_uri
}

output "service_name" {
  description = "Cloud Run service name of the governed GitHub MCP server"
  value       = module.mcp_service.service_name
}

output "registry_service_id" {
  description = "Agent Registry service ID in the governance project"
  value       = module.mcp_service.registry_service_id
}

output "service_account_email" {
  description = "Dedicated per-service Cloud Run workload service account email"
  value       = module.mcp_service.service_account_email
}

output "caller_guard" {
  description = "Whether CallerGuard (ESMERALDA_CALLER_ALLOWLIST) is enabled"
  value       = module.mcp_service.caller_guard
}

output "auth_mode" {
  description = "Active server-side GitHub authentication mode"
  value       = var.github_auth_mode
}

output "allowed_read_repos" {
  description = "Configured read repository allowlist"
  value       = var.allowed_read_repos
}

output "allowed_write_repos" {
  description = "Configured write repository allowlist"
  value       = var.allowed_write_repos
}

output "allow_pr_approve" {
  description = "Whether PR approval via github_create_pr_review is permitted (default false)"
  value       = var.allow_pr_approve
}
