# infrastructure/live/prd/layer-3-security/terragrunt.hcl
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../modules//3-security"
}

dependency "cicd" {
  config_path = "../../shared/layer-0-cicd"
}

dependency "projects" {
  config_path = "../layer-1-projects"
}

locals {
  env_vars       = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  byo_networking = lookup(local.env_vars.locals, "byo_networking", false)

  factory_enabled = contains(try(local.env_vars.locals.integrations.enabled, []), "scion")
  factory_hub     = try(local.env_vars.locals.integrations.scion.hub, {})
  # Terraform-managed hub VM (runtime "vm", hub.vm.enabled): layer-5 unit factories/scion-hub.
  factory_hub_vm = (
    local.factory_enabled &&
    try(local.env_vars.locals.integrations.scion.runtime, "vm") == "vm" &&
    try(local.factory_hub.vm.enabled, false)
  )
  # Scion Hub on GKE (gke.enabled + hub.gke.enabled): layer-5 unit factories/scion-hub-gke. Its Cloud
  # Run IAP proxy also pulls from this env's repository, so it keeps the run service agent's reader.
  factory_hub_gke = (
    local.factory_enabled &&
    try(local.env_vars.locals.integrations.scion.gke.enabled, false) &&
    try(local.factory_hub.gke.enabled, false)
  )
}

dependency "networking" {
  config_path = "../layer-2-networking"

  # Avoid running output lookups on skipped modules
  skip_outputs = local.byo_networking

  # Satisfy parser during evaluation with mock variables
  mock_outputs = {
    subnet_id         = local.env_vars.locals.existing_subnet_id
    dns_zone_dns_name = "esmeralda.internal."
  }
}

inputs = {
  net_host_project_id = dependency.projects.outputs.net_host_project_id
  gateway_project_id  = dependency.projects.outputs.gateway_project_id
  # Shared layer-0 CI/CD: this env only gets repository-scoped reader access
  cicd_project_id        = dependency.cicd.outputs.cicd_project_id
  artifact_region        = dependency.cicd.outputs.region
  artifact_repository_id = lookup(local.env_vars.locals, "image_repository", "dev") == "release" ? dependency.cicd.outputs.release_repository_id : dependency.cicd.outputs.dev_repository_id
  mcps_project_id        = dependency.projects.outputs.mcps_project_id

  ai_coe_agents_project_id = dependency.projects.outputs.ai_coe_agents_project_id
  cx_agents_project_id     = dependency.projects.outputs.cx_agents_project_id
  governance_project_id    = dependency.projects.outputs.governance_project_id
  project_suffix           = dependency.projects.outputs.project_suffix

  region      = local.env_vars.locals.region
  environment = local.env_vars.locals.environment
  org_id      = lookup(local.env_vars.locals, "org_id", "")

  # Verified attribution probe identity (env.yaml attribution.unregistered_probe): in no catalog
  # entry and granted nothing, impersonable by the test VM only.
  enable_unregistered_probe = try(local.env_vars.locals.attribution.unregistered_probe, false)

  # Deprecated outbound-identity fallback (env.yaml legacy_shared_invoker): keeps the shared invoker's grants.
  legacy_shared_invoker = try(local.env_vars.locals.legacy_shared_invoker, false)

  backend_subnet_id = local.byo_networking ? local.env_vars.locals.existing_subnet_id : dependency.networking.outputs.subnet_id

  # Entry point certificate (<domain> + *.<domain>), derived from the layer-2 private zone
  internal_domain = trimsuffix(dependency.networking.outputs.dns_zone_dns_name, ".")

  governance_secrets_service_agent = dependency.projects.outputs.governance_secrets_service_agent

  # Agent factory identities (env.yaml integrations.enabled contains "scion"), in the factory project:
  # one service account per (paying team x catalog factory agent) (env.yaml catalog_factory_identities),
  # and the hub's own account (integrations.scion.hub.service_account_id) with
  # roles/iam.serviceAccountTokenCreator on each agent account. Off until layer 1 has created the
  # project, so this unit plans before layer 1 applies and a fresh env applies layers 1-5 in one pass.
  enable_agent_factory = local.factory_enabled && try(dependency.projects.outputs.factory_project_id, "") != ""
  factory_runtime      = try(local.env_vars.locals.integrations.scion.runtime, "vm")
  factory_project_id   = try(dependency.projects.outputs.factory_project_id, "")
  # One account per (paying team x agent), billed to the team (catalog factory_identities).
  factory_identities = {
    for key, identity in try(local.env_vars.locals.catalog_factory_identities, {}) : key => {
      account_id = identity.service_account_id
      team       = identity.team
      agent      = identity.agent
      owner_team = identity.owner_team
    }
  }
  factory_hub_sa_id         = try(local.factory_hub.service_account_id, "")
  factory_run_service_agent = local.factory_hub_vm || local.factory_hub_gke ? try(dependency.projects.outputs.factory_run_service_agent, "") : ""
  # Hub telemetry (hub.vm.agent_telemetry, default on): agent accounts write logs, metrics and traces to
  # the factory project; the hub account reads logs and metrics back for the hub UI.
  factory_agent_telemetry = try(local.factory_hub.vm.agent_telemetry, true)

  # Optional Phase 3A GKE SPIFFE Agent Identity principals (deterministic principal://... per KSA).
  enable_factory_gke            = try(local.env_vars.locals.integrations.scion.gke.enabled, false)
  factory_gke_cluster_name      = try(local.env_vars.locals.integrations.scion.gke.cluster_name, "gke-scion-factory")
  factory_gke_cluster_location  = try(local.env_vars.locals.integrations.scion.gke.cluster_location, local.env_vars.locals.region)
  factory_gke_runtime_namespace = try(local.env_vars.locals.integrations.scion.gke.runtime_namespace, "scion-agents")
}

