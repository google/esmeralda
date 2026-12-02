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

# Resolve an Artifact Registry tag for the in-cluster Scion broker image to its immutable
# @sha256:<digest> at plan time so the Deployment never deploys a mutable tag directly.

locals {
  broker_image_parts = try(
    regex(
      "^([a-z0-9-]+)-docker\\.pkg\\.dev/([^/]+)/([^/]+)/([^:@]+)(?::([^@]+))?(?:@(sha256:[a-f0-9]+))?$",
      var.broker_image,
    ),
    null,
  )
  broker_image_resolve_tag = (
    local.broker_image_parts != null && local.broker_image_parts[5] == null
  )
}

data "google_artifact_registry_docker_image" "broker" {
  count         = local.broker_image_resolve_tag ? 1 : 0
  location      = local.broker_image_parts[0]
  project       = local.broker_image_parts[1]
  repository_id = local.broker_image_parts[2]
  image_name    = "${local.broker_image_parts[3]}:${coalesce(local.broker_image_parts[4], "latest")}"
}

locals {
  broker_image_by_digest = (
    local.broker_image_resolve_tag
    ? data.google_artifact_registry_docker_image.broker[0].self_link
    : var.broker_image
  )
}
