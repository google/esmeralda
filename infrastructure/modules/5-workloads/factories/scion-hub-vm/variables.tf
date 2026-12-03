# infrastructure/modules/5-workloads/factories/scion-hub-vm/variables.tf

variable "project_id" {
  description = "Agent factory project ID (layer-1 output factory_project_id): the hub VM, its IAP proxy and the proxy's service account live here."
  type        = string
}

variable "region" {
  description = "Region of the factory subnet and the Cloud Run IAP proxy."
  type        = string
}

variable "zone" {
  description = "Zone of the hub VM and its data disk (in var.region)."
  type        = string
}

variable "environment" {
  description = "Environment name (labels)."
  type        = string
}

variable "hub_name" {
  description = "Hub name: the VM is scion-hub-<hub_name>, the Cloud Run IAP proxy scion-hub-<hub_name>-iap-proxy (the upstream single-node installer's names), the hub reports it as its name."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{0,19}$", var.hub_name))
    error_message = "hub_name must start with a letter and use at most 20 lower-case letters, digits or hyphens."
  }
}

variable "subnet_id" {
  description = "Factory subnet in the Shared VPC (layer-2 output factory_subnet_id). The VM gets a reserved internal IP there; the IAP proxy's Direct VPC egress uses it too."
  type        = string
}

variable "network_tag" {
  description = "Network tag of the hub VM (env.yaml integrations.scion.hub.network_tag): the layer-2 firewall rule lets the factory subnet reach it on tcp:8080."
  type        = string
}

variable "hub_service_account_email" {
  description = "Service account the hub VM runs as (layer-3 output factory_hub_sa_email: tokenCreator on each factory agent SA, repository-scoped Artifact Registry reader, logging/monitoring/trace writer, logging/monitoring viewer on the factory project for the hub UI, no model or IAM admin role)."
  type        = string
}

variable "machine_type" {
  description = "Hub VM machine type (the upstream installer's small size is e2-standard-4)."
  type        = string
  default     = "e2-standard-4"
}

variable "boot_disk_gb" {
  description = "Boot disk size in GB (OS, Docker images, Scion releases)."
  type        = number
  default     = 50
}

variable "data_disk_gb" {
  description = "Size in GB of the persistent data disk mounted at /home/scion (hub.db, workspaces, local secrets). It is a separate resource, so replacing the VM keeps the hub state."
  type        = number
  default     = 200
}

variable "scion_version" {
  description = "Pinned Scion release tag installed on the VM (verified against the release's SHA256SUMS)."
  type        = string

  validation {
    condition     = can(regex("^v[0-9]+\\.[0-9]+\\.[0-9]+(-(preview|rc)\\.[0-9]+)?$", var.scion_version))
    error_message = "scion_version must be a release tag such as v0.4.0 or v0.4.0-preview.5 (no nightly or moving channel)."
  }
}

variable "scion_release_sha256" {
  description = "Optional SHA-256 of the release's scion-linux-amd64.tar.gz. When set, the VM also refuses a SHA256SUMS entry that differs from it (a re-published release)."
  type        = string
  default     = ""

  validation {
    condition     = var.scion_release_sha256 == "" || can(regex("^[0-9a-f]{64}$", var.scion_release_sha256))
    error_message = "scion_release_sha256 must be empty or a lower-case hex SHA-256."
  }
}

variable "harness_image" {
  description = "Esmeralda Gemini CLI harness image in Artifact Registry, <region>-docker.pkg.dev/<project>/<repo>/<image>:<tag> (resolved to its digest at plan time) or already @sha256:<digest>. Built by `esmeralda build scion`. Empty: the VM manages no harness image."
  type        = string
  default     = ""
}

variable "harness_local_image" {
  description = "Name the VM tags the harness under in its local registry (localhost/scion/<name>:latest), i.e. the image the hub's gemini-cli harness-config runs."
  type        = string
  default     = "scion-gemini-cli"
}

variable "shell_image" {
  description = "Esmeralda image of Scion's built-in `shell` harness (the approvers' execution containers: Scion's scion-base plus the Esmeralda toolchain) in Artifact Registry, tag (resolved to its digest at plan time) or @sha256:<digest>. Built next to the harness by `esmeralda build scion`. Empty: the VM manages no shell image."
  type        = string
  default     = ""
}

variable "shell_local_image" {
  description = "Name the VM tags the shell image under in its local registry (localhost/scion/<name>:latest and :<scion version>): the image the stock `shell` harness-config runs."
  type        = string
  default     = "scion-base"
}

variable "agent_telemetry" {
  description = "Turns on the hub's telemetry defaults (settings.yaml `telemetry`): agents export logs, metrics and traces to Cloud Logging, Monitoring and Trace in the factory project with their own service account (layer 3 grants the writer roles), gemini-cli's native telemetry goes to the in-container collector, and the hub writes its own logs to Cloud Logging. The hub UI's Logs and Metrics tabs read them back (layer 3 grants the hub the viewer roles). Prompts are never exported."
  type        = bool
  default     = true
}

