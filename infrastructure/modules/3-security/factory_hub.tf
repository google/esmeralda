# infrastructure/modules/3-security/factory_hub.tf
#
# Identity of the agent factory hub (env.yaml integrations.scion.hub): the service account the hub
# VM runs as. Created here, in the same layer as the per-agent service accounts and the
# token-creator bindings on them (factory_identities.tf), so a fresh environment applies layer 1 ->
# layer 5 in one pass: the bindings reference this resource, and the layer-5 unit
# factories/scion-hub only consumes its email.
#
#   google_service_account.factory_hub     var.factory_hub_sa_id (integrations.scion.hub.service_account_id):
#                                          THE hub account. var.factory_hub_adopt_existing_sa imports an
#                                          account an earlier out-of-band install created (one time, then
#                                          a no-op), instead of creating it.
#   google_service_account.factory_hub_vm  var.factory_hub_vm_sa_id (integrations.scion.hub.vm.service_account_id),
#                                          only when it differs from the hub account: a second hub next to
#                                          the first (a test, or a blue/green cutover) with the same grants.
#
# Least privilege compared with the upstream single-node installer (scripts/single-node-vm/deploy.sh):
#   - logging.logWriter, monitoring.metricWriter, cloudtrace.agent: kept (hub logs, metrics, traces).
#   - logging.viewer, monitoring.viewer (with var.factory_agent_telemetry): added, read-only and on the
#     factory project only, so the hub UI's Logs and Metrics tabs can read back what the agents
#     export (upstream's hub queries Cloud Logging and Monitoring with its own credentials).
#   - artifactregistry.writer: dropped. Upstream only pushes the IAP proxy image it builds on the VM;
#     here Cloud Build builds every image and the hub only pulls (repository-scoped reader below).
#   - aiplatform.user: dropped. Upstream needs it for the passthrough identity mode (agents calling
#     Vertex AI as the VM). Here agents run as their own service account (assign mode) and call
#     models through the llm-gateway, which checks the agent account; the hub's default mode is block.
#   - iam.serviceAccountAdmin (hub-minted service accounts): never granted. Assign mode only needs
#     roles/iam.serviceAccountTokenCreator on each agent service account, granted per account.
# These roles are granted here (identity layer), not next to the VM, so the layer-5 unit holds no IAM
# on layer-3 identities and the grants exist before any VM boots.

locals {
  factory_hub_enabled = var.enable_agent_factory && var.factory_hub_sa_id != ""
  factory_hub_vm_separate = (
    local.factory_hub_enabled && var.factory_hub_vm_sa_id != "" && var.factory_hub_vm_sa_id != var.factory_hub_sa_id
  )

  factory_hub_project_roles = concat(
    [
      "roles/logging.logWriter",
      "roles/monitoring.metricWriter",
      "roles/cloudtrace.agent",
    ],
    # Read-only, for the hub UI: the Logs tab queries Cloud Logging (the agents' exported logs and
    # the hub's own), the Metrics tab Cloud Monitoring, both in the factory project only.
    var.factory_agent_telemetry ? ["roles/logging.viewer", "roles/monitoring.viewer"] : [],
  )

  # Static keys (known at plan time); values may be unknown until the accounts exist.
  factory_hub_members = merge(
    local.factory_hub_enabled ? { hub = "serviceAccount:${google_service_account.factory_hub[0].email}" } : {},
    local.factory_hub_vm_separate ? { hub_vm = "serviceAccount:${google_service_account.factory_hub_vm[0].email}" } : {},
  )
  factory_hub_member_keys = concat(
    local.factory_hub_enabled ? ["hub"] : [],
    local.factory_hub_vm_separate ? ["hub_vm"] : [],
  )
}

# One-time adoption of a hub account created out of band (e.g. by Scion's own installer); a no-op
# once it is in the state. Never needed for a new environment, where Terraform creates it.
import {
  for_each = local.factory_hub_enabled && var.factory_hub_adopt_existing_sa ? toset(["hub"]) : toset([])
  to       = google_service_account.factory_hub[0]
  id       = "projects/${local.factory_project_id}/serviceAccounts/${var.factory_hub_sa_id}@${local.factory_project_id}.iam.gserviceaccount.com"
}

resource "google_service_account" "factory_hub" {
  count        = local.factory_hub_enabled ? 1 : 0
  account_id   = var.factory_hub_sa_id
  display_name = "Esmeralda agent factory hub (${var.environment})"
  description  = "Runs the agent factory hub VM. Mints short-lived tokens for the factory agent service accounts; holds no model or IAM admin role."
  project      = local.factory_project_id

  lifecycle {
    # An adopted account keeps the name and description its installer gave it.
    ignore_changes = [display_name, description]
    precondition {
      condition     = var.factory_runtime == "vm"
      error_message = "integrations.scion.runtime = ${var.factory_runtime} is not wired yet; only \"vm\" is. See infrastructure/modules/5-workloads/factories/scion-gke for the GKE path."
    }
  }
}

resource "google_service_account" "factory_hub_vm" {
  count        = local.factory_hub_vm_separate ? 1 : 0
  account_id   = var.factory_hub_vm_sa_id
  display_name = "Esmeralda agent factory hub VM (${var.environment})"
  description  = "Runs a second agent factory hub VM next to the hub account's (test or blue/green cutover); same grants as the hub account."
  project      = local.factory_project_id
}

resource "google_project_iam_member" "factory_hub" {
  for_each = {
    for pair in setproduct(local.factory_hub_member_keys, local.factory_hub_project_roles) : "${pair[0]}/${pair[1]}" => {
      member = local.factory_hub_members[pair[0]]
      role   = pair[1]
    }
  }
  project = local.factory_project_id
  role    = each.value.role
  member  = each.value.member
}

# Assign mode for the second hub (the hub account's bindings are factory_hub_token_creator).
resource "google_service_account_iam_member" "factory_hub_vm_token_creator" {
  for_each           = local.factory_hub_vm_separate ? local.factory_agents : {}
  service_account_id = google_service_account.factory_agent[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.factory_hub_vm[0].email}"
}

resource "google_service_account_iam_member" "factory_identity_hub_vm_token_creator" {
  for_each           = local.factory_hub_vm_separate ? local.factory_identities : {}
  service_account_id = google_service_account.factory_identity[each.key].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_service_account.factory_hub_vm[0].email}"
}

# Repository-scoped pulls from this env's layer-0 repository: the hub VM pulls the harness image (by
# digest), the factory project's Cloud Run service agent pulls the hub's IAP proxy image.
resource "google_artifact_registry_repository_iam_member" "factory_hub_ar_reader" {
  for_each = merge(
    local.factory_hub_members,
    local.factory_hub_enabled && var.factory_run_service_agent != "" ? { run = "serviceAccount:${var.factory_run_service_agent}" } : {},
  )
  project    = var.cicd_project_id
  location   = var.artifact_region
  repository = var.artifact_repository_id
  role       = "roles/artifactregistry.reader"
  member     = each.value
}
