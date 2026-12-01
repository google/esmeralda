# infrastructure/live/prd/layer-5-workloads/agents/order-ops-specialist/terragrunt.hcl
# Layer 5: Solara Market order operations specialist (A2A) Reasoning Engine, bound to the layer-4 Agent Gateway.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../../../modules//5-workloads/agents/a2a-agent"
}

dependency "cicd" {
  config_path = "../../../../shared/layer-0-cicd"
}

dependency "projects" {
  config_path = "../../../layer-1-projects"
}

dependency "networking" {
  config_path = "../../../layer-2-networking"
}

dependency "security" {
  config_path = "../../../layer-3-security"
}

dependency "governance" {
  config_path = "../../../layer-4-governance"
}

locals {
  env_cfg  = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  env_vars = merge(local.env_cfg.locals, { locals = local.env_cfg.locals })
  catalog  = local.env_vars.locals.catalog
  gateways = local.env_vars.locals.gateways
  name     = basename(get_terragrunt_dir())
  callers  = try(local.catalog[local.name].callers, [])
  agent_callers = [for caller in local.callers : caller if contains(["a2a", "adk"], try(local.catalog[caller].kind, ""))]
  legacy_shared_invoker = try(local.env_vars.locals.legacy_shared_invoker, false)
  access_token_names = [
    for name, entry in local.catalog : name
    if entry.token == "access" && lookup(local.gateways.host_rules, name, local.gateways.default) == "direct"
  ]

  image_name   = "order-ops-specialist"
  image_digest = lookup(lookup(local.env_vars.locals, "image_digests", {}), local.image_name, "")
  image_ref    = local.image_digest != "" ? "${local.image_name}@${local.image_digest}" : "${local.image_name}:${local.env_vars.locals.container_tag}"
}

inputs = {
  project_id                = dependency.projects.outputs.ai_coe_agents_project_id
  org_id = lookup(local.env_vars.locals, "org_id", "")
  governance_project_id     = dependency.projects.outputs.governance_project_id
  central_events_dataset_id = "esmeralda_telemetry_logs_${local.env_vars.environment}"
  environment               = local.env_vars.locals.environment
  region                    = local.env_vars.locals.region
  agent_name                = "order-ops-specialist"
  core_gapi_service_id      = "${local.name}-core-gapi"
  vpc_id                    = dependency.networking.outputs.network_id
  subnet_id                 = dependency.networking.outputs.subnet_id
  net_host_project_id       = dependency.projects.outputs.net_host_project_id
  vpc_name                  = element(split("/", dependency.networking.outputs.network_id), 4)
  legacy_shared_invoker     = local.legacy_shared_invoker
  mcp_invoker_sa_email      = dependency.security.outputs.mcp_invoker_sa_email

  agent_gateway_id                = dependency.governance.outputs.agent_gateway_id
  agent_gateway_root_certificates = dependency.governance.outputs.agw_root_ca_bundle

  invoker_service_accounts = distinct(compact(concat(
    [for caller in local.callers : dependency.security.outputs["${replace(caller, "-", "_")}_sa_email"] if !contains(local.agent_callers, caller)],
    local.legacy_shared_invoker && length(local.agent_callers) > 0 ? [dependency.security.outputs.mcp_invoker_sa_email] : [],
    contains(local.gateways.enabled, "envoy") && lookup(local.gateways.host_rules, local.name, local.gateways.default) == "envoy" ? [try(dependency.security.outputs.envoy_sa_email, "")] : [],
  )))

  access_token_hosts = [for name in local.access_token_names : "${name}.${dependency.networking.outputs.entrypoint_domain}"]

  model_gateway_url = try(local.env_vars.locals.governance.apigee.enabled, false) && try(local.env_vars.locals.governance.capabilities.model_gateway, "none") == "apigee" ? "https://apigee.${dependency.networking.outputs.entrypoint_domain}/llm" : ""

  agent_image_uri = "${(lookup(local.env_vars.locals, "image_repository", "dev") == "release" ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url)}/${local.image_ref}"

  psc_subnet_id      = dependency.networking.outputs.psc_subnet_id
  enable_psc_network = true

  agent_config_path    = "${get_repo_root()}/apps/agents/order-ops-specialist/agent.yaml"
  agent_card_json      = jsonencode(yamldecode(file("${get_repo_root()}/apps/agents/order-ops-specialist/agent.yaml")).agent_card)
  registry_description = try(local.catalog[local.name].description, "")
}
