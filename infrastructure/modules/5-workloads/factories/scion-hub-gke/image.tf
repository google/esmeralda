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

# Resolve Artifact Registry tag references for the Scion Hub and Cloud Run IAP proxy
# images to immutable @sha256:<digest> references at plan time so neither the GKE
# Deployment nor Cloud Run ever deploys a mutable tag directly.

locals {
  image_inputs = merge(
    {
      hub   = var.hub_image
      proxy = var.proxy_image
    },
    local.internal_tls_enabled && var.tls_proxy_image != "" ? {
      tls_proxy = var.tls_proxy_image
    } : {},
  )
  image_resolvable = {
    for k, ref in local.image_inputs : k => can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/]+/[^/]+/[^/@]+:[^/@]+$", ref))
  }

  # Pinned multi-arch Cloud SQL Auth Proxy v2.25.2 digest (used only in cloudsql storage mode).
  cloudsql_proxy_image = "gcr.io/cloud-sql-connectors/cloud-sql-proxy@sha256:825d5e4ce70d38bd0006c9eea15a6a2e2983e87b31ac6924d33e2dba56eafc9f"
}

data "google_artifact_registry_docker_image" "image" {
  for_each      = { for k, ref in local.image_inputs : k => split("/", ref) if local.image_resolvable[k] }
  project       = each.value[1]
  location      = replace(each.value[0], "-docker.pkg.dev", "")
  repository_id = each.value[2]
  image_name    = each.value[3]
}

locals {
  image_by_digest = {
    for k, ref in local.image_inputs : k => (
      local.image_resolvable[k]
      ? "${join("/", slice(split("/", ref), 0, 3))}/${split(":", split("/", ref)[3])[0]}@${split("@", data.google_artifact_registry_docker_image.image[k].name)[1]}"
      : ref
    )
  }
}
