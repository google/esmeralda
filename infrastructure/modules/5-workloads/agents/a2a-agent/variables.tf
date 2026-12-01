variable "project_id" {
  description = "The GCP project ID allocated for downstream agents (prj-esmeralda-agents)"
  type        = string
}

variable "org_id" {
  description = "Optional organization ID (ESMERALDA_ORG_ID). For a project under a folder, the Agent Identity trust domain uses it instead of looking up the folder's organization (which needs resourcemanager.folders.get)."
  type        = string
  default     = ""
}

variable "region" {
  description = "The region where the Reasoning Engine is deployed"
  type        = string
  default     = "us-central1"
}

variable "vpc_id" {
  description = "The self-link of the central Shared VPC network"
  type        = string
}

variable "enable_agent_identity" {
  description = "Whether to enable Vertex AI Agent Identity instead of standard custom Service Account"
  type        = bool
  default     = true
}

variable "legacy_shared_invoker" {
  description = "Deprecated fallback (one release): set SERVICE_ACCOUNT_EMAIL to mcp_invoker_sa_email so the agent mints its outbound tokens by impersonating the shared invoker service account. Default false: the agent calls out with its own Agent Identity"
  type        = bool
  default     = false
}

variable "subnet_id" {
  description = "The self-link of the backend workload subnet inside the Shared VPC"
  type        = string
}

variable "net_host_project_id" {
  description = "The host project ID hosting the central Shared VPC and Cloud DNS"
  type        = string
  default     = ""
}

variable "vpc_name" {
  description = "The name of the Shared VPC network"
  type        = string
  default     = ""
}

variable "agent_name" {
  description = "The registered display name of the A2A specialist reasoning engine"
  type        = string
  default     = "order-ops-specialist"
}

variable "agent_service_account" {
  description = "Optional email address of a dedicated A2A Agent service account created in Layer 3 (unused when enable_agent_identity = true)"
  type        = string
  default     = ""
}

variable "invoker_service_accounts" {
  description = "Identities authorized to invoke this agent (roles/aiplatform.user on its project): service account emails, or full members (serviceAccount:, principal://, principalSet://), e.g. a calling agent's Agent Identity principal"
  type        = list(string)
  default     = []
}

variable "mcp_invoker_sa_email" {
  description = "The shared MCP invoker service account, used only when legacy_shared_invoker = true"
  type        = string
  default     = ""
}

# BYOC Container Image URI
variable "agent_image_uri" {
  description = "Artifact Registry URI of the pre-built BYOC image: <image>:<tag> (resolved to its digest at plan time) or <image>@sha256:... (used as-is, e.g. from release/prd.yaml)"
  type        = string
}


variable "network_attachment" {
  description = "Optional Private Service Connect Network Attachment ID for Vertex AI Reasoning Engine VPC attachment"
  type        = string
  default     = ""
}

variable "psc_subnet_id" {
  description = "The self-link of the PSC interface subnetwork inside the Shared VPC"
  type        = string
  default     = ""
}

variable "enable_psc_network" {
  description = "Whether to create a per-agent PSC Network Attachment and enable PSC-Interface"
  type        = bool
  default     = true
}

variable "environment" {
  description = "The active deployment environment name"
  type        = string
  default     = "dev"
}

variable "agent_config_path" {
  description = "Absolute path to the agent.yaml file defining agent resources, metadata, and environment variables"
  type        = string
  default     = ""
}

variable "agent_card_json" {
  description = "The JSON string of the exported A2A agent card"
  type        = string
  default     = ""
}

variable "registry_description" {
  description = "Description of the agent's entry in the governance Agent Registry, compiled from the catalog (catalog/.resolved/<env>.json catalog.<name>.description: why it exists, then its callers). Empty: the agent card's description"
  type        = string
  default     = ""

  validation {
    condition     = length(var.registry_description) <= 2048
    error_message = "registry_description must be at most 2048 characters (the Agent Registry limit)."
  }
}

variable "agent_gateway_id" {
  description = "The resource ID of the Central Agent Gateway in Governance project (AGENT_TO_ANYWHERE)"
  type        = string
  default     = ""
}

variable "agent_gateway_root_certificates" {
  description = "PEM bundle the agent must trust (Agent Gateway TLS-inspection roots + internal Root CA), from layer 4 governance. Injected as the AGENT_GATEWAY_ROOT_CERTIFICATES env var so images stay env-neutral."
  type        = string
  default     = ""
}

variable "governance_project_id" {
  description = "Central governance project hosting the Agent Registry where the A2A agent card is published"
  type        = string
  default     = ""
}

variable "central_events_dataset_id" {
  description = "Central BigQuery dataset ID in the governance project for agent event logs. When set, no local spoke BigQuery dataset is created."
  type        = string
  default     = ""
}

variable "access_token_hosts" {
  description = "Entry point hosts this agent calls with an OAuth2 access token instead of an ID token: catalog agents served by the built-in direct backend (Agent Runtime only takes access tokens). Set as ACCESS_TOKEN_HOSTS; empty sets nothing"
  type        = list(string)
  default     = []
}

variable "model_gateway_url" {
  description = "Gemini base URL of the model gateway (governance.capabilities.model_gateway = \"apigee\"), set as ESMERALDA_MODEL_GATEWAY_URL; empty (default) = the agent calls Vertex AI directly"
  type        = string
  default     = ""
}

variable "core_gapi_service_id" {
  description = "Agent Registry service_id for core Google APIs in this agent's project. Defaults to \"core-gapi-services\" for single-agent projects."
  type        = string
  default     = "core-gapi-services"
}

variable "create_core_gapi_services" {
  description = "Whether to create the project-level Agent Registry entry for core Google APIs. Set to false for additional agents sharing a project where another agent unit already owns core-gapi-services (Agent Registry enforces unique interface URLs per project)."
  type        = bool
  default     = true
}
