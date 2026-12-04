# infrastructure/modules/3-security/variables.tf

variable "net_host_project_id" {
  description = "The project ID of the Shared VPC Host"
  type        = string
}

variable "gateway_project_id" {
  description = "The project ID of the API Ingress Gateway"
  type        = string
}

variable "cicd_project_id" {
  description = "The shared layer-0 CI/CD project ID hosting the Artifact Registry repositories"
  type        = string
}

variable "artifact_repository_id" {
  description = "Artifact Registry repository this env pulls images from (dev repo for dev, release repo for prd)"
  type        = string
}

variable "artifact_region" {
  description = "Region of the shared Artifact Registry repositories"
  type        = string
}

variable "mcps_project_id" {
  description = "The project ID allocated for corporate MCP servers"
  type        = string
}


variable "ai_coe_agents_project_id" {
  description = "The project ID allocated for Core AI Platform and A2A agents"
  type        = string
}

variable "cx_agents_project_id" {
  description = "The project ID allocated for CX team agents (cx-agents project)"
  type        = string
}

variable "governance_project_id" {
  description = "The project ID allocated for central security, governance, and telemetry"
  type        = string
}

variable "region" {
  description = "The primary region where regional security resources are placed"
  type        = string
  default     = "us-central1"
}

variable "org_id" {
  description = "Optional GCP Organization ID (numeric string; ESMERALDA_ORG_ID). For an agent project under a folder, the Agent Identity trust domain uses it instead of looking up the folder's organization (which needs resourcemanager.folders.get). Empty: the organization comes from the project ancestry."
  type        = string
  default     = ""
}

# Workload and Governance project numbers are resolved dynamically in main.tf via data "google_project"

# BYO Security Toggles
variable "byo_security" {
  description = "If true, bypass creation of KMS Keyrings, Keys, and Secrets, and use pre-existing resources instead"
  type        = bool
  default     = false
}

variable "existing_secrets_key_id" {
  description = "The full resource URI of the existing secrets KMS key. Required if byo_security is true."
  type        = string
  default     = ""
}

variable "environment" {
  description = "The environment classification (e.g., dev, qa, prod)"
  type        = string
  default     = "dev"
}

variable "project_suffix" {
  description = "The random project suffix generated in Layer 1"
  type        = string
}

variable "backend_subnet_id" {
  description = "The resource ID/name of the backend subnet on the Shared VPC for Direct VPC Egress"
  type        = string
}

variable "gateway_subnet_id" {
  description = "The resource ID/name of the gateway subnet on the Shared VPC for Gateway Egress"
  type        = string
  default     = ""
}

variable "governance_secrets_service_agent" {
  description = "The Secret Manager Service Agent email in Governance project"
  type        = string
}

variable "internal_domain" {
  description = "Private domain served by the entry point, without trailing dot; the entry point certificate covers it and *.<internal_domain>"
  type        = string
  default     = "esmeralda.internal"
}

variable "enable_agent_identity" {
  description = "When true (default), agents run with native Google Cloud Agent Identity (SPIFFE) instead of legacy workload service accounts."
  type        = bool
  default     = true
}

variable "legacy_shared_invoker" {
  description = "Deprecated fallback (one release): keep the shared MCP invoker service account's grants (run.invoker on the MCPs project, tokenCreator for the agent principalSets) so agents can impersonate it again. Default false: agents call out with their own Agent Identity."
  type        = bool
  default     = false
}


variable "enable_unregistered_probe" {
  description = "Create the unregistered-caller probe identity (sa-probe-unregistered-<env>): in no catalog entry, granted no role, impersonable by the test VM only. `esmeralda verify` uses it to prove unknown callers get 403."
  type        = bool
  default     = false
}

variable "enable_agent_factory" {
  description = "When true, provision one GCP Service Account per (paying team x agent) (var.factory_identities) in the factory project (env.yaml integrations.enabled contains \"scion\")."
  type        = bool
  default     = false
}

