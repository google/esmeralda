# ==============================================================================
# SUBMODULE 7: SEMANTIC GOVERNANCE (NATURAL LANGUAGE CONSTRAINTS) POLICY MANIFEST
# ==============================================================================
# Compiles Natural Language Constraints (NLC) and access bindings (uap_bindings)
# into a versioned policy manifest (geap.semantic-governance/v1), exposed as an
# output and optionally published to Secret Manager.
#
# MANIFEST ONLY, NOT ENFORCED: this module configures nothing on the Central
# Agent Gateway or any other component. No tool call is evaluated against these
# constraints today. Access is enforced by the per-target IAP egress grants
# (layer-5-workloads/iap-egress) and optional Model Armor (6_agent_gateway).
# The manifest is a contract for a future or external enforcement point:
#   - https://docs.cloud.google.com/gemini-enterprise-agent-platform/govern/policies/semantic-governance-overview
#   - https://docs.cloud.google.com/gemini-enterprise-agent-platform/govern/policies/overview-uap

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0"
    }
  }
}

locals {
  default_semantic_governance_policies = {
    "notifications-nlc" = {
      policy_id         = "notifications-nlc"
      target_mcp_server = "notifications"
      tools             = ["send_customer_update", "create_support_ticket_note", "list_notifications"]
      principal         = "order-ops-specialist"
      enforcement_mode  = var.enforcement_mode
      natural_language_constraints = [
        "Allow send_customer_update only for the customer ID associated with the active order in the user's request, referencing Garimpo (@${var.internal_support_domain}).",
        "Deny send_customer_update if the message contains unmasked payment card numbers or unrelated customer PII.",
        "Allow list_notifications only for the customer associated with the active order in the user's request.",
      ]
    }

    "customers-nlc" = {
      policy_id         = "customers-nlc"
      target_mcp_server = "customers"
      tools             = ["get_customer", "lookup_customer_by_email"]
      principal         = "order-ops-specialist"
      enforcement_mode  = var.enforcement_mode
      natural_language_constraints = [
        "Allow get_customer and lookup_customer_by_email only for the customer ID or email address explicitly named in the initiating user request.",
        "Deny returning profiles of customers unrelated to the active request.",
      ]
    }

    "orders-nlc" = {
      policy_id         = "orders-nlc"
      target_mcp_server = "orders"
      tools             = ["get_order", "list_customer_orders", "get_shipment_status"]
      principal         = "order-ops-specialist"
      enforcement_mode  = var.enforcement_mode
      natural_language_constraints = [
        "Allow get_order and list_customer_orders only for the order ID or customer explicitly named in the initiating user request.",
        "Deny bulk enumeration of orders across unrelated customers in a single turn.",
      ]
    }

    "refunds-nlc" = {
      policy_id         = "refunds-nlc"
      target_mcp_server = "refunds"
      tools             = ["check_refund_eligibility", "initiate_refund"]
      principal         = "order-ops-specialist"
      enforcement_mode  = var.enforcement_mode
      natural_language_constraints = [
        "Allow initiate_refund only after check_refund_eligibility confirms eligibility and for the order explicitly requested by the user.",
      ]
    }
  }

  custom_semantic_governance_policies = {
    for policy_id, policy in var.custom_policies :
    policy_id => {
      policy_id                    = policy_id
      target_mcp_server            = policy.target_mcp_server
      tools                        = policy.tools
      principal                    = policy.principal
      enforcement_mode             = coalesce(policy.enforcement_mode, var.enforcement_mode)
      natural_language_constraints = policy.natural_language_constraints
    }
  }

  semantic_governance_policies = merge(
    local.default_semantic_governance_policies,
    local.custom_semantic_governance_policies,
  )

  # Access bindings pairing SPIFFE principals with targets and NLC policy refs.
  # Descriptive only: the enforced caller lists are the catalog callers
  # (per-target roles/iap.egressor, iap-egress unit).
  uap_bindings = {
    "a2a-order-ops-specialist" = {
      uap_id               = "a2a-order-ops-specialist"
      target_service       = "order-ops-specialist"
      protocol             = "a2a"
      role                 = "roles/iap.egressor"
      allowed_principals   = ["support-assistant"]
      denied_principals    = []
      tools                = []
      semantic_policy_refs = []
    }

    "mcp-notifications" = {
      uap_id               = "mcp-notifications"
      target_service       = "notifications"
      protocol             = "mcp"
      role                 = "roles/iap.egressor"
      allowed_principals   = ["order-ops-specialist"]
      denied_principals    = ["support-assistant"]
      tools                = ["send_customer_update", "create_support_ticket_note", "list_notifications"]
      semantic_policy_refs = ["notifications-nlc"]
    }

    "mcp-customers" = {
      uap_id               = "mcp-customers"
      target_service       = "customers"
      protocol             = "mcp"
      role                 = "roles/iap.egressor"
      allowed_principals   = ["order-ops-specialist"]
      denied_principals    = ["support-assistant"]
      tools                = ["get_customer", "lookup_customer_by_email"]
      semantic_policy_refs = ["customers-nlc"]
    }

    # Read-only policy lookup reachable by both agents (catalog callers), so no
    # NLC policy: the manifest only lists the tools.
    "mcp-knowledge-base" = {
      uap_id               = "mcp-knowledge-base"
      target_service       = "knowledge-base"
      protocol             = "mcp"
      role                 = "roles/iap.egressor"
      allowed_principals   = ["support-assistant", "order-ops-specialist"]
      denied_principals    = []
      tools                = ["search_policies", "get_policy"]
      semantic_policy_refs = []
    }

    "mcp-orders" = {
      uap_id               = "mcp-orders"
      target_service       = "orders"
      protocol             = "mcp"
      role                 = "roles/iap.egressor"
      allowed_principals   = ["order-ops-specialist"]
      denied_principals    = ["support-assistant"]
      tools                = ["get_order", "list_customer_orders", "get_shipment_status"]
      semantic_policy_refs = ["orders-nlc"]
    }

    "mcp-refunds" = {
      uap_id               = "mcp-refunds"
      target_service       = "refunds"
      protocol             = "mcp"
      role                 = "roles/iap.egressor"
      allowed_principals   = ["order-ops-specialist"]
      denied_principals    = ["support-assistant"]
      tools                = ["check_refund_eligibility", "initiate_refund"]
      semantic_policy_refs = ["refunds-nlc"]
    }
  }

  semantic_governance_active = (
    var.enable_semantic_governance ||
    var.content_safety_provider == "agent_gateway"
  )

  policy_bundle = {
    schema_version               = "geap.semantic-governance/v1"
    environment                  = var.environment
    region                       = var.region
    enabled                      = local.semantic_governance_active
    secret_publication_enabled   = var.enable_semantic_governance
    enforcement_mode             = var.enforcement_mode
    content_safety_provider      = var.content_safety_provider
    egress_allowlist_provider    = var.egress_allowlist_provider
    semantic_governance_policies = local.semantic_governance_policies
    uap_bindings                 = local.uap_bindings
  }

  policy_bundle_json = jsonencode(local.policy_bundle)
}

