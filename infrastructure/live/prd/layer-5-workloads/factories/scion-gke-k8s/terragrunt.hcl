# infrastructure/live/prd/layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl
# Layer 5 agent factory Kubernetes resources (Phase 3A, env.yaml integrations.scion.gke.enabled):
# declaratively manages namespaces, quotas, per-(team x agent) KSAs, internal Root CA ConfigMap,
# SPIFFE + CA MutatingAdmissionPolicy, broker RBAC, PVC, and the digest-pinned scion-broker
# Deployment inside the GKE Standard cluster provisioned by ../scion-gke.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  scion    = try(local.env_vars.locals.integrations.scion, {})
  gke      = try(local.scion.gke, {})
  enabled = (
    contains(try(local.env_vars.locals.integrations.enabled, []), "scion") &&
    try(local.gke.enabled, false)
  )

  release_repo      = lookup(local.env_vars.locals, "image_repository", "dev") == "release"
  image_digests     = lookup(local.env_vars.locals, "image_digests", {})
  broker_image_name = try(local.gke.broker_image, "scion-broker")
  broker_image_ref = (
    lookup(local.image_digests, local.broker_image_name, "") != ""
    ? "${local.broker_image_name}@${local.image_digests[local.broker_image_name]}"
    : "${local.broker_image_name}:${local.env_vars.locals.container_tag}"
  )
  harness_image_name = try(local.scion.hub.vm.harness_image, "scion-gemini-cli")
  harness_image_ref = (
    lookup(local.image_digests, local.harness_image_name, "") != ""
    ? "${local.harness_image_name}@${local.image_digests[local.harness_image_name]}"
    : "${local.harness_image_name}:${local.env_vars.locals.container_tag}"
  )
  shell_image_name = try(local.scion.hub.vm.shell_image, "scion-base")
  shell_image_ref = (
    local.shell_image_name == ""
    ? ""
    : (
      lookup(local.image_digests, local.shell_image_name, "") != ""
      ? "${local.shell_image_name}@${local.image_digests[local.shell_image_name]}"
      : "${local.shell_image_name}:${local.env_vars.locals.container_tag}"
    )
  )
  # Optional Antigravity CLI harness (gateway mode): integrations.scion.gke.antigravity_image, "" = off.
  antigravity_image_name = try(local.gke.antigravity_image, "")
  antigravity_image_ref = (
    local.antigravity_image_name == ""
    ? ""
    : (
      lookup(local.image_digests, local.antigravity_image_name, "") != ""
      ? "${local.antigravity_image_name}@${local.image_digests[local.antigravity_image_name]}"
      : "${local.antigravity_image_name}:${local.env_vars.locals.container_tag}"
    )
  )

  # Optional custom OAuth 2.0 Client ID for programmatic Cloud Run IAP access by the in-cluster
  # broker (user-local env file, never hardcoded in the repository).
  broker_iap_client_id = trimspace(get_env("ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID", ""))
}

terraform {
  source = "../../../../../modules//5-workloads/factories/scion-gke-k8s"
}

# Skipped by `run --all` unless integrations.enabled contains "scion" and scion.gke.enabled is true.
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
    factory_project_id = "esm-factory-mock"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "security" {
  config_path = "../../../layer-3-security"
  mock_outputs = {
    factory_identity_emails = {}
    internal_ca_cert_pem    = ""
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "scion_hub" {
  config_path = "../scion-hub"
  enabled     = local.enabled && try(local.scion.hub.vm.enabled, false)
  mock_outputs = {
    hub_url          = "https://scion-hub-mock-000000000000.us-central1.run.app"
    internal_hub_url = "https://scion-hub.esmeralda.internal:8443"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "scion_gke" {
  config_path = "../scion-gke"
  enabled     = local.enabled
  mock_outputs = {
    cluster_endpoint             = "127.0.0.1"
    cluster_ca_certificate       = ""
    agent_identity_trust_domain  = "agents.global.proj-000000000000.system.id.goog"
    broker_service_account_email = "sa-scion-gke-brk-mock@mock.iam.gserviceaccount.com"
    system_namespace             = "scion-system"
    runtime_namespace            = "scion-agents"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

inputs = {
  project_id             = dependency.projects.outputs.factory_project_id
  cluster_endpoint       = dependency.scion_gke.outputs.cluster_endpoint
  cluster_ca_certificate = dependency.scion_gke.outputs.cluster_ca_certificate

  system_namespace  = try(local.gke.system_namespace, "scion-system")
  runtime_namespace = try(local.gke.runtime_namespace, "scion-agents")

  agent_quotas = {
    max_pods        = try(local.gke.quotas.max_pods, 8)
    requests_cpu    = try(local.gke.quotas.requests_cpu, "8")
    requests_memory = try(local.gke.quotas.requests_memory, "16Gi")
    limits_cpu      = try(local.gke.quotas.limits_cpu, "16")
    limits_memory   = try(local.gke.quotas.limits_memory, "32Gi")
  }
  agent_limit_range = {
    default_request_cpu    = try(local.gke.quotas.default_request_cpu, "500m")
    default_request_memory = try(local.gke.quotas.default_request_memory, "1Gi")
    default_limit_cpu      = try(local.gke.quotas.default_limit_cpu, "2")
    default_limit_memory   = try(local.gke.quotas.default_limit_memory, "4Gi")
  }

  identity_mode               = try(local.gke.identity_mode, "spiffe")
  agent_identity_trust_domain = dependency.scion_gke.outputs.agent_identity_trust_domain
  internal_ca_cert_pem        = dependency.security.outputs.internal_ca_cert_pem

  factory_identities = {
    for key, identity in try(local.env_vars.locals.catalog_factory_identities, {}) : key => {
      team               = identity.team
      agent              = identity.agent
      owner_team         = identity.owner_team
      service_account_id = identity.service_account_id
      gsa_email          = lookup(try(dependency.security.outputs.factory_identity_emails, {}), key, "")
    }
  }

  broker_service_account_email = dependency.scion_gke.outputs.broker_service_account_email
  broker_image                 = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.broker_image_ref}"
  agent_image_registry         = local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url
  agent_harness_image          = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.harness_image_ref}"
  agent_shell_image            = local.shell_image_ref == "" ? "" : "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.shell_image_ref}"
  agent_antigravity_image      = local.antigravity_image_ref == "" ? "" : "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.antigravity_image_ref}"
  shared_dir_storage_class     = try(local.gke.shared_dir_storage_class, "")
  shared_dir_size              = try(local.gke.shared_dir_size, "")
  # Prefer the in-cluster GKE Hub whenever enabled, including during dual-run while
  # hub.vm.enabled remains true as a stopped rollback fallback.
  hub_endpoint = (
    try(local.scion.hub.gke.enabled, false)
    ? "https://scion-hub.${try(local.gke.system_namespace, "scion-system")}.svc.cluster.local:8443"
    : (
      try(local.gke.broker_transport_mode, "") == "" && try(dependency.scion_hub.outputs.internal_hub_url, "") != ""
      ? dependency.scion_hub.outputs.internal_hub_url
      : try(dependency.scion_hub.outputs.hub_url, "")
    )
  )
  broker_transport_mode     = try(local.gke.broker_transport_mode, "")
  broker_transport_audience = try(local.gke.broker_transport_mode, "") != "" ? local.broker_iap_client_id : ""
  agent_telemetry           = try(local.gke.agent_telemetry, try(local.scion.hub.vm.agent_telemetry, true))
}
