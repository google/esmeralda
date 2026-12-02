# infrastructure/modules/5-workloads/factories/scion-reconcile/image.tf
# Pin the job image to the digest its tag points to right now (same pattern as the other workload
# modules): a tag such as :dev-latest never rolls out by itself. An image given by digest is used as-is.
locals {
  image_resolvable = can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/]+/[^/]+/[^/@]+:[^/@]+$", var.image))
  image_parts      = split("/", var.image)
}

data "google_artifact_registry_docker_image" "image" {
  count         = local.image_resolvable ? 1 : 0
  project       = local.image_parts[1]
  location      = replace(local.image_parts[0], "-docker.pkg.dev", "")
  repository_id = local.image_parts[2]
  image_name    = local.image_parts[3]
}

locals {
  # e.g. us-central1-docker.pkg.dev/<proj>/<repo>/factory-reconcile@sha256:...
  image_by_digest = (
    local.image_resolvable
    ? "${join("/", slice(local.image_parts, 0, 3))}/${split(":", local.image_parts[3])[0]}@${split("@", data.google_artifact_registry_docker_image.image[0].name)[1]}"
    : var.image
  )
}