variable "proxy_image" {
  description = "Scion Cloud Run IAP proxy image (extras/cloudrun-iap-proxy of the pinned release) in Artifact Registry, tag (resolved to its digest at plan time) or digest. Built by `esmeralda build scion`."
  type        = string
}

variable "internal_ca_cert_pem" {
  description = "Internal Root CA certificate (layer-3 output internal_ca_cert_pem). The VM adds it to the harness image so sandboxes trust https://<name>.<domain> (the llm-gateway)."
  type        = string
  default     = ""
}

variable "model_project_id" {
  description = "Project agents put in their Vertex AI paths (hub env var GOOGLE_CLOUD_PROJECT): must be one of the llm-gateway's model projects."
  type        = string
}

variable "model_location" {
  description = "Vertex AI location of the agents' model calls (hub env var GOOGLE_CLOUD_LOCATION); must be an llm-gateway allowed location."
  type        = string
  default     = "global"
}

variable "default_identity_mode" {
  description = "Hub-wide default GCP identity mode for new agents: block (default; projects assign a factory agent SA), assign or passthrough (agents act as the VM: not recommended)."
  type        = string
  default     = "block"

  validation {
    condition     = contains(["block", "assign", "passthrough"], var.default_identity_mode)
    error_message = "default_identity_mode must be block, assign or passthrough."
  }
}

variable "default_harness_config" {
  description = "Hub default harness-config (the one whose image this module manages)."
  type        = string
  default     = "gemini-cli"
}

variable "iap_members" {
  description = "Who may open the hub through IAP (roles/iap.httpsResourceAccessor on the proxy): user:<email> or group:<email>. Comes from the user-local env file (ESMERALDA_FACTORY_HUB_MEMBERS), never from the repository. Users also become hub admins."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for m in var.iap_members : can(regex("^(user|group):[^@\\s]+@[^@\\s]+$", m))])
    error_message = "iap_members entries must be user:<email> or group:<email> (no allUsers, allAuthenticatedUsers, domains or service accounts)."
  }
}

variable "trusted_proxies" {
  description = "Optional CIDR blocks or IP addresses written to server.trusted_proxies in settings.yaml so the hub trusts X-Forwarded-Proto: https from the Cloud Run IAP proxy's Direct VPC egress (required for remote runtime brokers registering over IAP)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for cidr in var.trusted_proxies : can(regex("^[0-9a-fA-F:.]+(/[0-9]{1,3})?$", cidr))])
    error_message = "trusted_proxies entries must be IP addresses or CIDR ranges."
  }
}

variable "transport_oidc_audience" {
  description = "Optional custom OAuth 2.0 Client ID configured on the IAP proxy for programmatic access (from ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID in the user-local env file, never hardcoded in the repo). When set, provisions a dedicated zero-privilege transport SA (platform_auth_sa) and configures server.auth.transport (mode: iap) so remote GKE agents can call back to the hub through IAP."
  type        = string
  default     = ""

  validation {
    condition     = var.transport_oidc_audience == "" || can(regex("^[A-Za-z0-9._-]+$", var.transport_oidc_audience))
    error_message = "transport_oidc_audience must be empty or a valid OAuth 2.0 Client ID."
  }
}

variable "internal_tls_secret_id" {
  description = "Optional Secret Manager secret ID (layer-3 output factory_hub_tls_secret_id) holding the Leaf+CA PEM and private key for the hub VM's internal VPC TLS listener (:8443). Only the secret path is passed to VM metadata; the VM fetches key material at runtime."
  type        = string
  default     = ""

  validation {
    condition     = var.internal_tls_secret_id == "" || can(regex("^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/secrets/[A-Za-z0-9_-]+$", var.internal_tls_secret_id))
    error_message = "internal_tls_secret_id must be empty or a Secret Manager secret resource ID (projects/<project>/secrets/<id>)."
  }
}

variable "internal_tls_hostname" {
  description = "Optional internal DNS hostname served by the hub VM's internal VPC TLS listener (e.g. scion-hub.esmeralda.internal). Must match the SAN of the certificate stored in internal_tls_secret_id."
  type        = string
  default     = ""

  validation {
    condition     = var.internal_tls_hostname == "" || can(regex("^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$", var.internal_tls_hostname))
    error_message = "internal_tls_hostname must be empty or a valid lowercase DNS hostname."
  }
}

variable "dns_zone_project_id" {
  description = "Optional Shared VPC host project ID owning dns_zone_name (layer-1 output net_host_project_id). When set with dns_zone_name and internal TLS enabled, registers an A record for internal_tls_hostname pointing to the hub VM's reserved internal IP."
  type        = string
  default     = ""
}

variable "dns_zone_name" {
  description = "Optional Cloud DNS private zone name (layer-2 output dns_zone_name) where internal_tls_hostname's A record is registered."
  type        = string
  default     = ""
}

variable "deletion_protection" {
  description = "Protects the hub VM against `terraform destroy` (the data disk is a separate resource)."
  type        = bool
  default     = false
}
