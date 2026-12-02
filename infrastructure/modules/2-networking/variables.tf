# infrastructure/modules/2-networking/variables.tf

variable "net_host_project_id" {
  description = "The project ID of the Shared VPC Host"
  type        = string
}

variable "gateway_project_id" {
  description = "The project ID of the API Ingress Gateway"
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

variable "region" {
  description = "The primary region where subnets and resources are placed"
  type        = string
  default     = "us-central1"
}

# BYO Networking Toggles
variable "byo_networking" {
  description = "If true, skip creating the Shared VPC network and subnets, and attach to existing ones instead."
  type        = bool
  default     = false
}

variable "byo_governance_project" {
  description = "Set to true if the customer is bringing a pre-existing governance/security/telemetry project"
  type        = bool
  default     = false
}

variable "governance_project_id" {
  description = "The project ID allocated for central governance, security, and telemetry"
  type        = string
}

variable "byo_net_host_project" {
  description = "Set to true if the customer is bringing a pre-existing Shared VPC Host Project"
  type        = bool
  default     = false
}

variable "byo_gateway_project" {
  description = "Set to true if the customer is bringing a pre-existing API Gateway/Ingress Project"
  type        = bool
  default     = false
}

variable "existing_vpc_id" {
  description = "The full resource URI of the existing Shared VPC network. Required if byo_networking is true."
  type        = string
  default     = ""
}

variable "existing_subnet_id" {
  description = "The full resource URI of the existing backend workload subnet. Required if byo_networking is true."
  type        = string
  default     = ""
}

# Workload Project Numbers are resolved dynamically in main.tf via data "google_project" to avoid manual inputs and automation locks.

# Explicit Proxy & PSC Options
variable "enable_psc_interface" {
  description = "Set to true to create a PSC Network Attachment for Serverless Agent ingress"
  type        = bool
  default     = true
}

variable "enable_secure_web_proxy" {
  description = "Set to true to deploy the Secure Web Proxy for outbound egress filtering"
  type        = bool
  default     = true
}

variable "enable_googleapis_psc_endpoint" {
  description = "Create a Private Service Connect endpoint for Google APIs (all-apis) at googleapis_psc_ip. Needed by the entry point's hybrid Agent Runtime backend (env.yaml gateways.hybrid_agent_backend). With byo_networking, provide an equivalent endpoint instead"
  type        = bool
  default     = false
}

variable "googleapis_psc_ip" {
  description = "Internal IP of the PSC endpoint for Google APIs; must be outside every subnet and peering range of the Shared VPC"
  type        = string
  default     = "10.12.0.2"
}

variable "entrypoint_ip_address" {
  description = "Optional fixed internal IP for the entry point VIP (must be free in the core subnet); null lets GCP pick one"
  type        = string
  default     = null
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

variable "mcps_run_service_agent" {
  description = "The Cloud Run Service Agent email in MCPS project"
  type        = string
}

variable "gateway_run_service_agent" {
  description = "The Cloud Run Service Agent email in Gateway project"
  type        = string
}

variable "ai_coe_agents_run_service_agent" {
  description = "The Cloud Run Service Agent email in the AI CoE agents project"
  type        = string
}

variable "ai_coe_agents_vertex_service_agent" {
  description = "The Vertex AI Service Agent email in the AI CoE agents project"
  type        = string
}

variable "cx_agents_vertex_service_agent" {
  description = "The Vertex AI Service Agent email in CX agents project"
  type        = string
}


# Optional agent factory project (env.yaml integrations.enabled contains "scion")
variable "enable_agent_factory" {
  description = "Attach the optional agent factory project (layer 1) to the Shared VPC and create its subnet, subnet IAM and hub firewall rule"
  type        = bool
  default     = false
}

variable "factory_project_id" {
  description = "The agent factory project ID (layer-1 output factory_project_id). Required when enable_agent_factory is true"
  type        = string
  default     = ""
}

variable "factory_run_service_agent" {
  description = "The Cloud Run Service Agent email of the agent factory project (layer-1 output). Gets compute.networkUser on the factory subnet for the hub proxy's Direct VPC egress"
  type        = string
  default     = ""
}

variable "factory_subnet_cidr" {
  description = "IP range of the agent factory subnet; must not overlap any other subnet, PSC or peering range of the Shared VPC"
  type        = string
  default     = "10.14.0.0/24"
}

variable "factory_hub_tag" {
  description = "Network tag of the agent factory's hub VM; the firewall rule lets the factory subnet (the Cloud Run proxy's Direct VPC egress) reach it on tcp:8080"
  type        = string
  default     = "factory-hub"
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
  description = "Enable Phase 3A GKE Shared VPC networking on the factory subnet (secondary Pods/Services ranges, GKE service-agent IAM bindings, and control-plane/node firewall rules; no SWP or Agent Gateway). Off by default."
  type        = bool
  default     = false
}

variable "factory_gke_service_agent" {
  description = "Optional GKE service agent email of the factory project (layer-1 output factory_gke_service_agent). When empty and enable_factory_gke is true, derived from the factory project number."
  type        = string
  default     = ""
}

variable "factory_gke_pods_cidr" {
  description = "Secondary IPv4 CIDR range on sb-esmeralda-factory for GKE Pods (lean /22 default for dev; expandable e.g. /20 for prd). Must not overlap any VPC subnet, peering, or PSC range."
  type        = string
  default     = "10.140.0.0/22"

  validation {
    condition     = can(cidrhost(var.factory_gke_pods_cidr, 0))
    error_message = "factory_gke_pods_cidr must be a valid IPv4 CIDR block."
  }
}

variable "factory_gke_services_cidr" {
  description = "Secondary IPv4 CIDR range on sb-esmeralda-factory for GKE Services (lean /26 default for dev; expandable e.g. /24 for prd). Must not overlap any VPC subnet, peering, or PSC range."
  type        = string
  default     = "10.140.4.0/26"

  validation {
    condition     = can(cidrhost(var.factory_gke_services_cidr, 0))
    error_message = "factory_gke_services_cidr must be a valid IPv4 CIDR block."
  }
}

variable "factory_gke_master_cidr" {
  description = "/28 IPv4 CIDR block for the private GKE control plane peering range; used by host-project firewall rules permitting control-plane traffic to GKE nodes."
  type        = string
  default     = "172.16.14.0/28"

  validation {
    condition     = can(cidrhost(var.factory_gke_master_cidr, 0)) && endswith(var.factory_gke_master_cidr, "/28")
    error_message = "factory_gke_master_cidr must be a valid /28 IPv4 CIDR block."
  }
}

variable "factory_gke_node_tag" {
  description = "Network tag applied to factory GKE nodes so Shared VPC firewall rules scope strictly to the factory cluster."
  type        = string
  default     = "factory-gke-node"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,61}[a-z0-9]$", var.factory_gke_node_tag))
    error_message = "factory_gke_node_tag must be a valid GCE network tag (lowercase alphanumeric and hyphens)."
  }
}
