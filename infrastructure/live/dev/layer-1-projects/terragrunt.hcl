# infrastructure/live/dev/layer-1-projects/terragrunt.hcl
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../modules//1-projects"
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
}

inputs = {
  billing_account        = local.env_vars.locals.billing_account
  org_id                 = local.env_vars.locals.org_id
  folder_id              = lookup(local.env_vars.locals, "folder_id", "")
  project_prefix         = local.env_vars.locals.project_prefix
  environment            = local.env_vars.locals.environment
  region                 = local.env_vars.locals.region
  byo_net_host_project   = local.env_vars.locals.byo_net_host_project
  byo_gateway_project    = local.env_vars.locals.byo_gateway_project
  byo_governance_project = local.env_vars.locals.byo_governance_project

  existing_net_host_project   = lookup(local.env_vars.locals, "existing_net_host_project", "")
  existing_gateway_project    = lookup(local.env_vars.locals, "existing_gateway_project", "")
  existing_governance_project = lookup(local.env_vars.locals, "existing_governance_project", "")

  # Optional agent factory project (env.yaml integrations.enabled contains "scion").
  enable_agent_factory = contains(try(local.env_vars.locals.integrations.enabled, []), "scion")
  factory_runtime      = try(local.env_vars.locals.integrations.scion.runtime, "vm")
  enable_factory_gke   = try(local.env_vars.locals.integrations.scion.gke.enabled, false)
}

