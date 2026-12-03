# --- INPUT VARIABLES CONTRACT ---
# Pure module: no providers, no resources. Renders the Envoy bootstrap that the gateways/envoy module
# stores in Secret Manager, so tests/gateway can render and run exactly what production runs.

variable "agent_endpoints" {
  description = <<-EOT
    Targets served under <logical_name>.<apex_domain>, same contract the Kong module had (#73):
      endpoint_url: upstream base URL, scheme://host[:port][/base/path], no query string
      audience:     contains "googleapis.com" => OAuth2 access token; "" => no token; else ID token for it
      path_map:     optional exact request path => suffix appended to the base path (may carry a query)
      streaming:    optional; SSE routes get no route timeout (stream_idle_timeout still applies)
  EOT
  type = map(object({
    logical_name = string
    engine_id    = string
    endpoint_url = string
    audience     = string
    path_map     = optional(map(string), {})
    streaming    = optional(bool, false)
  }))
  default = {}

  validation {
    condition = alltrue([
      for ep in values(var.agent_endpoints) : can(regex("^(https?)://([^/:?#]+)(?::([0-9]+))?(/[^?#]*)?$", ep.endpoint_url))
    ])
    error_message = "Each agent_endpoints endpoint_url must look like https://host[:port][/base/path], with no query string."
  }

  validation {
    condition     = alltrue([for ep in values(var.agent_endpoints) : ep.audience == "" || startswith(ep.endpoint_url, "https://")])
    error_message = "An agent_endpoints endpoint_url must use https:// when it has an audience: the gateway's token must never travel in clear text."
  }
}

variable "apex_domain" {
  description = "Private DNS zone the gateway serves; each target is <logical_name>.<apex_domain>"
  type        = string
  default     = "esmeralda.internal"
}

variable "token_validated_by_cloud_run_iam" {
  description = "Trust the Cloud Run IAM-validated identity header for usage attribution. Enable only behind required IAM invoker auth and internal ingress; local Envoy does not authenticate callers."
  type        = bool
  default     = false
}

variable "caller_teams" {
  description = "Agent factory callers whose run origin headers usage.lua checks: verified principal (service account email, lowercase, or Agent Identity principal://...) => the team that pays for it (catalog principal_teams), that team's cost centres (the first is the default) and the agent's owner team. Callers not listed are exempt."
  type = map(object({
    team         = string
    cost_centers = list(string)
    owner_team   = optional(string, "")
  }))
  default = {}

  validation {
    condition = alltrue([
      for principal, t in var.caller_teams :
      can(regex("^[^,=|\\s\"\\\\]+$", principal)) &&
      can(regex("^[a-z0-9][a-z0-9-]*$", t.team)) &&
      alltrue([for cc in t.cost_centers : can(regex("^[a-z0-9][a-z0-9-]*$", cc))]) &&
      (t.owner_team == "" || can(regex("^[a-z0-9][a-z0-9-]*$", t.owner_team)))
    ])
    error_message = "caller_teams keys must not contain commas, '=', '|', quotes, backslashes or spaces; teams and cost centres must be lowercase names (letters, digits and dashes)."
  }
}

variable "run_origin_mode" {
  description = "What usage.lua does with an agent factory request whose declared payer, cost centre or run headers don't match the catalog: off (no check), flag (allow, mark billing.status = rejected_would_be in the usage record) or enforce (403). Needs token_validated_by_cloud_run_iam (no verified caller, no check)."
  type        = string
  default     = "off"

  validation {
    condition     = contains(["off", "flag", "enforce"], var.run_origin_mode)
    error_message = "run_origin_mode must be one of: off, flag, enforce."
  }
}

variable "listener_port" {
  description = "Port Envoy listens on (the Cloud Run container port)"
  type        = number
  default     = 8080
}

variable "listener_address" {
  description = "Address Envoy listens on: all interfaces on Cloud Run; tests use 127.0.0.1"
  type        = string
  default     = "0.0.0.0"
}

variable "admin_port" {
  description = "Port of the Envoy admin interface, bound to 127.0.0.1 only"
  type        = number
  default     = 9901
}

variable "metadata_host" {
  description = "Metadata server gcp_authn fetches tokens from"
  type        = string
  default     = "metadata.google.internal"
}

variable "metadata_port" {
  description = "Port of the metadata server"
  type        = number
  default     = 80
}

variable "ca_bundle_path" {
  description = "CA bundle Envoy uses to verify upstream TLS certificates"
  type        = string
  default     = "/etc/ssl/certs/ca-certificates.crt"
}

variable "rate_limit_per_minute" {
  description = "Requests per minute per X-API-Key value, per Envoy instance (120, as under Kong)"
  type        = number
  default     = 120
}

variable "route_timeout" {
  description = "Timeout of non-streaming routes; must exceed the clients' timeouts (A2A 60 s, MCP 30 s)"
  type        = string
  default     = "120s"
}

variable "stream_idle_timeout" {
  description = "Idle timeout of a request or response stream (applies to SSE routes too)"
  type        = string
  default     = "300s"
}
