# infrastructure/live/dev/layer-5-workloads/factories/scion-outcomes/terragrunt.hcl
# Layer 5 daily agent factory issue outcomes sync (env.yaml integrations.scion.outcomes): a Cloud
# Run job + Cloud Scheduler in the governance project runs `esmeralda factory outcomes --scheduled`
# every day, syncing GitHub issue/PR resolution outcomes into BigQuery `factory_issue_outcomes` for
# `vw_factory_cost_per_issue`, and alerts on layer-4 channels on failures.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  scion    = try(local.env_vars.locals.integrations.scion, {})
  outcomes = try(local.scion.outcomes, {})
  enabled = (
    contains(try(local.env_vars.locals.integrations.enabled, []), "scion") &&
    try(local.outcomes.enabled, false)
  )

  release_repo  = lookup(local.env_vars.locals, "image_repository", "dev") == "release"
  image_digests = lookup(local.env_vars.locals, "image_digests", {})
  image_name    = try(local.outcomes.image, "factory-reconcile")
  image_ref = (
    lookup(local.image_digests, local.image_name, "") != ""
    ? "${local.image_name}@${local.image_digests[local.image_name]}"
    : "${local.image_name}:${local.env_vars.locals.container_tag}"
  )
}

terraform {
  source = "../../../../../modules//5-workloads/factories/scion-outcomes"
}

# Skipped by `run --all` unless the scion integration has outcomes sync enabled.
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

inputs = {
  governance_project_id = dependency.projects.outputs.governance_project_id
  region                = local.env_vars.locals.region
  environment           = local.env_vars.locals.environment

  governance_dataset_id = dependency.governance.outputs.governance_dataset_id
  usage_dataset_id      = dependency.governance.outputs.usage_dataset_id
  notification_channels = dependency.governance.outputs.alert_notification_channels

  # Reuses the esmeralda CLI image from this env's layer-0 repository, pinned to a digest at plan time.
  image                  = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref}"
  artifact_project_id    = dependency.cicd.outputs.cicd_project_id
  artifact_region        = dependency.cicd.outputs.region
  artifact_repository_id = local.release_repo ? dependency.cicd.outputs.release_repository_id : dependency.cicd.outputs.dev_repository_id

  github_repo      = try(local.outcomes.repo, "google/esmeralda")
  github_fork_repo = try(local.outcomes.fork_repo, "")
  schedule         = try(local.outcomes.schedule, "0 7 * * *")
}