variable "factory_hub_sa_id" {
  description = "Account ID of the agent factory hub's service account (env.yaml integrations.scion.hub.service_account_id). Layer 3 creates it in the factory project and grants it roles/iam.serviceAccountTokenCreator on each factory agent SA. Empty: no hub account, no bindings."
  type        = string
  default     = ""

  validation {
    condition     = var.factory_hub_sa_id == "" || can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.factory_hub_sa_id))
    error_message = "factory_hub_sa_id must be a service account ID (6-30 chars, lower case, digits, hyphens), not an email."
  }
}

variable "factory_project_id" {
  description = "Optional project ID where factory agent service accounts are created when enable_agent_factory is true. Defaults to governance_project_id when empty."
  type        = string
  default     = ""
}

variable "factory_identities" {
  description = "One service account per (paying team x agent) when enable_agent_factory is true, from the catalog (env.yaml catalog_factory_identities): \"<team>/<agent>\" => account_id (fa-<team code>-<agent code>-<env>), team (who pays), agent (workload name), owner_team."
  type = map(object({
    account_id = string
    team       = string
    agent      = string
    owner_team = string
  }))
  default = {}

  validation {
    condition = alltrue([
      for key, identity in var.factory_identities :
      key == "${identity.team}/${identity.agent}" && can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", identity.account_id))
    ])
    error_message = "factory_identities keys must be <team>/<agent> and account_id valid GCP service account ids (6-30 characters)."
  }

  validation {
    condition     = length(distinct([for i in values(var.factory_identities) : i.account_id])) == length(var.factory_identities)
    error_message = "factory_identities account_id values must be unique."
  }
}

variable "factory_run_service_agent" {
  description = "Cloud Run service agent of the agent factory project (layer-1 output factory_run_service_agent). Gets repository-scoped Artifact Registry reader for the hub's IAP proxy image when there is a hub account. Empty: not granted."
  type        = string
  default     = ""
}

variable "factory_agent_telemetry" {
  description = "Agent factory telemetry (env.yaml integrations.scion.hub.vm.agent_telemetry): each factory agent account gets logging.logWriter, monitoring.metricWriter and cloudtrace.agent on the factory project (sciontool exports the agent's logs, metrics and traces as the agent), and the hub account gets logging.viewer and monitoring.viewer there (the hub UI's Logs and Metrics tabs). Only when enable_agent_factory."
  type        = bool
  default     = true
}

variable "factory_runtime" {
  description = "Agent factory runtime (env.yaml integrations.scion.runtime): \"vm\" (single-node hub, the only wired path) or \"gke\" (not wired yet: fails the plan when enable_agent_factory is true)."
  type        = string
  default     = "vm"

  validation {
    condition     = contains(["vm", "gke"], var.factory_runtime)
    error_message = "factory_runtime must be \"vm\" or \"gke\"."
  }
}

variable "enable_factory_gke" {
  description = "When true alongside enable_agent_factory, derive deterministic GKE SPIFFE Agent Identity principals (principal://...) for each factory identity and grant them the same write-only telemetry roles on the factory project. Off by default."
  type        = bool
  default     = false
}

variable "factory_gke_cluster_name" {
  description = "Name of the factory GKE Standard cluster (used to compute deterministic SPIFFE Agent Identity principals)."
  type        = string
  default     = "gke-scion-factory"
}

variable "factory_gke_cluster_location" {
  description = "Region or zone of the factory GKE Standard cluster (used to compute deterministic SPIFFE Agent Identity principals). Defaults to var.region when empty."
  type        = string
  default     = ""
}

variable "factory_gke_runtime_namespace" {
  description = "Kubernetes namespace hosting Scion coding agent Pods and per-(team x agent) KSAs."
  type        = string
  default     = "scion-agents"
}

variable "factory_gke_system_namespace" {
  description = "Kubernetes namespace hosting the in-cluster Scion runtime broker and Phase 3B Scion Hub (used for internal TLS certificate SANs)."
  type        = string
  default     = "scion-system"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.factory_gke_system_namespace))
    error_message = "factory_gke_system_namespace must be a valid DNS-1123 Kubernetes namespace label."
  }
}