resource "terraform_data" "semantic_governance_contract" {
  input = local.policy_bundle

  lifecycle {
    precondition {
      condition = alltrue([
        for policy in values(local.semantic_governance_policies) :
        length(policy.tools) > 0 && length(policy.natural_language_constraints) > 0
      ])
      error_message = "Every GEAP Semantic Governance policy must declare at least one target tool and one Natural Language Constraint (NLC)."
    }

    precondition {
      condition = alltrue([
        for policy in values(local.semantic_governance_policies) :
        trimspace(policy.principal) != "" && policy.principal != "*" && !strcontains(policy.principal, "/*")
      ])
      error_message = "GEAP Semantic Governance policies must bind an explicit workload principal (wildcard principals are forbidden)."
    }

    precondition {
      condition     = !var.enable_semantic_governance || trimspace(var.governance_project_id) != ""
      error_message = "governance_project_id must be non-empty when enable_semantic_governance = true."
    }
  }
}

# Optional Secret Manager artifact publication in the central governance project
# when enable_semantic_governance = true. Defaults to disabled so offline plans
# and unit tests run without requiring live GCP API calls or unreleased provider
# resources.
resource "google_secret_manager_secret" "semantic_governance_bundle" {
  count     = var.enable_semantic_governance ? 1 : 0
  project   = var.governance_project_id
  secret_id = "esmeralda-semantic-governance-policies-${var.environment}"

  replication {
    auto {}
  }

  labels = {
    environment = var.environment
    component   = "semantic-governance"
    managed_by  = "terraform"
  }
}

resource "google_secret_manager_secret_version" "semantic_governance_bundle" {
  count       = var.enable_semantic_governance ? 1 : 0
  secret      = google_secret_manager_secret.semantic_governance_bundle[0].id
  secret_data = local.policy_bundle_json
}
