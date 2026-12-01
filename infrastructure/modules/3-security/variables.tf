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
  description = "When true, provision one GCP Service Account per agent factory role (var.factory_roles) in the factory project (env.yaml integrations.enabled contains \"scion\")."
  type        = bool
  default     = false
}

variable "factory_hub_sa_id" {
  description = "Account ID of the agent factory hub's service account (env.yaml integrations.scion.hub.service_account_id). Layer 3 creates it in the factory project (or adopts it, see factory_hub_adopt_existing_sa) and grants it roles/iam.serviceAccountTokenCreator on each factory role SA. Empty: no hub account, no bindings."
  type        = string
  default     = ""

  validation {
    condition     = var.factory_hub_sa_id == "" || can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.factory_hub_sa_id))
    error_message = "factory_hub_sa_id must be a service account ID (6-30 chars, lower case, digits, hyphens), not an email."
  }
}

variable "factory_hub_adopt_existing_sa" {
  description = "Import the hub service account instead of creating it, for an environment whose hub account an out-of-band install already created (one time; a no-op once it is in the state). Never set for a new environment."
  type        = bool
  default     = false
}

variable "factory_hub_vm_sa_id" {
  description = "Account ID the Terraform-managed hub VM runs as (env.yaml integrations.scion.hub.vm.service_account_id). Empty or equal to factory_hub_sa_id: the hub account. Different: a second account with the same grants, for a second hub next to the first (a test or a blue/green cutover)."
  type        = string
  default     = ""

  validation {
    condition     = var.factory_hub_vm_sa_id == "" || can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.factory_hub_vm_sa_id))
    error_message = "factory_hub_vm_sa_id must be a service account ID (6-30 chars, lower case, digits, hyphens), not an email."
  }
}

variable "factory_project_id" {
  description = "Optional project ID where factory role service accounts are created when enable_agent_factory is true. Defaults to governance_project_id when empty."
  type        = string
  default     = ""
}

variable "factory_roles" {
  description = "Agent factory roles that get a service account when enable_agent_factory is true (env.yaml integrations.scion.roles). Each must also be a caller in catalog/teams/factory/."
  type        = list(string)
  default     = ["builder", "reviewer", "lead", "dev-tester"]

  validation {
    condition     = alltrue([for role in var.factory_roles : contains(["builder", "reviewer", "lead", "dev-tester"], role)])
    error_message = "factory_roles entries must be among: builder, reviewer, lead, dev-tester."
  }
}

variable "factory_run_service_agent" {
  description = "Cloud Run service agent of the agent factory project (layer-1 output factory_run_service_agent). Gets repository-scoped Artifact Registry reader for the hub's IAP proxy image when there is a hub account. Empty: not granted."
  type        = string
  default     = ""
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
