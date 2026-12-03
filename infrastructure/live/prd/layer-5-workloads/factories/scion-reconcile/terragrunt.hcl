# infrastructure/live/prd/layer-5-workloads/factories/scion-reconcile/terragrunt.hcl
# Layer 5 daily agent factory run reconciliation (env.yaml integrations.scion.reconcile, with the
# Terraform-managed hub of factories/scion-hub): a Cloud Run job + Cloud Scheduler in the governance
# project runs `esmeralda factory reconcile --scheduled` every day and alerts (layer-4 channels) on
# discrepancies and failures. Its hub access (IAP as its own service account) needs one manual hub
# step: project-viewer on each team project (runbook).
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars  = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  scion     = try(local.env_vars.locals.integrations.scion, {})
  reconcile = try(local.scion.reconcile, {})
  enabled = (
    contains(try(local.env_vars.locals.integrations.enabled, []), "scion") &&
    try(local.scion.runtime, "vm") == "vm" &&
    try(local.scion.hub.vm.enabled, false) &&
    try(local.reconcile.enabled, false)
  )

  release_repo  = lookup(local.env_vars.locals, "image_repository", "dev") == "release"
  image_digests = lookup(local.env_vars.locals, "image_digests", {})
  image_name    = try(local.reconcile.image, "factory-reconcile")
  image_ref = (
    lookup(local.image_digests, local.image_name, "") != ""
    ? "${local.image_name}@${local.image_digests[local.image_name]}"
    : "${local.image_name}:${local.env_vars.locals.container_tag}"
  )

  # Team Scion project slug -> billed team (catalog/teams/<team>/team.yaml factory.scion_project).
  factory_projects = {
    for slug, p in lookup(jsondecode(file("${get_repo_root()}/catalog/.resolved/${local.env_vars.locals.environment}.json")), "factory_projects", {}) :
    slug => p.team
  }
}

terraform {
  source = "../../../../../modules//5-workloads/factories/scion-reconcile"
}

# Skipped by `run --all` unless the scion integration runs a Terraform-managed hub with reconcile on.
exclude {
  if      = !local.enabled
  actions = ["all"]
}

dependency "cicd" {
  config_path = "../../../../shared/layer-0-cicd"
}

dependency "projects" {
  config_path = "../../../layer-1-projects"
  mock_outputs = {
    factory_project_id    = "esm-factory-mock"
    governance_project_id = "esm-governance-mock"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "governance" {
  config_path = "../../../layer-4-governance"
  mock_outputs = {
    governance_dataset_id       = "esmeralda_telemetry_logs_mock"
    usage_dataset_id            = "esmeralda_usage_mock"
    alert_notification_channels = []
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "hub" {
  config_path = "../scion-hub"
  mock_outputs = {
    hub_url            = "https://scion-hub-mock-iap-proxy-000000000000.us-central1.run.app"
    proxy_service_name = "scion-hub-mock-iap-proxy"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

inputs = {
  governance_project_id = dependency.projects.outputs.governance_project_id
  factory_project_id    = dependency.projects.outputs.factory_project_id
  region                = local.env_vars.locals.region
  environment           = local.env_vars.locals.environment

  hub_url                = dependency.hub.outputs.hub_url
  hub_proxy_service_name = dependency.hub.outputs.proxy_service_name
  factory_projects       = local.factory_projects

  governance_dataset_id = dependency.governance.outputs.governance_dataset_id
  usage_dataset_id      = dependency.governance.outputs.usage_dataset_id
  notification_channels = dependency.governance.outputs.alert_notification_channels

  # The esmeralda CLI image from this env's layer-0 repository, pinned to a digest at plan time.
  image                  = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref}"
  artifact_project_id    = dependency.cicd.outputs.cicd_project_id
  artifact_region        = dependency.cicd.outputs.region
  artifact_repository_id = local.release_repo ? dependency.cicd.outputs.release_repository_id : dependency.cicd.outputs.dev_repository_id

  schedule = try(local.reconcile.schedule, "30 6 * * *")
}
