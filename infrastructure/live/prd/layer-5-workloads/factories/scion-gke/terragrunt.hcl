# infrastructure/live/prd/layer-5-workloads/factories/scion-gke/terragrunt.hcl
# Layer 5 agent factory GKE Standard runtime (Phase 3A, env.yaml integrations.scion.gke.enabled):
# provisions the private GKE Standard cluster, dedicated system + tainted agent pools, per-(team x
# agent) SPIFFE/GSA identity wiring, namespace ResourceQuota/LimitRange, and rendered manifests for
# the in-cluster Scion Kubernetes runtime broker connecting outbound to the Hub VM via IAP.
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

  release_repo       = lookup(local.env_vars.locals, "image_repository", "dev") == "release"
  image_digests      = lookup(local.env_vars.locals, "image_digests", {})
  broker_image_name  = try(local.gke.broker_image, "scion-broker")
  broker_image_ref = (
    lookup(local.image_digests, local.broker_image_name, "") != ""
    ? "${local.broker_image_name}@${local.image_digests[local.broker_image_name]}"
    : "${local.broker_image_name}:${local.env_vars.locals.container_tag}"
  )

  # Optional custom OAuth 2.0 Client ID for programmatic Cloud Run IAP access by the in-cluster
  # broker (user-local env file, never hardcoded in the repository).
  broker_iap_client_id = trimspace(get_env("ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID", ""))
}

terraform {
  source = "../../../../../modules//5-workloads/factories/scion-gke"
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

dependency "networking" {
  config_path = "../../../layer-2-networking"
  mock_outputs = {
    network_id                      = "projects/mock/global/networks/vpc-esmeralda-shared-mock"
    factory_subnet_id               = "projects/mock/regions/us-central1/subnetworks/sb-esmeralda-factory-mock"
    factory_gke_pods_range_name     = "factory-gke-pods-mock"
    factory_gke_services_range_name = "factory-gke-services-mock"
    factory_gke_master_cidr         = "172.16.14.0/28"
    factory_gke_node_tag            = "factory-gke-node"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "security" {
  config_path = "../../../layer-3-security"
  mock_outputs = {
    factory_identity_emails = {}
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "scion_hub" {
  config_path = "../scion-hub"
  enabled     = local.enabled && try(local.scion.hub.vm.enabled, false)
  mock_outputs = {
    hub_url            = "https://scion-hub-mock-000000000000.us-central1.run.app"
    proxy_service_name = "scion-hub-mock-iap-proxy"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

inputs = {
  project_id       = dependency.projects.outputs.factory_project_id
  org_id           = lookup(local.env_vars.locals, "org_id", "")
  environment      = local.env_vars.locals.environment
  region           = local.env_vars.locals.region
  cluster_location = try(local.gke.cluster_location, local.env_vars.locals.region)
  cluster_name     = try(local.gke.cluster_name, "gke-scion-factory-${local.env_vars.locals.environment}")

  network_id                    = dependency.networking.outputs.network_id
  subnet_id                     = dependency.networking.outputs.factory_subnet_id
  pod_secondary_range_name      = dependency.networking.outputs.factory_gke_pods_range_name
  services_secondary_range_name = dependency.networking.outputs.factory_gke_services_range_name
  master_ipv4_cidr_block        = dependency.networking.outputs.factory_gke_master_cidr
  node_network_tag              = dependency.networking.outputs.factory_gke_node_tag

  release_channel     = try(local.gke.release_channel, "RAPID")
  min_master_version  = try(local.gke.min_master_version, "1.37.2-gke.1042000")
  deletion_protection = try(local.gke.deletion_protection, true)

  system_pool = try(local.gke.system_pool, {})
  agent_pool  = try(local.gke.agent_pool, {})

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

  identity_mode = try(local.gke.identity_mode, "spiffe")
  factory_identities = {
    for key, identity in try(local.env_vars.locals.catalog_factory_identities, {}) : key => {
      team               = identity.team
      agent              = identity.agent
      owner_team         = identity.owner_team
      service_account_id = identity.service_account_id
      gsa_email          = lookup(try(dependency.security.outputs.factory_identity_emails, {}), key, "")
    }
  }

  # Digest-pinned in-cluster broker image + Artifact Registry reader grant for GKE nodes.
  broker_image              = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.broker_image_ref}"
  agent_image_registry      = local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url
  image_registry_project_id = dependency.cicd.outputs.cicd_project_id
  image_registry_repository = local.release_repo ? dependency.cicd.outputs.release_repository_id : dependency.cicd.outputs.dev_repository_id

  # Stage 1 Hub VM behind Cloud Run IAP: outbound WebSocket endpoint + IAP transport auth.
  hub_endpoint              = try(dependency.scion_hub.outputs.hub_url, "")
  hub_proxy_service_name    = try(dependency.scion_hub.outputs.proxy_service_name, "")
  broker_transport_mode     = try(local.gke.broker_transport_mode, "iap")
  broker_transport_audience = local.broker_iap_client_id
}
