# infrastructure/live/prd/layer-5-workloads/services/knowledge-base/terragrunt.hcl
# Layer 5: MCP server on Cloud Run + its entry in the central governance Agent Registry.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../../../modules//5-workloads/services/mcp-service"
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

dependency "support_assistant" {
  config_path = "../../agents/support-assistant"
  mock_outputs = {
    agent_identity_principal = "principal://agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/locations/us-central1/reasoningEngines/mock-support-assistant"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "order_ops_specialist" {
  config_path = "../../agents/order-ops-specialist"
  mock_outputs = {
    agent_identity_principal = "principal://agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/locations/us-central1/reasoningEngines/mock-order-ops-specialist"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "apigee" {
  config_path = "../../apigee/platform"
  enabled     = local.apigee_partner
  mock_outputs = {
    proxy_runtime_sa_email = "sa-apigee-proxy-mock@mock.iam.gserviceaccount.com"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  name            = basename(get_terragrunt_dir())
  callers         = try(local.env_vars.locals.catalog[local.name].callers, [])
  user_credential = try(local.env_vars.locals.catalog[local.name].user_credential, {})
  agent_callers = [
    for caller in local.callers : caller
    if contains(["a2a", "adk"], try(local.env_vars.locals.catalog[caller].kind, ""))
  ]
  legacy_shared_invoker = try(local.env_vars.locals.legacy_shared_invoker, false)
  apigee_partner = (
    try(local.env_vars.locals.governance.apigee.enabled, false) &&
    try(local.env_vars.locals.governance.capabilities.partner_access, "none") == "apigee"
  )

  image_name   = "knowledge-base"
  image_digest = lookup(lookup(local.env_vars.locals, "image_digests", {}), local.image_name, "")
  image_ref    = local.image_digest != "" ? "${local.image_name}@${local.image_digest}" : "${local.image_name}:${local.env_vars.locals.container_tag}"
}

inputs = {
  service_name          = local.name
  display_name          = "Knowledge Base"
  description           = try(local.env_vars.locals.catalog[local.name].description, "")
  project_id            = dependency.projects.outputs.mcps_project_id
  governance_project_id = dependency.projects.outputs.governance_project_id
  environment           = local.env_vars.locals.environment
  region                = local.env_vars.locals.region
  network_id            = dependency.networking.outputs.network_id
  subnet_id             = dependency.networking.outputs.subnet_id
  container_image       = "${(lookup(local.env_vars.locals, "image_repository", "dev") == "release" ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url)}/${local.image_ref}"
  tools_spec_path       = "${get_repo_root()}/apps/services/knowledge-base/tools.json"
  internal_hostname     = "${local.name}.${dependency.networking.outputs.entrypoint_domain}"
  otlp_endpoint         = try(local.env_vars.locals.telemetry.otlp_endpoint, "")

  invoker_service_accounts = distinct(compact(concat(
    [for caller in local.agent_callers : "${local.env_vars.locals.catalog[caller].unit}:agent_identity_principal"],
    [for caller in local.callers : (
      caller == "apigee-partner-mcp"
      ? (local.apigee_partner ? dependency.apigee.outputs.proxy_runtime_sa_email : "")
      : dependency.security.outputs["${replace(caller, "-", "_")}_sa_email"]
    ) if !contains(local.agent_callers, caller)],
    local.legacy_shared_invoker && length(local.agent_callers) > 0 ? [dependency.security.outputs.mcp_invoker_sa_email] : [],
  )))

  caller_allowlist = try(local.env_vars.locals.attribution.caller_guard, false) ? {
    policy  = local.env_vars.locals.catalog_attribution.policy
    callers = try(local.env_vars.locals.catalog_attribution.allowlists[local.name], [])
  } : null
  # Always enforce the catalog tool policy, including when caller attribution is disabled.
  # Operator lists replace catalog defaults; an explicitly empty override still denies users.
  tool_authorization = try(local.env_vars.locals.catalog[local.name].tool_authorization, {})
  user_credential = merge(local.user_credential, {
    allowed_domains = compact([for domain in split(",", get_env(
      "ESMERALDA_MCP_ALLOWED_USER_DOMAINS", join(",", try(local.user_credential.allowed_domains, []))
    )) : trimspace(domain)])
    allowed_audiences = compact([for audience in split(",", get_env(
      "ESMERALDA_MCP_ALLOWED_USER_AUDIENCES", join(",", try(local.user_credential.allowed_audiences, []))
    )) : trimspace(audience)])
  })
  identity_refs = merge(
    { for k, v in dependency.security.outputs : "layer-3-security:${k}" => v if can(regex("_sa_email$", k)) && v != null },
    {
      "agents/support-assistant:agent_identity_principal"    = dependency.support_assistant.outputs.agent_identity_principal
      "agents/order-ops-specialist:agent_identity_principal" = dependency.order_ops_specialist.outputs.agent_identity_principal
    },
    {
      for k, v in { "layer-5-workloads/apigee/platform:proxy_runtime_sa_email" = try(dependency.apigee.outputs.proxy_runtime_sa_email, null) } :
      k => v if local.apigee_partner && v != null
    },
  )
  extra_allowed_callers = concat(
    local.legacy_shared_invoker && length(local.agent_callers) > 0 ? [
      { principal = dependency.security.outputs.mcp_invoker_sa_email, caller = "legacy-shared-invoker", shared = true },
    ] : [],
  )
}
