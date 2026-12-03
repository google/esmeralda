# infrastructure/live/prd/layer-5-workloads/factories/scion-hub/terragrunt.hcl
# Layer 5 agent factory hub (env.yaml integrations.scion, runtime "vm", hub.vm.enabled): a
# single-node Scion Hub VM in the factory project behind a Cloud Run IAP proxy. Its service account,
# token-creator and Artifact Registry grants are layer 3; its subnet and firewall rule layer 2.
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
  scion    = try(local.env_vars.locals.integrations.scion, {})
  vm       = try(local.scion.hub.vm, {})
  enabled = (
    contains(try(local.env_vars.locals.integrations.enabled, []), "scion") &&
    try(local.scion.runtime, "vm") == "vm" &&
    try(local.vm.enabled, false)
  )

  release_repo  = lookup(local.env_vars.locals, "image_repository", "dev") == "release"
  image_digests = lookup(local.env_vars.locals, "image_digests", {})
  image_ref = {
    for k in ["harness_image", "proxy_image", "shell_image"] : k => (
      lookup(local.image_digests, try(local.vm[k], ""), "") != ""
      ? "${try(local.vm[k], "")}@${local.image_digests[try(local.vm[k], "")]}"
      : "${try(local.vm[k], "")}:${local.env_vars.locals.container_tag}"
    )
  }

  # Who may open the hub through IAP (users also become hub admins): user-local env file, never the repo.
  members = compact([for m in split(",", get_env("ESMERALDA_FACTORY_HUB_MEMBERS", "")) : trimspace(m)])

  # Optional custom OAuth 2.0 Client ID for programmatic Cloud Run IAP transport auth (used when
  # remote GKE runtime brokers / agents connect back to this Hub through IAP).
  broker_iap_client_id = trimspace(get_env("ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID", ""))
}

terraform {
  source = "../../../../../modules//5-workloads/factories/scion-hub-vm"
}

# Skipped by `run --all` unless the scion integration runs a Terraform-managed hub (env.yaml).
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
    factory_project_id   = "esm-factory-mock"
    cx_agents_project_id = "esm-cx-agents-mock"
    net_host_project_id  = "esm-net-host-mock"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "networking" {
  config_path = "../../../layer-2-networking"
  mock_outputs = {
    factory_subnet_id = "projects/mock/regions/us-central1/subnetworks/mock"
    dns_zone_name     = "esmeralda-private-dns-mock"
    entrypoint_domain = "esmeralda.internal"
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

dependency "security" {
  config_path = "../../../layer-3-security"
  mock_outputs = {
    factory_hub_sa_email      = "hub-mock@mock.iam.gserviceaccount.com"
    internal_ca_cert_pem      = ""
    factory_hub_tls_secret_id = ""
  }
  mock_outputs_allowed_terraform_commands = ["validate", "plan"]
  mock_outputs_merge_strategy_with_state  = "shallow"
}

inputs = {
  project_id  = dependency.projects.outputs.factory_project_id
  region      = local.env_vars.locals.region
  zone        = try(local.vm.zone, "${local.env_vars.locals.region}-c")
  environment = local.env_vars.locals.environment

  hub_name                  = try(local.vm.name, "factory")
  subnet_id                 = dependency.networking.outputs.factory_subnet_id
  network_tag               = try(local.scion.hub.network_tag, "factory-hub")
  hub_service_account_email = dependency.security.outputs.factory_hub_sa_email

  machine_type         = try(local.vm.machine_type, "e2-standard-4")
  boot_disk_gb         = try(local.vm.boot_disk_gb, 50)
  data_disk_gb         = try(local.vm.data_disk_gb, 200)
  scion_version        = try(local.vm.scion_version, "")
  scion_release_sha256 = try(local.vm.scion_sha256, "")

  # Images from this env's layer-0 repository, pinned to a digest at plan time: the agents' harness,
  # the hub's IAP proxy and the shell harness's image (approvers' execution containers).
  harness_image        = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref.harness_image}"
  proxy_image          = "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref.proxy_image}"
  shell_image          = try(local.vm.shell_image, "") == "" ? "" : "${local.release_repo ? dependency.cicd.outputs.release_repository_url : dependency.cicd.outputs.dev_repository_url}/${local.image_ref.shell_image}"
  internal_ca_cert_pem = dependency.security.outputs.internal_ca_cert_pem

  # Hub telemetry defaults (agents export to the factory project; the hub UI reads them back).
  agent_telemetry = try(local.vm.agent_telemetry, true)

  # Agents put a llm-gateway model project in their Vertex AI paths (llm-gateway allowed_projects).
  model_project_id = dependency.projects.outputs.cx_agents_project_id

  iap_members = local.members

  # Trust X-Forwarded-Proto from the Cloud Run IAP proxy's Direct VPC egress subnet, and configure
  # server.auth.transport (mode: iap) when the programmatic IAP OAuth Client ID is provided.
  trusted_proxies         = try(local.scion.subnet_cidr, "") != "" ? [local.scion.subnet_cidr] : []
  transport_oidc_audience = local.broker_iap_client_id

  # Internal VPC TLS (:8443) for in-cluster GKE brokers and agents (gated by Layer 3 when GKE is enabled).
  internal_tls_secret_id = try(dependency.security.outputs.factory_hub_tls_secret_id, "")
  internal_tls_hostname  = try(dependency.security.outputs.factory_hub_tls_secret_id, "") != "" ? "scion-hub.${dependency.networking.outputs.entrypoint_domain}" : ""
  dns_zone_project_id    = dependency.projects.outputs.net_host_project_id
  dns_zone_name          = dependency.networking.outputs.dns_zone_name
}
