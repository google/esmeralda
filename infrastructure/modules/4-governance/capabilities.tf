# ==============================================================================
# CAPABILITY-BASED GOVERNANCE CONTRACT
# ==============================================================================
# Agent Gateway is Esmeralda's governance plane for agent traffic. Apigee can
# optionally add API-management capabilities, such as partner access, API
# products and token quotas, through independent modules selected per
# capability in env.yaml.

locals {
  allowed_capability_providers = ["none", "agent_gateway", "apigee"]
  allowed_apigee_env_types     = ["BASE", "INTERMEDIATE", "COMPREHENSIVE"]

  implemented_capability_providers = {
    egress_allowlist = ["agent_gateway"]
    content_safety   = ["none", "agent_gateway"]
    partner_access   = ["none", "apigee"]
    token_quota      = ["none", "apigee"]
    usage_metering   = ["none", "agent_gateway", "apigee"]
    cross_cloud      = ["none", "agent_gateway", "apigee"]
    model_gateway    = ["none", "apigee"]
  }

  apigee_capabilities = [
    for k, v in var.governance_config.capabilities : k
    if v == "apigee"
  ]

  effective_capability_routing = {
    for capability, provider in var.governance_config.capabilities :
    capability => {
      provider                    = provider
      semantic_governance_enabled = capability == "content_safety" && provider == "agent_gateway"
      uap_enforcement_enabled     = capability == "egress_allowlist" && provider == "agent_gateway"
    }
  }
}

variable "governance_config" {
  description = <<-EOT
    Per-environment governance plane configuration (env.yaml governance block):
      apigee:       platform toggle (enabled, byo, environment_type)
      capabilities: provider selection per governance capability ("agent_gateway", "apigee", or "none")
  EOT
  type = object({
    apigee = optional(object({
      enabled          = optional(bool, false)
      byo              = optional(bool, false)
      environment_type = optional(string, "BASE")
    }), {})
    capabilities = optional(object({
      egress_allowlist = optional(string, "agent_gateway")
      content_safety   = optional(string, "agent_gateway")
      partner_access   = optional(string, "none")
      token_quota      = optional(string, "none")
      usage_metering   = optional(string, "agent_gateway")
      cross_cloud      = optional(string, "agent_gateway")
      model_gateway    = optional(string, "none")
    }), {})
  })
  default  = {}
  nullable = false

  validation {
    condition     = contains(["BASE", "INTERMEDIATE", "COMPREHENSIVE"], var.governance_config.apigee.environment_type)
    error_message = "governance_config.apigee.environment_type must be one of: BASE, INTERMEDIATE, COMPREHENSIVE."
  }

  validation {
    condition = alltrue([
      for provider in values(var.governance_config.capabilities) :
      contains(["none", "agent_gateway", "apigee"], provider)
    ])
    error_message = "Every capability in governance_config.capabilities must use an allowed provider: \"none\", \"agent_gateway\", or \"apigee\"."
  }

  validation {
    condition     = var.governance_config.capabilities.egress_allowlist != "none"
    error_message = "governance_config.capabilities.egress_allowlist cannot be \"none\": agent egress must always be governed."
  }

  validation {
    condition     = var.governance_config.capabilities.egress_allowlist != "apigee"
    error_message = "governance_config.capabilities.egress_allowlist = \"apigee\" is not implemented yet (use \"agent_gateway\"; see docs/src/3-agentops-and-lifecycle/04-capability-based-governance.md)."
  }

  validation {
    condition     = var.governance_config.capabilities.content_safety != "apigee"
    error_message = "governance_config.capabilities.content_safety = \"apigee\" is not implemented yet (use \"agent_gateway\" or \"none\"; see docs/src/3-agentops-and-lifecycle/04-capability-based-governance.md)."
  }

  validation {
    condition     = var.governance_config.capabilities.partner_access != "agent_gateway"
    error_message = "governance_config.capabilities.partner_access = \"agent_gateway\" is not implemented yet (use \"apigee\" or \"none\"; see docs/src/3-agentops-and-lifecycle/04-capability-based-governance.md)."
  }

  validation {
    condition     = var.governance_config.capabilities.token_quota != "agent_gateway"
    error_message = "governance_config.capabilities.token_quota = \"agent_gateway\" is not implemented yet (use \"apigee\" or \"none\"; see docs/src/3-agentops-and-lifecycle/04-capability-based-governance.md)."
  }

  validation {
    condition = (
      var.governance_config.apigee.enabled ||
      alltrue([for provider in values(var.governance_config.capabilities) : provider != "apigee"])
    )
    error_message = "Capabilities cannot use provider \"apigee\" when governance_config.apigee.enabled is false."
  }

  validation {
    condition = (
      var.governance_config.capabilities.token_quota != "apigee" ||
      contains(["INTERMEDIATE", "COMPREHENSIVE"], var.governance_config.apigee.environment_type)
    )
    error_message = "governance_config.capabilities.token_quota = \"apigee\" requires governance_config.apigee.environment_type to be \"INTERMEDIATE\" or \"COMPREHENSIVE\" (LLMTokenQuota is not supported on BASE environments)."
  }

  # The partner proxies call the cross-cloud shared flow (FC-Cross-Cloud), and Apigee refuses to
  # deploy a proxy whose shared flow is not deployed in the environment. The cross-cloud unit deploys
  # it (with its trusted-issuer KVM, empty by default, so cross-cloud credentials are rejected).
  validation {
    condition = (
      var.governance_config.capabilities.partner_access != "apigee" ||
      var.governance_config.capabilities.cross_cloud == "apigee"
    )
    error_message = "governance_config.capabilities.partner_access = \"apigee\" requires cross_cloud = \"apigee\": the partner proxies call the cross-cloud shared flow, which must be deployed in the environment."
  }

  # Agent -> model egress: "none" = agents call Vertex AI directly (workload usage records only);
  # "apigee" = through the llm-gateway proxy (verified caller, per-caller LLMTokenQuota, gateway
  # usage records), which writes to the usage-metering data collectors.
  validation {
    condition = (
      contains(["none", "apigee"], var.governance_config.capabilities.model_gateway) &&
      (var.governance_config.capabilities.model_gateway != "apigee" || (
        var.governance_config.capabilities.usage_metering == "apigee" &&
        contains(["INTERMEDIATE", "COMPREHENSIVE"], var.governance_config.apigee.environment_type)
      ))
    )
    error_message = "governance_config.capabilities.model_gateway must be \"none\" or \"apigee\"; \"apigee\" requires usage_metering = \"apigee\" and an INTERMEDIATE or COMPREHENSIVE Apigee environment."
  }

  # The entry point only enables its Apigee backend with partner_access = "apigee"; the llm-gateway
  # host (apigee.<domain>) is routed through that backend.
  validation {
    condition = (
      var.governance_config.capabilities.model_gateway != "apigee" ||
      var.governance_config.capabilities.partner_access == "apigee"
    )
    error_message = "governance_config.capabilities.model_gateway = \"apigee\" requires partner_access = \"apigee\": the entry point routes apigee.<domain> through its Apigee backend, which partner_access enables."
  }
}

