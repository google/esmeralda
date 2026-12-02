# infrastructure/modules/3-security/factory_hub.tf
#
# Identity of the agent factory hub (env.yaml integrations.scion.hub): the service account the hub
# VM runs as. Created here, in the same layer as the per-agent service accounts and the
# token-creator bindings on them (factory_identities.tf), so a fresh environment applies layer 1 ->
# layer 5 in one pass: the bindings reference this resource, and the layer-5 unit
# factories/scion-hub only consumes its email.
#
#   google_service_account.factory_hub     var.factory_hub_sa_id (integrations.scion.hub.service_account_id):
#                                          the hub VM's service account, created and owned by Terraform.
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

  # Static keys (known at plan time); values may be unknown until the account exists.
  factory_hub_members     = local.factory_hub_enabled ? { hub = "serviceAccount:${google_service_account.factory_hub[0].email}" } : {}
  factory_hub_member_keys = local.factory_hub_enabled ? ["hub"] : []
}

resource "google_service_account" "factory_hub" {
  count        = local.factory_hub_enabled ? 1 : 0
  account_id   = var.factory_hub_sa_id
  display_name = "Esmeralda agent factory hub (${var.environment})"
  description  = "Runs the agent factory hub VM. Mints short-lived tokens for the factory agent service accounts; holds no model or IAM admin role."
  project      = local.factory_project_id

  lifecycle {
    precondition {
      condition     = var.factory_runtime == "vm"
      error_message = "integrations.scion.runtime = ${var.factory_runtime} is not wired yet; only \"vm\" is. See infrastructure/modules/5-workloads/factories/scion-gke for the GKE path."
    }
  }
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
