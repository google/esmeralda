# infrastructure/live/root.hcl (root configuration included by every unit via find_in_parent_folders("root.hcl"))
locals {
  env_vars    = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  region      = local.env_vars.locals.region
  prefix      = local.env_vars.locals.project_prefix
  environment = local.env_vars.locals.environment

  # Remote GCS state bucket (opt-in; defaults to local state under .local_states/ when empty):
  #   1. ESMERALDA_STATE_BUCKET env var (recommended: set in ~/.config/esmeralda/env so no real
  #      bucket or project ID is ever committed to a public repo).
  #   2. Optional env.yaml `state_bucket` override for private forks / BYO corporate buckets.
  env_state_bucket  = trimspace(get_env("ESMERALDA_STATE_BUCKET", ""))
  yaml_state_bucket = trimspace(lookup(local.env_vars.locals, "state_bucket", ""))
  state_bucket      = local.env_state_bucket != "" ? local.env_state_bucket : local.yaml_state_bucket

  # Use "gcs" when a state bucket is configured, otherwise keep the zero-friction local backend.
  backend_type = local.state_bucket != "" ? "gcs" : "local"

  # Exact provider versions (infrastructure/versions.yaml) and their committed lock file, next to it
  versions_file = find_in_parent_folders("versions.yaml")
  versions      = yamldecode(file(local.versions_file))
  provider_lock = file("${dirname(local.versions_file)}/.terraform.lock.hcl")
}

# Pin every provider to the exact version of infrastructure/versions.yaml. An _override.tf file
# replaces the root module's own requirement for each provider listed (child modules keep theirs,
# so Terraform still refuses a pin that a child module doesn't accept).
generate "provider_versions" {
  path      = "versions_override.tf"
  if_exists = "overwrite_terragrunt"
  contents  = <<EOF
terraform {
  required_providers {
%{for name, p in local.versions.providers~}
    ${name} = {
      source  = "${p.source}"
      version = "= ${p.version}"
    }
%{endfor~}
  }
}
EOF
}

# The committed infrastructure/.terraform.lock.hcl (`esmeralda lock --terraform`), written into
# the unit's working directory before init: the same versions, with their checksums.
generate "provider_lock" {
  path      = ".terraform.lock.hcl"
  if_exists = "overwrite"
  contents  = local.provider_lock
}

terraform {
  # Units never keep their own lock file: the only one is infrastructure/.terraform.lock.hcl.
  copy_terraform_lock_file = false
}

# Generate Google provider blocks automatically
generate "provider" {
  path      = "provider.tf"
  if_exists = "overwrite_terragrunt"
  contents  = <<EOF
provider "google" {
  region                = "${local.region}"
  user_project_override = true
}

provider "google-beta" {
  region                = "${local.region}"
  user_project_override = true
}
EOF
}

# Dynamic, unified state backend (GCS when ESMERALDA_STATE_BUCKET or env.yaml state_bucket is set,
# local state under .local_states/ otherwise). skip_bucket_creation = true prevents Terragrunt from
# creating or modifying a bucket owned by layer-0-cicd or a BYO corporate platform.
remote_state {
  backend = local.backend_type
  config = local.backend_type == "gcs" ? {
    bucket               = local.state_bucket
    prefix               = path_relative_to_include()
    skip_bucket_creation = true
    } : {
    path = "${get_parent_terragrunt_dir()}/.local_states/${path_relative_to_include()}/terraform.tfstate"
  }
  generate = {
    path      = "backend.tf"
    if_exists = "overwrite_terragrunt"
  }
}