resource "terraform_data" "capabilities_contract" {
  input = {
    apigee       = var.governance_config.apigee
    capabilities = var.governance_config.capabilities
  }

  lifecycle {
    precondition {
      condition     = var.governance_config.apigee.enabled || length(local.apigee_capabilities) == 0
      error_message = "Apigee capability modules [${join(", ", local.apigee_capabilities)}] require governance_config.apigee.enabled = true."
    }

    precondition {
      condition = (
        var.governance_config.capabilities.token_quota != "apigee" ||
        contains(["INTERMEDIATE", "COMPREHENSIVE"], var.governance_config.apigee.environment_type)
      )
      error_message = "token_quota = \"apigee\" requires an INTERMEDIATE or COMPREHENSIVE Apigee environment (current: ${var.governance_config.apigee.environment_type})."
    }
  }
}

output "capabilities" {
  value       = terraform_data.capabilities_contract.output.capabilities
  description = "Active provider map for each governance capability (egress_allowlist, content_safety, partner_access, token_quota, usage_metering, cross_cloud, model_gateway)."
}

output "apigee_enabled" {
  value       = terraform_data.capabilities_contract.output.apigee.enabled
  description = "Whether the optional Apigee API-management platform is enabled in governance_config."
}

output "effective_capability_routing" {
  value       = local.effective_capability_routing
  description = "Resolved capability routing metadata, including semantic_governance_enabled and uap_enforcement_enabled flags. Metadata only: semantic_governance_enabled does not turn on any enforcement (the NLC manifest is not enforced)."
}

# 8. Submodule 7: Semantic Governance (Natural Language Constraints) policy manifest.
# Manifest only: configures nothing on the Central Agent Gateway.
module "semantic_governance" {
  source = "./modules/7_semantic_governance"

  governance_project_id      = var.governance_project_id
  environment                = var.environment
  region                     = var.region
  enable_semantic_governance = var.enable_semantic_governance
  enforcement_mode           = var.semantic_governance_enforcement_mode
  custom_policies            = var.custom_semantic_governance_policies
  content_safety_provider    = terraform_data.capabilities_contract.output.capabilities.content_safety
  egress_allowlist_provider  = terraform_data.capabilities_contract.output.capabilities.egress_allowlist
}

