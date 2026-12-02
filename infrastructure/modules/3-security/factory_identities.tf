# infrastructure/modules/3-security/factory_identities.tf
#
# Service accounts of the optional agent factory integration (env.yaml integrations.enabled contains
# "scion"), created in the factory project that layer 1 creates, from the catalog
# (catalog/.resolved/<env>.json):
#
#   google_service_account.factory_identity  one per (paying team x agent), `factory_identities`:
#                                            fa-<team code>-<agent code>-<env>. A team that runs the
#                                            factory in its own Scion project runs every agent as its
#                                            own account for it, so principal_teams bills the team;
#                                            the agent's owner team comes from the catalog.
#   google_service_account.factory_agent     the legacy per-agent accounts of the first-release agents
#                                            (sa-factory-<role>-<env>), kept until the hub cutover.
#
# Gated on var.enable_agent_factory (default false), so environments without the integration plan
# zero changes. They exist to be named, attributable callers (e.g. of the llm-gateway proxy, through
# allowed_callers + caller_workloads). Their only project roles are the three telemetry writers on
# the factory project (var.factory_agent_telemetry, factory_agent_telemetry below): sciontool, the
# init process of every agent container, exports the agent's logs, metrics and traces with the
# agent's own (assigned) account, which the hub UI reads back. The factory hub's own
# service account (factory_hub.tf, from var.factory_hub_sa_id) gets
# roles/iam.serviceAccountTokenCreator on each of them so it can mint short-lived tokens for its
# sandboxes without keys.

locals {
  factory_agents     = var.enable_agent_factory ? var.factory_agents : {}
  factory_identities = var.enable_agent_factory ? var.factory_identities : {}
  factory_project_id = var.factory_project_id != "" ? var.factory_project_id : var.governance_project_id

  # Write-only roles, on the factory project only (no read, no other project).
  factory_agent_telemetry_roles = [
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/cloudtrace.agent",
  ]
  # Static keys (known at plan time); emails may be unknown until the accounts exist.
  factory_agent_telemetry_members = merge(
    { for k, _ in local.factory_identities : "identity/${k}" => "serviceAccount:${google_service_account.factory_identity[k].email}" },
    { for k, _ in local.factory_agents : "agent/${k}" => "serviceAccount:${google_service_account.factory_agent[k].email}" },
  )
  factory_agent_telemetry_bindings = {
    for pair in setproduct(keys(local.factory_agent_telemetry_members), local.factory_agent_telemetry_roles) : "${pair[0]}/${pair[1]}" => {
      member = local.factory_agent_telemetry_members[pair[0]]
      role   = pair[1]
    }
  }
}

resource "google_project_iam_member" "factory_agent_telemetry" {
  for_each = var.enable_agent_factory && var.factory_agent_telemetry ? local.factory_agent_telemetry_bindings : {}
  project  = local.factory_project_id
  role     = each.value.role
  member   = each.value.member
}

resource "google_service_account" "factory_identity" {
  for_each     = var.enable_agent_factory ? local.factory_identities : {}
  account_id   = each.value.account_id
  display_name = "Esmeralda factory ${each.value.agent} for team ${each.value.team}"
  description  = "Agent factory: ${each.value.agent} (maintained by team ${each.value.owner_team}) running for team ${each.value.team}, which pays for its calls."
  project      = local.factory_project_id

  lifecycle {
    precondition {
      condition     = var.factory_runtime == "vm"
      error_message = "integrations.scion.runtime = ${var.factory_runtime} is not wired yet; only \"vm\" is. See infrastructure/modules/5-workloads/factories/scion-gke for the GKE path."
    }
  }
}

resource "google_service_account_iam_member" "factory_identity_hub_token_creator" {
  for_each           = var.enable_agent_factory && var.factory_hub_sa_id != "" ? local.factory_identities : {}
  service_account_id = google_service_account.factory_identity[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.factory_hub[0].email}"
}

resource "google_service_account" "factory_agent" {
  for_each     = var.enable_agent_factory ? local.factory_agents : {}
  account_id   = each.value.account_id
  display_name = "Esmeralda factory agent ${each.key}"
  description  = substr("Factory agent ${each.key}, maintained by team ${each.value.owner_team}. ${each.value.description}", 0, 256)
  project      = local.factory_project_id

  lifecycle {
    precondition {
      condition     = var.factory_runtime == "vm"
      error_message = "integrations.scion.runtime = ${var.factory_runtime} is not wired yet; only \"vm\" is. See infrastructure/modules/5-workloads/factories/scion-gke for the GKE path."
    }
  }
}

# Optional SA-scoped token-minting binding so the factory hub SA (google_service_account.factory_hub,
# factory_hub.tf) can mint short-lived per-agent credentials without static keys. Never granted to
# Agent Runtime identities.
resource "google_service_account_iam_member" "factory_hub_token_creator" {
  for_each           = var.enable_agent_factory && var.factory_hub_sa_id != "" ? local.factory_agents : {}
  service_account_id = google_service_account.factory_agent[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.factory_hub[0].email}"
}

# The four agents of the first factory release were keyed by role (builder, reviewer, lead,
# dev-tester); they keep their service accounts (same account ids) and bindings, only the addresses
# move. Role keys that were never in a state are no-ops.
moved {
  from = google_service_account.factory_role_sa["builder"]
  to   = google_service_account.factory_agent["esmeralda-builder"]
}
moved {
  from = google_service_account.factory_role_sa["reviewer"]
  to   = google_service_account.factory_agent["esmeralda-reviewer"]
}
moved {
  from = google_service_account.factory_role_sa["lead"]
  to   = google_service_account.factory_agent["esmeralda-lead"]
}
moved {
  from = google_service_account.factory_role_sa["dev-tester"]
  to   = google_service_account.factory_agent["esmeralda-dev-tester"]
}
moved {
  from = google_service_account_iam_member.factory_hub_token_creator["builder"]
  to   = google_service_account_iam_member.factory_hub_token_creator["esmeralda-builder"]
}
moved {
  from = google_service_account_iam_member.factory_hub_token_creator["reviewer"]
  to   = google_service_account_iam_member.factory_hub_token_creator["esmeralda-reviewer"]
}
moved {
  from = google_service_account_iam_member.factory_hub_token_creator["lead"]
  to   = google_service_account_iam_member.factory_hub_token_creator["esmeralda-lead"]
}
moved {
  from = google_service_account_iam_member.factory_hub_token_creator["dev-tester"]
  to   = google_service_account_iam_member.factory_hub_token_creator["esmeralda-dev-tester"]
}
moved {
  from = google_service_account_iam_member.factory_hub_vm_token_creator["builder"]
  to   = google_service_account_iam_member.factory_hub_vm_token_creator["esmeralda-builder"]
}
moved {
  from = google_service_account_iam_member.factory_hub_vm_token_creator["reviewer"]
  to   = google_service_account_iam_member.factory_hub_vm_token_creator["esmeralda-reviewer"]
}
moved {
  from = google_service_account_iam_member.factory_hub_vm_token_creator["lead"]
  to   = google_service_account_iam_member.factory_hub_vm_token_creator["esmeralda-lead"]
}
moved {
  from = google_service_account_iam_member.factory_hub_vm_token_creator["dev-tester"]
  to   = google_service_account_iam_member.factory_hub_vm_token_creator["esmeralda-dev-tester"]
}
