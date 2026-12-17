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

# Resolve Artifact Registry tags for the in-cluster Scion broker and agent harness images to
# immutable @sha256:<digest> references at plan time so GKE never pulls mutable tags directly.

locals {
  ar_image_regex = "^([a-z0-9-]+)-docker\\.pkg\\.dev/([^/]+)/([^/]+)/([^:@]+)(?::([^@]+))?(?:@(sha256:[a-f0-9]+))?$"

  broker_image_parts       = try(regex(local.ar_image_regex, var.broker_image), null)
  broker_image_resolve_tag = local.broker_image_parts != null && local.broker_image_parts[5] == null

  agent_harness_image_parts       = var.agent_harness_image != "" ? try(regex(local.ar_image_regex, var.agent_harness_image), null) : null
  agent_harness_image_resolve_tag = local.agent_harness_image_parts != null && local.agent_harness_image_parts[5] == null

  agent_shell_image_parts       = var.agent_shell_image != "" ? try(regex(local.ar_image_regex, var.agent_shell_image), null) : null
  agent_shell_image_resolve_tag = local.agent_shell_image_parts != null && local.agent_shell_image_parts[5] == null

  agent_antigravity_image_parts       = var.agent_antigravity_image != "" ? try(regex(local.ar_image_regex, var.agent_antigravity_image), null) : null
  agent_antigravity_image_resolve_tag = local.agent_antigravity_image_parts != null && local.agent_antigravity_image_parts[5] == null
}

data "google_artifact_registry_docker_image" "broker" {
  count         = local.broker_image_resolve_tag ? 1 : 0
  location      = local.broker_image_parts[0]
  project       = local.broker_image_parts[1]
  repository_id = local.broker_image_parts[2]
  image_name    = "${local.broker_image_parts[3]}:${coalesce(local.broker_image_parts[4], "latest")}"
}

data "google_artifact_registry_docker_image" "agent_harness" {
  count         = local.agent_harness_image_resolve_tag ? 1 : 0
  location      = local.agent_harness_image_parts[0]
  project       = local.agent_harness_image_parts[1]
  repository_id = local.agent_harness_image_parts[2]
  image_name    = "${local.agent_harness_image_parts[3]}:${coalesce(local.agent_harness_image_parts[4], "latest")}"
}

data "google_artifact_registry_docker_image" "agent_shell" {
  count         = local.agent_shell_image_resolve_tag ? 1 : 0
  location      = local.agent_shell_image_parts[0]
  project       = local.agent_shell_image_parts[1]
  repository_id = local.agent_shell_image_parts[2]
  image_name    = "${local.agent_shell_image_parts[3]}:${coalesce(local.agent_shell_image_parts[4], "latest")}"
}

data "google_artifact_registry_docker_image" "agent_antigravity" {
  count         = local.agent_antigravity_image_resolve_tag ? 1 : 0
  location      = local.agent_antigravity_image_parts[0]
  project       = local.agent_antigravity_image_parts[1]
  repository_id = local.agent_antigravity_image_parts[2]
  image_name    = "${local.agent_antigravity_image_parts[3]}:${coalesce(local.agent_antigravity_image_parts[4], "latest")}"
}

locals {
  broker_image_by_digest = (
    local.broker_image_resolve_tag
    ? data.google_artifact_registry_docker_image.broker[0].self_link
    : var.broker_image
  )

  agent_harness_image_by_digest = (
    local.agent_harness_image_resolve_tag
    ? data.google_artifact_registry_docker_image.agent_harness[0].self_link
    : var.agent_harness_image
  )

  agent_shell_image_by_digest = (
    local.agent_shell_image_resolve_tag
    ? data.google_artifact_registry_docker_image.agent_shell[0].self_link
    : var.agent_shell_image
  )

  agent_antigravity_image_by_digest = (
    local.agent_antigravity_image_resolve_tag
    ? data.google_artifact_registry_docker_image.agent_antigravity[0].self_link
    : var.agent_antigravity_image
  )
}
