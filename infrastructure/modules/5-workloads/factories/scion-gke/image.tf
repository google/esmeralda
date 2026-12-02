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

# Resolve an Artifact Registry tag reference for the in-cluster broker container
# to an immutable @sha256: digest at plan time (same pattern as scion-hub-vm/image.tf).
# References already pinned by digest (or empty) are used as-is.
locals {
  broker_image_resolvable = can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/]+/[^/]+/[^/@]+:[^/@]+$", var.broker_image))
  broker_image_parts      = local.broker_image_resolvable ? split("/", var.broker_image) : []
}

data "google_artifact_registry_docker_image" "broker" {
  count         = local.broker_image_resolvable ? 1 : 0
  project       = local.broker_image_parts[1]
  location      = replace(local.broker_image_parts[0], "-docker.pkg.dev", "")
  repository_id = local.broker_image_parts[2]
  image_name    = local.broker_image_parts[3]
}

locals {
  broker_image_by_digest = (
    local.broker_image_resolvable
    ? "${join("/", slice(local.broker_image_parts, 0, 3))}/${split(":", local.broker_image_parts[3])[0]}@${split("@", data.google_artifact_registry_docker_image.broker[0].name)[1]}"
    : var.broker_image
  )
}
