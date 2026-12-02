# infrastructure/modules/5-workloads/factories/scion-hub-vm/image.tf
# Pin both images to the digest their tag points to right now (same pattern as the other workload
# modules): a tag such as :dev-latest never rolls out by itself, and the VM and Cloud Run only ever
# run an immutable digest. Images already given by digest are used as-is.
locals {
  image_inputs = {
    proxy   = var.proxy_image
    harness = var.harness_image
    shell   = var.shell_image
  }
  image_resolvable = {
    for k, ref in local.image_inputs : k => can(regex("^[a-z0-9-]+-docker\\.pkg\\.dev/[^/]+/[^/]+/[^/@]+:[^/@]+$", ref))
  }
}

data "google_artifact_registry_docker_image" "image" {
  for_each      = { for k, ref in local.image_inputs : k => split("/", ref) if local.image_resolvable[k] }
  project       = each.value[1]
  location      = replace(each.value[0], "-docker.pkg.dev", "")
  repository_id = each.value[2]
  image_name    = each.value[3]
}

locals {
  # e.g. us-central1-docker.pkg.dev/<proj>/<repo>/scion-gemini-cli@sha256:...
  image_by_digest = {
    for k, ref in local.image_inputs : k => (
      local.image_resolvable[k]
      ? "${join("/", slice(split("/", ref), 0, 3))}/${split(":", split("/", ref)[3])[0]}@${split("@", data.google_artifact_registry_docker_image.image[k].name)[1]}"
      : ref
    )
  }
}
