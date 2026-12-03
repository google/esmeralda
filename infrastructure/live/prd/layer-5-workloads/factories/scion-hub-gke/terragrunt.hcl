# infrastructure/live/prd/layer-5-workloads/factories/scion-hub-gke/terragrunt.hcl
# Layer 5 agent factory Scion Hub on GKE (Phase 3B, env.yaml integrations.scion.hub.gke.enabled):
# runs the standalone Scion Hub Deployment inside ns scion-system (pvc SQLite default in dev,
# Cloud SQL Postgres + GCS + GCPSM in prd HA), fronted by a GKE Internal LoadBalancer Service
# and Esmeralda's Cloud Run IAP proxy (zero external node IPs, zero custom DNS).
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  scion    = try(local.env_vars.locals.integrations.scion, {})
  gke      = try(local.scion.gke, {})
  hub_gke  = try(local.scion.hub.gke, {})
  enabled = (
    contains(try(local.env_vars.locals.integrations.enabled, []), "scion") &&
    try(local.gke.enabled, false) &&
    try(local.hub_gke.enabled, false)
  )

  release_repo  = lookup(local.env_vars.locals, "image_repository", "dev") == "release"
  image_digests = lookup(local.env_vars.locals, "image_digests", {})
  default_images = {
    hub_image       = "scion-broker"
    proxy_image     = "scion-hub-iap-proxy"
    tls_proxy_image = "scion-hub-tls-proxy"
  }
  image_ref = {
    for k, default_name in local.default_images : k => (
      lookup(local.image_digests, try(local.hub_gke[k], default_name), "") != ""
      ? "${try(local.hub_gke[k], default_name)}@${local.image_digests[try(local.hub_gke[k], default_name)]}"
      : "${try(local.hub_gke[k], default_name)}:${local.env_vars.locals.container_tag}"
    )
  }

  # Who may open the hub through IAP (users also become hub admins): user-local env file, never the repo.
  members = compact([for m in split(",", get_env("ESMERALDA_FACTORY_HUB_MEMBERS", "")) : trimspace(m)])

  # Optional custom OAuth 2.0 Client IDs for programmatic IAP access (`esmeralda factory --auth iap`
  # or remote brokers): sourced from user-local env file, never hardcoded in the repository.
  hub_oauth_client_id  = trimspace(get_env("ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_ID", ""))
  broker_iap_client_id = trimspace(get_env("ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID", ""))
  programmatic_clients = distinct(compact([local.hub_oauth_client_id, local.broker_iap_client_id]))

  # Trust X-Forwarded-* only from the factory subnet (Cloud Run IAP proxy Direct VPC egress /
  # GKE node SNAT). Never include local.gke.pods_cidr so untrusted agent Pods cannot spoof
  # X-Forwarded-Proto: https on the plaintext :8080 listener.
  trusted_proxies = compact([
    try(local.scion.subnet_cidr, ""),
  ])
}

terraform {
  source = "../../../../../modules//5-workloads/factories/scion-hub-gke"
}

# Skipped by `run --all` unless integrations.enabled contains "scion", gke.enabled is true,
# and hub.gke.enabled is true.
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
    factory_subnet_id = "projects/mock/regions/us-central1/subnetworks/mock"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "security" {
  config_path = "../../../layer-3-security"
  mock_outputs = {
    factory_hub_sa_email      = "hub-mock@mock.iam.gserviceaccount.com"
    factory_hub_tls_secret_id = ""
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "scion_gke" {
  config_path = "../scion-gke"
  enabled     = local.enabled
  mock_outputs = {
    cluster_endpoint       = "127.0.0.1"
    cluster_ca_certificate = ""
    system_namespace       = "scion-system"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "scion_gke_k8s" {
  config_path = "../scion-gke-k8s"
  enabled     = local.enabled
  mock_outputs = {
    system_namespace = "scion-system"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

inputs = {
  project_id  = dependency.projects.outputs.factory_project_id
  region      = local.env_vars.locals.region
  environment = local.env_vars.locals.environment

  cluster_endpoint       = dependency.scion_gke.outputs.cluster_endpoint
  cluster_ca_certificate = dependency.scion_gke.outputs.cluster_ca_certificate
  subnet_id              = dependency.networking.outputs.factory_subnet_id
  system_namespace       = dependency.scion_gke_k8s.outputs.system_namespace

  hub_name                  = try(local.hub_gke.name, "gke")
  hub_service_account_email = dependency.security.outputs.factory_hub_sa_email

  hub_image              = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref.hub_image}"
  proxy_image            = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref.proxy_image}"
  tls_proxy_image        = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref.tls_proxy_image}"
  internal_tls_secret_id = try(dependency.security.outputs.factory_hub_tls_secret_id, "")
  agent_image_registry   = local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url

  hub_storage_mode      = try(local.hub_gke.storage_mode, "pvc")
  hub_pvc_size          = try(local.hub_gke.pvc_size, "10Gi")
  hub_pvc_storage_class = try(local.hub_gke.pvc_storage_class, "standard-rwo")
  hub_replicas          = try(local.hub_gke.replicas, 1)

  cloudsql_instance_connection_name = try(local.hub_gke.cloudsql_instance, "")
  cloudsql_db_name                  = try(local.hub_gke.cloudsql_db_name, "scion")
  cloudsql_private_ip               = try(local.hub_gke.cloudsql_private, true)
  hub_gcs_bucket                    = try(local.hub_gke.gcs_bucket, "")

  agent_telemetry          = try(local.hub_gke.agent_telemetry, true)
  iap_members              = local.members
  iap_programmatic_clients = local.programmatic_clients
  trusted_proxies          = local.trusted_proxies
  iap_proxy_source_cidrs   = local.trusted_proxies

  webhook_gateway_name = try(local.hub_gke.webhook_gateway, "")
}
