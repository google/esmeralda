# infrastructure/modules/3-security/factory_identities.tf
#
# Per-role GCP Service Accounts for the optional agent factory integration (env.yaml
# integrations.enabled contains "scion"), created in the factory project that layer 1 creates.
# Gated on var.enable_agent_factory (default false), so environments without the integration plan
# zero changes. Each role maps to team `factory` (cost centre `cc-platform-factory`) in
# catalog/teams/factory/ for FinOps chargeback via principal_teams. None of them holds a project
# role: they only exist to be named, attributable callers (e.g. of the llm-gateway proxy, through
# allowed_callers + caller_workloads). The factory hub's own service account (factory_hub.tf, from
# var.factory_hub_sa_id) gets roles/iam.serviceAccountTokenCreator on each of them so it can
# mint short-lived tokens for its sandboxes without keys.

locals {
  factory_role_catalog = {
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

  # Only the roles listed in var.factory_roles (env.yaml integrations.scion.roles).
  factory_roles = {
    for role, cfg in local.factory_role_catalog : role => cfg if contains(var.factory_roles, role)
  }

  factory_project_id = var.factory_project_id != "" ? var.factory_project_id : var.governance_project_id
}

resource "google_service_account" "factory_role_sa" {
  for_each     = var.enable_agent_factory ? local.factory_roles : {}
  account_id   = each.value.account_id
  display_name = each.value.display_name
  description  = each.value.description
  project      = local.factory_project_id

  lifecycle {
    precondition {
      condition     = var.factory_runtime == "vm"
      error_message = "integrations.scion.runtime = ${var.factory_runtime} is not wired yet; only \"vm\" is. See infrastructure/modules/5-workloads/factories/scion-gke for the GKE path."
    }
  }
}

# Optional SA-scoped token-minting binding so the factory hub SA (google_service_account.factory_hub,
# factory_hub.tf) can mint short-lived per-role credentials without static keys. Never granted to
# Agent Runtime identities.
resource "google_service_account_iam_member" "factory_hub_token_creator" {
  for_each           = var.enable_agent_factory && var.factory_hub_sa_id != "" ? local.factory_roles : {}
  service_account_id = google_service_account.factory_role_sa[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.factory_hub[0].email}"
}
