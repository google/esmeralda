# infrastructure/live/dev/layer-5-workloads/gateways/envoy/terragrunt.hcl
# Layer 5 gateway: Envoy on Cloud Run + serverless NEG + regional backend service (backend_service_id).
# It owns no load balancer, certificate or DNS record: the layer-5 entrypoint routes hosts to it.
# Applied after the MCP services and agents, so routes get the real engine IDs on the first apply.
# Mocks below only serve `validate`/`plan` of a not-yet-deployed env; `apply` requires real outputs.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  catalog  = local.env_vars.locals.catalog
  gateways = local.env_vars.locals.gateways
  apigee_partner = (
    try(local.env_vars.locals.governance.apigee.enabled, false) &&
    try(local.env_vars.locals.governance.capabilities.partner_access, "none") == "apigee"
  )

  # Envoy forwards the caller's own ID token to MCP hosts (the MCP's Cloud Run IAM and caller guard see
  # the real caller), but re-signs requests to agent hosts with its own identity (Agent Runtime takes
  # access tokens only). Its invokers are the catalog callers of the hosts routed to it only (not
  # every agent): the same callers that get run.invoker / aiplatform.user on the targets themselves.
  envoy_callers = distinct(flatten([
    for name, entry in local.catalog : try(entry.callers, [])
    if lookup(local.gateways.host_rules, name, local.gateways.default) == "envoy"
  ]))
  envoy_agent_callers   = [for caller in local.envoy_callers : caller if contains(["a2a", "adk"], try(local.catalog[caller].kind, ""))]
  legacy_shared_invoker = try(local.env_vars.locals.legacy_shared_invoker, false)

  # Image: pinned by digest when the env lists it in image_digests (prd: release/prd.yaml,
  # written by `make promote`), otherwise <image>:<container_tag> (resolved to a digest by the module).
  image_name   = "envoy-gateway"
  image_digest = lookup(lookup(local.env_vars.locals, "image_digests", {}), local.image_name, "")
  image_ref    = local.image_digest != "" ? "${local.image_name}@${local.image_digest}" : "${local.image_name}:${local.env_vars.locals.container_tag}"

  # Agent factory integration (env.yaml integrations.enabled contains "scion"): its service accounts
  # (and, when gke.enabled = true, its GKE SPIFFE Agent Identity principals) invoke MCP hosts through
  # Envoy (roles/run.invoker) and carry run origin headers checked in attribution.run_origin mode
  # (usage.lua). Factory identities are granted Envoy run.invoker only when Envoy serves MCP hosts
  # and zero agent hosts: Envoy forwards the caller's own ID token to MCPs (each MCP's Cloud Run IAM
  # and CallerGuard enforce per-target catalog callers fail-closed), whereas Envoy re-signs agent hosts.
  factory_enabled     = contains(try(local.env_vars.locals.integrations.enabled, []), "scion")
  factory_gke_enabled = local.factory_enabled && try(local.env_vars.locals.integrations.scion.gke.enabled, false)
  envoy_mcp_hosts = [
    for name, entry in local.catalog : name
    if entry.kind == "mcp" && lookup(local.gateways.host_rules, name, local.gateways.default) == "envoy"
  ]
  envoy_agent_hosts = [
    for name, entry in local.catalog : name
    if contains(["a2a", "adk"], try(entry.kind, "")) && lookup(local.gateways.host_rules, name, local.gateways.default) == "envoy"
  ]
  factory_mcp_invokers_enabled = local.factory_enabled && length(local.envoy_mcp_hosts) > 0 && length(local.envoy_agent_hosts) == 0
}

terraform {
  source = "../../../../../modules//5-workloads/gateways/envoy"
}

# Skipped by `run --all` when envoy is not in gateways.enabled (env.yaml).
exclude {
  if      = !contains(local.env_vars.locals.gateways.enabled, "envoy")
  actions = ["all"]
}

dependency "cicd" {
  config_path = "../../../../shared/layer-0-cicd"
}

dependency "projects" {
  config_path = "../../../layer-1-projects"
}

