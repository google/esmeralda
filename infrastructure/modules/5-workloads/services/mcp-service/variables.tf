variable "service_name" {
  description = "Short canonical identifier of the MCP service (e.g. knowledge-base, orders, customers, refunds, notifications)"
  type        = string
}

variable "display_name" {
  description = "Human-readable display name for logs and service account descriptions"
  type        = string
  default     = ""
}

variable "description" {
  description = "Description published on the central governance Agent Registry MCP entry: the catalog-compiled text (catalog/.resolved/<env>.json catalog.<name>.description: why it exists, then \"Used by: <callers>\")"
  type        = string

  validation {
    condition     = length(trimspace(var.description)) > 0 && length(var.description) <= 2048
    error_message = "The Agent Registry entry needs a non-empty description of at most 2048 characters (set description on the catalog target and regenerate catalog/.resolved/<env>.json)."
  }
}

variable "project_id" {
  description = "The GCP project ID allocated for remote MCP servers (prj-esmeralda-mcps)"
  type        = string
}

variable "region" {
  description = "The region where the Cloud Run service will be deployed"
  type        = string
  default     = "us-central1"
}

variable "network_id" {
  description = "The self-link of the Shared VPC"
  type        = string
}

variable "subnet_id" {
  description = "The self-link of the backend subnetwork inside the Shared VPC"
  type        = string
}

variable "container_image" {
  description = "The GCR/Artifact Registry container image URI for the MCP service"
  type        = string
}

variable "invoker_service_accounts" {
  description = "Identities granted roles/run.invoker on this MCP server: service account emails, full members (serviceAccount:, principal://, principalSet://) or <unit>:<output> references resolved through identity_refs (a calling agent's Agent Identity principal)"
  type        = list(string)
}

variable "environment" {
  description = "The active deployment environment name"
  type        = string
  default     = "dev"
}

variable "min_instances" {
  description = "Minimum number of warm instances for zero cold-start latency"
  type        = number
  default     = 1
}

variable "max_instances" {
  description = "Maximum number of instances for auto-scaling"
  type        = number
  default     = 10
}

variable "cpu_limit" {
  description = "CPU resource limit allocated to the container"
  type        = string
  default     = "1"
}

variable "memory_limit" {
  description = "Memory resource limit allocated to the container"
  type        = string
  default     = "512Mi"
}

variable "governance_project_id" {
  description = "Central governance project hosting the Agent Registry the Agent Gateway authorizes egress against"
  type        = string
}

variable "tools_spec_path" {
  description = "Path to the MCP tools.json (TOOL_SPEC) published in the central Agent Registry"
  type        = string
}

variable "internal_hostname" {
  description = "Entry point hostname of this MCP server (<name>.<domain>), published in the Agent Registry"
  type        = string
}

variable "custom_audiences" {
  description = "Optional explicit list of custom OIDC audiences accepted by the Cloud Run service"
  type        = list(string)
  default     = []
}

variable "extra_env_vars" {
  description = "Optional extra plaintext environment variables injected into the Cloud Run container"
  type        = map(string)
  default     = {}
}

variable "otlp_endpoint" {
  description = "OTLP collector endpoint the service exports traces and metrics to (OTEL_EXPORTER_OTLP_ENDPOINT, e.g. http://<host>:4317), taken from the output of a collector unit Terraform deploys. Empty (default): the variable is not set and the service exports straight to the Google Cloud Telemetry API (telemetry.googleapis.com) with its own identity."
  type        = string
  default     = ""

  validation {
    condition     = var.otlp_endpoint == "" || can(regex("^https?://[^/\\s]+(/.*)?$", var.otlp_endpoint))
    error_message = "otlp_endpoint must be empty (export to the Google Cloud Telemetry API) or an http(s):// URL of a collector Terraform deploys."
  }
}

variable "secret_env_vars" {
  description = "Optional Secret Manager environment variable references injected into the Cloud Run container"
  type = map(object({
    secret  = string
    version = optional(string, "latest")
  }))
  default = {}
}

variable "caller_allowlist" {
  description = "Catalog caller guard allowlist of this target (catalog/.resolved/<env>.json attribution: policy + allowlists[<target>] as callers), with <unit>:<output> principal references. null turns the guard off (ESMERALDA_CALLER_ALLOWLIST unset)."
  type = object({
    policy = object({
      unmapped_caller   = string
      declared_mismatch = string
    })
    callers = list(object({
      principal    = string
      caller       = optional(string)
      team         = optional(string)
      cost_centers = optional(list(string), [])
      shared       = optional(bool, false)
    }))
  })
  default = null
}

variable "tool_authorization" {
  description = "Catalog per-tool authorization policy, enforced independently of caller attribution"
  type = map(object({
    mode      = string
    sensitive = optional(bool, false)
  }))
  default  = {}
  nullable = false
}

variable "user_credential" {
  description = "Catalog end-user verifier settings with operator overrides; audiences are the issuing frontend's OAuth client IDs, not service URLs"
  type = object({
    header              = optional(string, "X-User-Token")
    allowed_audiences   = optional(list(string), [])
    allowed_domains     = optional(list(string), [])
    certs_file          = optional(string, "")
    certs_json          = optional(string, "")
    allow_access_tokens = optional(bool, false)
  })
  default  = {}
  nullable = false
}

variable "identity_refs" {
  description = "Values of the <unit>:<output> references used by caller_allowlist (service account e-mails from unit outputs)"
  type        = map(string)
  default     = {}
}

variable "extra_allowed_callers" {
  description = "Identities the guard accepts besides the catalog callers, e.g. the deprecated legacy shared invoker (team null: the gateway record attributes the call). Gateway adapters need no entry: they forward the caller's own token"
  type = list(object({
    principal    = string
    caller       = optional(string)
    team         = optional(string)
    cost_centers = optional(list(string), [])
    shared       = optional(bool, false)
  }))
  default = []
}
