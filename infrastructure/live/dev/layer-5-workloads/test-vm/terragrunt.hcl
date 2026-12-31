# infrastructure/live/dev/layer-5-workloads/test-vm/terragrunt.hcl
include "root" {
  path = find_in_parent_folders("root.hcl")
}

terraform {
  source = "../../../../modules//5-workloads/test-vm"
}

dependency "projects" {
  config_path = "../../layer-1-projects"
}

dependency "networking" {
  config_path = "../../layer-2-networking"
}

dependency "security" {
  config_path = "../../layer-3-security"
}

dependency "governance" {
  config_path = "../../layer-4-governance"
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
}

inputs = {
  project_id                  = dependency.projects.outputs.cx_agents_project_id
  region                      = local.env_vars.locals.region
  subnet_id                   = dependency.networking.outputs.subnet_id
  service_account_email       = dependency.security.outputs.test_vm_sa_email
  environment                 = local.env_vars.locals.environment
  entrypoint_domain           = dependency.networking.outputs.entrypoint_domain
  entrypoint_address          = dependency.networking.outputs.entrypoint_address
  internal_ca_cert_pem        = dependency.security.outputs.internal_ca_cert_pem
  governance_project_id       = dependency.projects.outputs.governance_project_id
  alert_notification_channels = dependency.governance.outputs.alert_notification_channels
}
