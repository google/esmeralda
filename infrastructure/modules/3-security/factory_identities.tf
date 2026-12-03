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

module "factory_trust_domain" {
  count  = var.enable_agent_factory && var.enable_factory_gke ? 1 : 0
  source = "../_shared/agent_identity_trust_domain"

  project_id = local.factory_project_id
  org_id     = var.org_id
}

locals {
  factory_identities           = var.enable_agent_factory ? var.factory_identities : {}
  factory_project_id           = var.factory_project_id != "" ? var.factory_project_id : var.governance_project_id
  factory_gke_cluster_location = var.factory_gke_cluster_location != "" ? var.factory_gke_cluster_location : var.region

  # Deterministic GKE Agent Identity principals (SPIFFE I1) per (paying team x agent) KSA:
  # principal://<trust_domain>/resources/container/projects/<num>/locations/<loc>/clusters/<name>/ns/<ns>/sa/<account_id>.
  # Computed before the cluster exists so llm-gateway and iap-egress can wire callers & principal_teams without a cycle.
  factory_gke_identity_principals = var.enable_agent_factory && var.enable_factory_gke ? {
    for k, id in local.factory_identities :
    k => "principal://${module.factory_trust_domain[0].trust_domain}/resources/container/projects/${module.factory_trust_domain[0].project_number}/locations/${local.factory_gke_cluster_location}/clusters/${var.factory_gke_cluster_name}/ns/${var.factory_gke_runtime_namespace}/sa/${id.account_id}"
  } : {}

  # Write-only roles, on the factory project only (no read, no other project).
  factory_agent_telemetry_roles = [
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
    "roles/cloudtrace.agent",
  ]
  # Static keys (known at plan time); emails may be unknown until the accounts exist.
  # Includes both GSA emails (VM / I2 fallback) and GKE SPIFFE principals (I1, when enable_factory_gke).
  factory_agent_telemetry_members = merge(
    { for k, _ in local.factory_identities : "identity/${k}" => "serviceAccount:${google_service_account.factory_identity[k].email}" },
    { for k, principal in local.factory_gke_identity_principals : "gke_identity/${k}" => principal },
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

# Optional SA-scoped token-minting binding so the factory hub SA (google_service_account.factory_hub,
# factory_hub.tf) can mint short-lived per-agent credentials without static keys. Never granted to
# Agent Runtime identities.
resource "google_service_account_iam_member" "factory_identity_hub_token_creator" {
  for_each           = var.enable_agent_factory && var.factory_hub_sa_id != "" ? local.factory_identities : {}
  service_account_id = google_service_account.factory_identity[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.factory_hub[0].email}"
}
