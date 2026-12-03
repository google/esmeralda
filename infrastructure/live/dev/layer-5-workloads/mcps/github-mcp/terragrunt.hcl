# infrastructure/live/dev/layer-5-workloads/mcps/github-mcp/terragrunt.hcl
# Layer 5 (opt-in): Enterprise Governed GitHub MCP server on Cloud Run + Agent Registry TOOL_SPEC.
# Disabled by default (`integrations.scion.github_mcp.enabled = false` in env.yaml) so zero
# existing units change until explicitly enabled.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars   = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  scion      = try(local.env_vars.locals.integrations.scion, {})
  github_mcp = try(local.scion.github_mcp, {})
  enabled = (
    contains(try(local.env_vars.locals.integrations.enabled, []), "scion") &&
    try(local.github_mcp.enabled, false)
  )

  factory_gke_enabled = try(local.scion.gke.enabled, false)
  image_name          = try(local.github_mcp.image_name, "github-mcp")
  image_digest        = lookup(lookup(local.env_vars.locals, "image_digests", {}), local.image_name, "")
  image_ref           = local.image_digest != "" ? "${local.image_name}@${local.image_digest}" : "${local.image_name}:${local.env_vars.locals.container_tag}"

  # Optional operator-local repository allowlists from ~/.config/esmeralda/env (never committed),
  # keeping personal fork names out of env.yaml while enforcing strict server-side allowlists.
  extra_read_repos = [
    for r in split(",", trimspace(get_env("ESMERALDA_GITHUB_MCP_EXTRA_READ_REPOS", ""))) :
    trimspace(r) if trimspace(r) != ""
  ]
  extra_write_repos = [
    for r in split(",", trimspace(get_env("ESMERALDA_GITHUB_MCP_WRITE_REPOS", ""))) :
    trimspace(r) if trimspace(r) != ""
  ]

  team_cost_centers = {
    for team, lists in {
      for row in try(local.env_vars.locals.catalog_attribution.principal_teams, []) :
      row.team => try(row.cost_centers, [])... if try(row.team, "") != ""
    } : team => distinct(flatten(lists))
  }
}

terraform {
  source = "../../../../../modules//5-workloads/mcps/github-mcp"
}

# Skipped by `run --all` unless integrations.enabled contains "scion" and scion.github_mcp.enabled is true.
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
    mcps_project_id       = "esm-mcps-mock"
    governance_project_id = "esm-governance-mock"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "networking" {
  config_path = "../../../layer-2-networking"
  mock_outputs = {
    network_id        = "projects/mock/global/networks/vpc-esmeralda-shared-mock"
    subnet_id         = "projects/mock/regions/us-central1/subnetworks/sb-esmeralda-backend-mock"
    entrypoint_domain = "esmeralda.internal"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "security" {
  config_path = "../../../layer-3-security"
  mock_outputs = {
    test_vm_sa_email                = "sa-test-vm-mock@mock.iam.gserviceaccount.com"
    factory_identity_emails         = {}
    factory_gke_identity_principals = {}
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

inputs = {
  service_name          = "github-mcp"
  display_name          = "GitHub MCP"
  project_id            = dependency.projects.outputs.mcps_project_id
  governance_project_id = dependency.projects.outputs.governance_project_id
  environment           = local.env_vars.locals.environment
  region                = local.env_vars.locals.region
  network_id            = dependency.networking.outputs.network_id
  subnet_id             = dependency.networking.outputs.subnet_id
  container_image       = "${(lookup(local.env_vars.locals, "image_repository", "dev") == "release" ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url)}/${local.image_ref}"
  tools_spec_path       = "${get_repo_root()}/apps/mcps/github-mcp/tools.json"
  internal_hostname     = "github-mcp.${dependency.networking.outputs.entrypoint_domain}"
  otlp_endpoint         = try(local.env_vars.locals.telemetry.otlp_endpoint, "")

  invoker_service_accounts = distinct(compact(concat(
    [dependency.security.outputs.test_vm_sa_email],
    sort(values(try(dependency.security.outputs.factory_identity_emails, {}))),
    local.factory_gke_enabled ? sort(values(try(dependency.security.outputs.factory_gke_identity_principals, {}))) : [],
  )))

  caller_allowlist = try(local.env_vars.locals.attribution.caller_guard, false) ? {
    policy = local.env_vars.locals.catalog_attribution.policy
    callers = concat(
      [
        for key, email in try(dependency.security.outputs.factory_identity_emails, {}) : {
          principal    = email
          caller       = try(local.env_vars.locals.catalog_factory_identities[key].agent, key)
          team         = try(local.env_vars.locals.catalog_factory_identities[key].team, null)
          cost_centers = lookup(local.team_cost_centers, try(local.env_vars.locals.catalog_factory_identities[key].team, ""), [])
          shared       = false
        }
      ],
      local.factory_gke_enabled ? [
        for key, principal in try(dependency.security.outputs.factory_gke_identity_principals, {}) : {
          principal    = principal
          caller       = try(local.env_vars.locals.catalog_factory_identities[key].agent, key)
          team         = try(local.env_vars.locals.catalog_factory_identities[key].team, null)
          cost_centers = lookup(local.team_cost_centers, try(local.env_vars.locals.catalog_factory_identities[key].team, ""), [])
          shared       = false
        }
      ] : [],
      [
        {
          principal    = dependency.security.outputs.test_vm_sa_email
          caller       = "test-vm"
          team         = "platform"
          cost_centers = ["cc-platform"]
          shared       = false
        }
      ],
    )
  } : null

  # GitHub governance policy & server-side authentication (never plaintext secrets in env.yaml).
  allowed_read_repos               = distinct(concat(try(local.github_mcp.allowed_read_repos, []), local.extra_read_repos))
  allowed_write_repos              = distinct(concat(try(local.github_mcp.allowed_write_repos, []), local.extra_write_repos))
  denied_write_repos               = try(local.github_mcp.denied_write_repos, ["google/esmeralda"])
  allow_pr_approve                 = try(local.github_mcp.allow_pr_approve, false)
  force_draft_pr                   = try(local.github_mcp.force_draft_pr, false)
  max_diff_bytes                   = try(local.github_mcp.max_diff_bytes, 65536)
  caller_tool_policy_json          = try(local.github_mcp.caller_tool_policy_json, "")
  github_auth_mode                 = try(local.github_mcp.auth_mode, "github_app")
  github_app_id                    = trimspace(get_env("ESMERALDA_GITHUB_MCP_APP_ID", ""))
  github_app_installation_id       = trimspace(get_env("ESMERALDA_GITHUB_MCP_INSTALLATION_ID", ""))
  github_app_private_key_secret_id = try(local.github_mcp.private_key_secret_id, "")
  github_token_secret_id           = try(local.github_mcp.token_secret_id, "")
}
