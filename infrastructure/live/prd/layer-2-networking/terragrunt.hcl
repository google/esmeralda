# infrastructure/live/prd/layer-2-networking/terragrunt.hcl
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../modules//2-networking"
}

dependency "projects" {
  config_path = "../layer-1-projects"
  # Only the agent factory outputs are mocked, so layer 2 can plan before layer 1 has applied them.
  mock_outputs = {
    factory_project_id        = "esm-factory-mock"
    factory_run_service_agent = "service-000000000000@serverless-robot-prod.iam.gserviceaccount.com"
    factory_gke_service_agent = "service-000000000000@container-engine-robot.iam.gserviceaccount.com"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
}

inputs = {
  net_host_project_id      = dependency.projects.outputs.net_host_project_id
  gateway_project_id       = dependency.projects.outputs.gateway_project_id
  mcps_project_id          = dependency.projects.outputs.mcps_project_id
  ai_coe_agents_project_id = dependency.projects.outputs.ai_coe_agents_project_id
  cx_agents_project_id     = dependency.projects.outputs.cx_agents_project_id
  governance_project_id    = dependency.projects.outputs.governance_project_id
  project_suffix           = dependency.projects.outputs.project_suffix

  region                 = local.env_vars.locals.region
  environment            = local.env_vars.locals.environment
  byo_networking         = local.env_vars.locals.byo_networking
  byo_net_host_project   = local.env_vars.locals.byo_net_host_project
  byo_gateway_project    = local.env_vars.locals.byo_gateway_project
  byo_governance_project = local.env_vars.locals.byo_governance_project

  existing_vpc_id    = local.env_vars.locals.existing_vpc_id
  existing_subnet_id = local.env_vars.locals.existing_subnet_id

  mcps_run_service_agent             = dependency.projects.outputs.mcps_run_service_agent
  gateway_run_service_agent          = dependency.projects.outputs.gateway_run_service_agent
  ai_coe_agents_run_service_agent    = dependency.projects.outputs.ai_coe_agents_run_service_agent
  ai_coe_agents_vertex_service_agent = dependency.projects.outputs.ai_coe_agents_vertex_service_agent
  cx_agents_vertex_service_agent     = dependency.projects.outputs.cx_agents_vertex_service_agent

  enable_secure_web_proxy = false

  # PSC endpoint for Google APIs, target of the entry point's hybrid Agent Runtime backend.
  enable_googleapis_psc_endpoint = try(local.env_vars.locals.gateways.hybrid_agent_backend, false)

  # Optional agent factory project (env.yaml integrations.enabled contains "scion"): service-project
  # attach, subnet, subnet IAM and the hub firewall rule.
  enable_agent_factory      = contains(try(local.env_vars.locals.integrations.enabled, []), "scion")
  factory_runtime           = try(local.env_vars.locals.integrations.scion.runtime, "vm")
  factory_project_id        = try(dependency.projects.outputs.factory_project_id, "")
  factory_run_service_agent = try(dependency.projects.outputs.factory_run_service_agent, "")
  factory_subnet_cidr       = try(local.env_vars.locals.integrations.scion.subnet_cidr, "10.14.0.0/24")
  factory_hub_tag           = try(local.env_vars.locals.integrations.scion.hub.network_tag, "factory-hub")

  # Optional Phase 3A GKE Shared VPC networking on the factory subnet (no SWP/Agent Gateway).
  enable_factory_gke        = try(local.env_vars.locals.integrations.scion.gke.enabled, false)
  factory_gke_service_agent = try(dependency.projects.outputs.factory_gke_service_agent, "")
  factory_gke_pods_cidr     = try(local.env_vars.locals.integrations.scion.gke.pods_cidr, "10.140.0.0/22")
  factory_gke_services_cidr = try(local.env_vars.locals.integrations.scion.gke.services_cidr, "10.140.4.0/26")
  factory_gke_master_cidr   = try(local.env_vars.locals.integrations.scion.gke.master_cidr, "172.16.14.0/28")
}
