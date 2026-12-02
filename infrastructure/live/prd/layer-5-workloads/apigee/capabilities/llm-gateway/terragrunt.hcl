# infrastructure/live/prd/layer-5-workloads/apigee/capabilities/llm-gateway/terragrunt.hcl
# Agent -> model hop through Apigee (governance.capabilities.model_gateway = "apigee"): the
# llm-gateway proxy verifies each agent's ID token, meters and quotas tokens per caller, and
# forwards to Vertex AI. Agents get ESMERALDA_MODEL_GATEWAY_URL from their own units.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env = read_terragrunt_config(find_in_parent_folders("env.yaml")).locals

  # Source of truth for who may call models: the callers of the catalog's `llm-gateway` target
  # (managed: false, https://apigee.{domain}/llm), compiled into catalog_iap_egress as
  # agents/<name>:agent_identity_principal references. The same list is the target's
  # roles/iap.egressor policy at the Central Agent Gateway (iap-egress unit).
  caller_refs = try(local.env.catalog_iap_egress.endpoints["llm-gateway"], [])

  # Agent factory integration (env.yaml integrations.enabled contains "scion"): each (team x agent)
  # service account (and each legacy per-agent account) calls models too, recorded as the workload
  # <agent name> and billed through principal_teams to the team that runs it.
  factory_enabled = contains(try(local.env.integrations.enabled, []), "scion")
}

terraform {
  source = "../../../../../../modules//5-workloads/apigee/capabilities/llm-gateway"
}

exclude {
  if      = !(try(local.env.governance.apigee.enabled, false) && try(local.env.governance.capabilities.model_gateway, "none") == "apigee")
  actions = ["all"]
}

dependency "platform" {
  config_path = "../../platform"
  mock_outputs = {
    org_id                 = "organizations/mock-org"
    apigee_env_name        = "esmeralda-prd"
    apigee_env_id          = "organizations/mock-org/environments/esmeralda-prd"
    proxy_runtime_sa_email = "sa-apigee-proxy-mock@mock.iam.gserviceaccount.com"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

# Ordering only: usage-metering provisions the data collectors DC-capture-llm-metrics writes to.
dependency "usage_metering" {
  config_path                             = "../usage-metering"
  skip_outputs                            = true
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "projects" {
  config_path = "../../../../layer-1-projects"
  mock_outputs = {
    cx_agents_project_id     = "esm-prd-cx-agents-mock"
    ai_coe_agents_project_id = "esm-prd-ai-coe-agents-mock"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "networking" {
  config_path = "../../../../layer-2-networking"
  mock_outputs = {
    entrypoint_domain = "esmeralda.internal"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "security" {
  config_path = "../../../../layer-3-security"
  mock_outputs = {
    test_vm_sa_email        = "sa-test-vm-mock@mock.iam.gserviceaccount.com"
    factory_agent_emails    = {}
    factory_identity_emails = {}
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

# Agents call models as their own Agent Identity (unbound ID tokens, audience https://apigee.<domain>).
dependency "support_assistant" {
  config_path = "../../../agents/support-assistant"
  mock_outputs = {
    agent_identity_principal = "principal://agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/locations/us-central1/reasoningEngines/mock-support-assistant"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "order_ops_specialist" {
  config_path = "../../../agents/order-ops-specialist"
  mock_outputs = {
    agent_identity_principal = "principal://agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/locations/us-central1/reasoningEngines/mock-order-ops-specialist"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

inputs = {
  org_id          = dependency.platform.outputs.org_id
  apigee_env_name = dependency.platform.outputs.apigee_env_name
  apigee_env_id   = dependency.platform.outputs.apigee_env_id
  service_account = dependency.platform.outputs.proxy_runtime_sa_email

  # The module runs from .terragrunt-cache, where the repo-relative default path doesn't exist.
  bundle_source_dir = "${get_repo_root()}/apps/apigee/proxies/llm-gateway"

  gateway_host = "apigee.${dependency.networking.outputs.entrypoint_domain}"

  # agents/<name>:agent_identity_principal -> unit output; an unmapped reference fails the plan
  # (add the agent's dependency block above).
  agent_principals = {
    for ref in local.caller_refs :
    trimprefix(split(":", ref)[0], "agents/") => {
      "agents/support-assistant:agent_identity_principal"    = dependency.support_assistant.outputs.agent_identity_principal
      "agents/order-ops-specialist:agent_identity_principal" = dependency.order_ops_specialist.outputs.agent_identity_principal
    }[ref]
  }
  # Service account callers (Google ID tokens): the test VM, for probes, and the agent factory's
  # (team x agent) and legacy per-agent service accounts when the scion integration is enabled.
  allowed_callers = compact(concat(
    [try(dependency.security.outputs.test_vm_sa_email, "")],
    local.factory_enabled ? sort(values(try(dependency.security.outputs.factory_agent_emails, {}))) : [],
    local.factory_enabled ? sort(values(try(dependency.security.outputs.factory_identity_emails, {}))) : [],
  ))
  # Usage records name the agent (workload); the account says which team pays (principal_teams).
  caller_workloads = local.factory_enabled ? merge(
    { for agent, email in try(dependency.security.outputs.factory_agent_emails, {}) : email => agent },
    { for key, email in try(dependency.security.outputs.factory_identity_emails, {}) : email => split("/", key)[1] },
  ) : {}
  model_projects = [
    dependency.projects.outputs.cx_agents_project_id,
    dependency.projects.outputs.ai_coe_agents_project_id,
  ]
  allowed_locations = distinct([local.env.region, "global"])

  # Agent factory run origin (env.yaml attribution.run_origin): JS-Validate-Run-Origin checks the
  # factory callers' X-Esmeralda-* run headers. The payer of each factory service account is its
  # catalog principal_teams row (refs to the layer-3 accounts), never a header; owner_team is the
  # agent's owner (catalog factory_agents), recorded as the usage record's workload.team.
  run_origin_mode = local.factory_enabled ? try(local.env.attribution.run_origin, "off") : "off"
  caller_teams = local.factory_enabled ? {
    for principal, rows in {
      for row in try(local.env.catalog_attribution.principal_teams, []) :
      lookup(merge(
        { for name, email in try(dependency.security.outputs.factory_agent_emails, {}) : "layer-3-security:factory_${replace(name, "-", "_")}_sa_email" => email },
        { for key, email in try(dependency.security.outputs.factory_identity_emails, {}) : "layer-3-security:factory_${replace(replace(key, "/", "_"), "-", "_")}_sa_email" => email },
        ), row.principal, "") => {
        team         = row.team
        cost_centers = row.cost_centers
        owner_team   = try(local.env.catalog_factory_agents[row.caller].owner_team, "")
      }...
    } : principal => rows[0] if principal != ""
  } : {}
}