dependency "networking" {
  config_path = "../../../layer-2-networking"
  mock_outputs = {
    network_id        = "projects/mock/global/networks/mock"
    subnet_id         = "projects/mock/regions/us-central1/subnetworks/mock"
    entrypoint_domain = "esmeralda.internal"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

# Shallow merge: real outputs win; the mocks fill in what layer 3 has not output yet (e.g.
# envoy_sa_email before layer 3 is re-applied with the Envoy service account). Plan only.
dependency "security" {
  config_path = "../../../layer-3-security"
  mock_outputs = {
    envoy_sa_email          = "sa-esmeralda-envoy-mock@mock.iam.gserviceaccount.com"
    test_vm_sa_email        = "sa-test-vm-mock@mock.iam.gserviceaccount.com"
    mcp_invoker_sa_email    = "sa-mcp-invoker-mock@mock.iam.gserviceaccount.com"
    factory_identity_emails = {}
    factory_gke_identity_principals = {}
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

# Apigee partner front door (partner_access = "apigee"): its proxy runtime service account is the
# identity of the catalog caller apigee-partner-mcp.
dependency "apigee" {
  config_path = "../../apigee/platform"
  enabled     = local.apigee_partner
  mock_outputs = {
    proxy_runtime_sa_email = "sa-apigee-proxy-mock@mock.iam.gserviceaccount.com"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "order_ops_specialist" {
  config_path = "../../agents/order-ops-specialist"
  mock_outputs = {
    engine_id                = "mock-engine-id"
    endpoint_url             = "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/mock/locations/us-central1/reasoningEngines/0"
    agent_identity_principal = "principal://agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/locations/us-central1/reasoningEngines/0"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "support_assistant" {
  config_path = "../../agents/support-assistant"
  mock_outputs = {
    engine_id                = "mock-engine-id"
    endpoint_url             = "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/mock/locations/us-central1/reasoningEngines/0"
    agent_identity_principal = "principal://agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/locations/us-central1/reasoningEngines/0"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "knowledge_base" {
  config_path = "../../services/knowledge-base"
  mock_outputs = {
    service_name = "mock-service"
    service_uri  = "https://mock-service.a.run.app"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "orders" {
  config_path = "../../services/orders"
  mock_outputs = {
    service_name = "mock-service"
    service_uri  = "https://mock-service.a.run.app"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "customers" {
  config_path = "../../services/customers"
  mock_outputs = {
    service_name = "mock-service"
    service_uri  = "https://mock-service.a.run.app"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "refunds" {
  config_path = "../../services/refunds"
  mock_outputs = {
    service_name = "mock-service"
    service_uri  = "https://mock-service.a.run.app"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

dependency "notifications" {
  config_path = "../../services/notifications"
  mock_outputs = {
    service_name = "mock-service"
    service_uri  = "https://mock-service.a.run.app"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
}

inputs = {
  project_id    = dependency.projects.outputs.gateway_project_id
  environment   = local.env_vars.locals.environment
  region        = local.env_vars.locals.region
  vpc_id        = dependency.networking.outputs.network_id
  subnet_id     = dependency.networking.outputs.subnet_id
  apex_domain   = dependency.networking.outputs.entrypoint_domain
  gateway_image = "${(lookup(local.env_vars.locals, "image_repository", "dev") == "release" ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url)}/${local.image_ref}"

  # Envoy's own identity (layer 3): aiplatform.user on the agents. MCP services never see it (the
  # caller's token is forwarded), so it holds no run.invoker there.
  gateway_sa_email = dependency.security.outputs.envoy_sa_email

  # roles/run.invoker on Envoy: the catalog callers of the hosts routed to it, plus agent factory
  # identities (VM GSAs and, with gke.enabled = true, GKE SPIFFE principals) when scion is enabled
  # and Envoy routes MCP hosts only (never agent hosts, which Envoy re-signs with its own SA).
  # Agent callers call with their own Agent Identity (principal://); the others with their service
  # account (apigee-partner-mcp: the Apigee proxy runtime service account, only with partner_access =
  # "apigee"). With the deprecated legacy_shared_invoker fallback, agents call as the shared MCP
  # invoker service account instead. Nothing when no host is routed to Envoy.
  invoker_service_accounts = distinct(compact(concat(
    [for caller in local.envoy_callers : (
      contains(local.envoy_agent_callers, caller)
      ? (local.legacy_shared_invoker ? "" : {
        "support-assistant"    = dependency.support_assistant.outputs.agent_identity_principal
        "order-ops-specialist" = dependency.order_ops_specialist.outputs.agent_identity_principal
      }[caller])
      : caller == "apigee-partner-mcp"
      ? (local.apigee_partner ? dependency.apigee.outputs.proxy_runtime_sa_email : "")
      : dependency.security.outputs["${replace(caller, "-", "_")}_sa_email"]
    )],
    local.legacy_shared_invoker && length(local.envoy_agent_callers) > 0 ? [dependency.security.outputs.mcp_invoker_sa_email] : [],
    local.factory_mcp_invokers_enabled ? sort(values(try(dependency.security.outputs.factory_identity_emails, {}))) : [],
    local.factory_mcp_invokers_enabled && local.factory_gke_enabled ? sort(values(try(dependency.security.outputs.factory_gke_identity_principals, {}))) : [],
  )))

  # Every catalog entry (env.yaml catalog), built from its unit's outputs (catalog unit => dependency
  # below). MCP (Cloud Run): no audience, so Envoy forwards the caller's own Authorization unchanged.
  # The caller's ID token (audience https://<host>.<domain>, a custom audience of both Envoy and the
  # MCP service) passes the MCP's Cloud Run IAM check and its caller guard as the real caller. Agents
  # (Agent Runtime): Envoy swaps in its own access token (audience = the aiplatform API), because Agent
  # Runtime rejects ID tokens and never passes the caller's credential on.
  agent_endpoints = {
    for name, entry in local.env_vars.locals.catalog : name => [
      for unit in [{
        "agents/order-ops-specialist" = dependency.order_ops_specialist.outputs
        "agents/support-assistant"    = dependency.support_assistant.outputs
        "services/knowledge-base"     = dependency.knowledge_base.outputs
        "services/orders"             = dependency.orders.outputs
        "services/customers"          = dependency.customers.outputs
        "services/refunds"            = dependency.refunds.outputs
        "services/notifications"      = dependency.notifications.outputs
        }[entry.unit]] : {
        logical_name = name
        engine_id    = entry.kind == "mcp" ? try(unit.service_name, "") : try(unit.engine_id, "")
        # A2A: card and RPC paths live under <engine>/a2a. ADK: path_map below.
        endpoint_url = {
          mcp = try(unit.service_uri, "")
          a2a = "${try(unit.endpoint_url, "")}/a2a"
          adk = try(unit.endpoint_url, "")
        }[entry.kind]
        audience = entry.kind == "mcp" ? "" : "https://${local.env_vars.locals.region}-aiplatform.googleapis.com"
        # ADK: the path `esmeralda serve` exposes locally; Agent Runtime serves it as :streamQuery over SSE.
        path_map = {
          mcp = {}
          a2a = {}
          adk = { "/api/stream_reasoning_engine" = ":streamQuery?alt=sse" }
        }[entry.kind]
        streaming = entry.kind == "adk"
        probe     = try(entry.probe, "none")
      }
    ][0]
  }

  # Agent factory run origin (env.yaml attribution.run_origin): usage.lua checks the factory
  # callers' (VM GSA emails and, with gke.enabled = true, GKE SPIFFE principals) X-Esmeralda-* run
  # headers. The payer is each identity's catalog principal_teams row (refs to layer-3 accounts),
  # never a header. Same rows as the llm-gateway unit.
  run_origin_mode = local.factory_enabled ? try(local.env_vars.locals.attribution.run_origin, "off") : "off"
  caller_teams = merge(
    local.factory_enabled ? {
      for principal, rows in {
        for row in try(local.env_vars.locals.catalog_attribution.principal_teams, []) :
        lower(lookup({
          for key, email in try(dependency.security.outputs.factory_identity_emails, {}) :
          "layer-3-security:factory_${replace(replace(key, "/", "_"), "-", "_")}_sa_email" => email
          }, row.principal, "")) => {
          team         = row.team
          cost_centers = row.cost_centers
          owner_team   = try(local.env_vars.locals.catalog_factory_agents[row.caller].owner_team, "")
        }...
      } : principal => rows[0] if principal != ""
    } : {},
    local.factory_gke_enabled ? {
      for principal, rows in {
        for row in try(local.env_vars.locals.catalog_attribution.principal_teams, []) :
        lookup({
          for key, spiffe_principal in try(dependency.security.outputs.factory_gke_identity_principals, {}) :
          "layer-3-security:factory_${replace(replace(key, "/", "_"), "-", "_")}_sa_email" => spiffe_principal
          }, row.principal, "") => {
          team         = row.team
          cost_centers = row.cost_centers
          owner_team   = try(local.env_vars.locals.catalog_factory_agents[row.caller].owner_team, "")
        }...
      } : principal => rows[0] if principal != ""
    } : {},
  )
}
