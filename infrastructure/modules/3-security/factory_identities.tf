# infrastructure/modules/3-security/factory_identities.tf
#
# Per-role GCP Service Accounts for the autonomous Scion agent factory.
# Gated on var.enable_agent_factory (default false) so existing dev/prd plans have zero diff.
# Each role maps to team `factory` (cost centre `cc-platform-factory`) in catalog/teams/factory/
# for FinOps chargeback via principal_teams.

locals {
  factory_roles = {
    builder = {
      account_id   = "sa-factory-builder-${var.environment}"
      display_name = "Esmeralda Factory Builder Service Account"
      description  = "Scion agent factory builder role (code authoring and local builds); billed to team factory."
    }
    reviewer = {
      account_id   = "sa-factory-reviewer-${var.environment}"
      display_name = "Esmeralda Factory Reviewer Service Account"
      description  = "Scion agent factory reviewer role (PR diff review and guard checks); billed to team factory."
    }
    lead = {
      account_id   = "sa-factory-lead-${var.environment}"
      display_name = "Esmeralda Factory Lead Service Account"
      description  = "Scion agent factory lead role (task orchestration and coordination); billed to team factory."
    }
    dev-tester = {
      account_id   = "sa-factory-dev-tester-${var.environment}"
      display_name = "Esmeralda Factory Dev-Tester Service Account"
      description  = "Scion agent factory dev-tester role (live dev verification); billed to team factory."
    }
  }

  factory_project_id = var.factory_project_id != "" ? var.factory_project_id : var.governance_project_id
}

resource "google_service_account" "factory_role_sa" {
  for_each     = var.enable_agent_factory ? local.factory_roles : {}
  account_id   = each.value.account_id
  display_name = each.value.display_name
  description  = each.value.description
  project      = local.factory_project_id
}

# Optional SA-scoped token-minting binding so the Scion factory hub SA can mint short-lived
# per-role credentials without static keys. Never granted to Agent Runtime identities.
resource "google_service_account_iam_member" "factory_hub_token_creator" {
  for_each           = var.enable_agent_factory && var.factory_hub_sa_email != "" ? local.factory_roles : {}
  service_account_id = google_service_account.factory_role_sa[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${var.factory_hub_sa_email}"
}
