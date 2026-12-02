# infrastructure/live/dev/layer-4-governance/terragrunt.hcl
# Layer 4: Central Agent Gateway (ACT + IAP), Agent Registry, Model Armor, telemetry, alerts.
# Depends only on layers 1-3; layer 5 workloads consume its gateway ID and CA bundle.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../modules//4-governance"
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  env      = local.env_vars.locals
}

dependency "projects" {
  config_path = "../layer-1-projects"
}

dependency "networking" {
  config_path = "../layer-2-networking"
}

dependency "security" {
  config_path = "../layer-3-security"
}

inputs = {
  environment           = local.env_vars.locals.environment
  governance_project_id = dependency.projects.outputs.governance_project_id
  region                = local.env_vars.locals.region
  spoke_project_ids = [
    dependency.projects.outputs.net_host_project_id,
    dependency.projects.outputs.gateway_project_id,
    dependency.projects.outputs.mcps_project_id,
    dependency.projects.outputs.ai_coe_agents_project_id,
    dependency.projects.outputs.cx_agents_project_id
  ]
  # From the operator's environment (or the user-local env file), never from the repo. Empty: no email channel.
  alert_email_address          = get_env("ESMERALDA_ALERT_EMAIL", "")
  runaway_loop_token_threshold = 50000
  monitoring_config            = local.env_vars.locals.monitoring_config
  governance_config            = try(local.env.governance, {})
  model_armor_config           = try(local.env.governance.model_armor, {})
  # Agent factory project (empty when the factory is off): vw_factory_hourly_cost counts its service accounts.
  factory_project_id = try(dependency.projects.outputs.factory_project_id, "")

  # Usage attribution floor: the team that owns each workload project (catalog teams.yaml keys).
  # Workload usage records logged from these projects are billed to that team until callers are verified.
  principal_teams = [
    { principal = dependency.projects.outputs.cx_agents_project_id, principal_type = "gcp_project", team = "cx" },
    { principal = dependency.projects.outputs.ai_coe_agents_project_id, principal_type = "gcp_project", team = "ai-coe" },
    { principal = dependency.projects.outputs.mcps_project_id, principal_type = "gcp_project", team = "ai-coe" },
  ]

  # Agents that stream BigQuery Agent Analytics events (plugin with create_views=False): Terraform creates
  # the per-event-type views over their <agent>_events tables. A table appears on the agent's first
  # start; the views follow on the next apply of this unit.
  agent_event_tables = [
    "order_ops_specialist_events",
  ]

  # Envoy ingress gateway alerts (5xx ratio, token fetch failures) when envoy is in gateways.enabled
  ingress_gateway_service_name = contains(local.env_vars.locals.gateways.enabled, "envoy") ? "envoy-gateway-${local.env_vars.locals.environment}" : ""

  # Central Agent Gateway
  enable_agent_gateway = true
  subnet_self_link     = dependency.networking.outputs.psc_subnet_id
  net_host_project_id  = dependency.projects.outputs.net_host_project_id
  vpc_name             = element(split("/", dependency.networking.outputs.network_id), 4)
  internal_root_ca_pem = dependency.security.outputs.internal_ca_cert_pem
  agent_invoker_sa_emails = [
    dependency.security.outputs.test_vm_sa_email
  ]
  agent_project_ids = [
    dependency.projects.outputs.ai_coe_agents_project_id,
    dependency.projects.outputs.cx_agents_project_id
  ]
  # Optional organization ID (ESMERALDA_ORG_ID): the trust domain of an agent project under a folder
  # uses it instead of the folder lookup (resourcemanager.folders.get).
  org_id = lookup(local.env, "org_id", "")

  # Google API entries of the Agent Registry: only the APIs the catalog declares (google_apis).
  google_api_endpoints = local.env.catalog_google_apis
}
