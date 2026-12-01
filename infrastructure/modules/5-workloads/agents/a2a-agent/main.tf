terraform {
  required_version = ">= 1.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0"
    }
    random = {
      source  = "hashicorp/random"
      version = ">= 3.0"
    }
  }
}

# -----------------------------------------------------------------------------
# 1. ATOMIC STORAGE & WORKLOAD STAGING (ONE SET OF BUCKETS PER AGENT)
# -----------------------------------------------------------------------------

# Cryptographically unique suffix for bucket naming
resource "random_id" "bucket_suffix" {
  byte_length = 4
}

# 1. Atomic Deployment Dependencies Staging Bucket (Code/Pickle/Deps)
resource "google_storage_bucket" "staging" {
  project                     = var.project_id
  name                        = "${var.agent_name}-staging-${var.environment}-${random_id.bucket_suffix.hex}"
  location                    = var.region
  force_destroy               = true # Set to false in sandbox/dev environments
  uniform_bucket_level_access = true
}

# 2. Atomic Runtime Task Artifacts Bucket (Agent operational assets)
resource "google_storage_bucket" "artifacts" {
  project                     = var.project_id
  name                        = "${var.agent_name}-artifacts-${var.environment}-${random_id.bucket_suffix.hex}"
  location                    = var.region
  force_destroy               = true
  uniform_bucket_level_access = true
}

# 3. Atomic Logs Offload Bucket (Long-term tracing and logging)
resource "google_storage_bucket" "logs" {
  project                     = var.project_id
  name                        = "${var.agent_name}-logs-${var.environment}-${random_id.bucket_suffix.hex}"
  location                    = var.region
  force_destroy               = true
  uniform_bucket_level_access = true
}

# 4. Atomic BigQuery Analytics Dataset & IAM Permissions (standalone/legacy fallback only;
# skipped when central_events_dataset_id routes agent events to the central governance dataset).
resource "google_bigquery_dataset" "analytics" {
  count       = var.central_events_dataset_id == "" ? 1 : 0
  dataset_id  = "${replace(var.agent_name, "-", "_")}_logs_${var.environment}"
  project     = var.project_id
  location    = var.region
  description = "Analytics and telemetry dataset for ${var.agent_name}"
}

moved {
  from = google_bigquery_dataset.analytics
  to   = google_bigquery_dataset.analytics[0]
}

data "google_project" "current" {
  project_id = var.project_id
}

# Agent Identity trust domain of the project (org-<ORG_ID> also for projects under a folder).
module "trust_domain" {
  source     = "../../../_shared/agent_identity_trust_domain"
  project_id = var.project_id
  org_id     = var.org_id
}

resource "google_bigquery_dataset_iam_member" "agent_bq_writer" {
  count      = var.central_events_dataset_id == "" && var.agent_service_account != "" ? 1 : 0
  dataset_id = google_bigquery_dataset.analytics[0].dataset_id
  project    = var.project_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${var.agent_service_account}"
}

moved {
  from = google_bigquery_dataset_iam_member.agent_bq_writer
  to   = google_bigquery_dataset_iam_member.agent_bq_writer[0]
}

resource "google_project_iam_member" "agent_identity_bq_writer" {
  count   = var.enable_agent_identity ? 1 : 0
  project = var.project_id
  role    = "roles/bigquery.dataEditor"
  member  = local.agent_identity_principal
}

resource "google_project_iam_member" "agent_identity_governance_bq_writer" {
  count   = var.governance_project_id != "" && var.enable_agent_identity ? 1 : 0
  project = var.governance_project_id
  role    = "roles/bigquery.dataEditor"
  member  = local.agent_principal
}

resource "google_storage_bucket_iam_member" "agent_identity_storage_user" {
  for_each = var.enable_agent_identity ? {
    staging   = google_storage_bucket.staging.name
    artifacts = google_storage_bucket.artifacts.name
    logs      = google_storage_bucket.logs.name
  } : {}
  bucket = each.value
  role   = "roles/storage.objectUser"
  member = local.agent_identity_principal
}

resource "google_bigquery_dataset_iam_member" "vertex_re_bq_writer" {
  count      = var.central_events_dataset_id == "" ? 1 : 0
  dataset_id = google_bigquery_dataset.analytics[0].dataset_id
  project    = var.project_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
}

moved {
  from = google_bigquery_dataset_iam_member.vertex_re_bq_writer
  to   = google_bigquery_dataset_iam_member.vertex_re_bq_writer[0]
}

resource "google_bigquery_dataset_iam_member" "vertex_ai_bq_writer" {
  count      = var.central_events_dataset_id == "" ? 1 : 0
  dataset_id = google_bigquery_dataset.analytics[0].dataset_id
  project    = var.project_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform.iam.gserviceaccount.com"
}

moved {
  from = google_bigquery_dataset_iam_member.vertex_ai_bq_writer
  to   = google_bigquery_dataset_iam_member.vertex_ai_bq_writer[0]
}

resource "google_project_iam_member" "agent_bq_admin" {
  count   = var.agent_service_account != "" ? 1 : 0
  project = var.project_id
  role    = "roles/bigquery.admin"
  member  = "serviceAccount:${var.agent_service_account}"
}

moved {
  from = google_project_iam_member.agent_bq_admin
  to   = google_project_iam_member.agent_bq_admin[0]
}

resource "google_project_iam_member" "invokers_aiplatform_user" {
  for_each = toset(var.invoker_service_accounts)
  project  = var.project_id
  role     = "roles/aiplatform.user"
  member   = startswith(each.value, "serviceAccount:") || startswith(each.value, "principal://") || startswith(each.value, "principalSet://") ? each.value : "serviceAccount:${each.value}"
}

resource "google_project_iam_member" "agent_identity_aiplatform_user" {
  count   = var.enable_agent_identity ? 1 : 0
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "principalSet://${local.trust_domain}/attribute.platformContainer/aiplatform/projects/${data.google_project.current.number}"
}

resource "google_project_iam_member" "vertex_re_dns_peer" {
  count   = var.net_host_project_id != "" ? 1 : 0
  project = var.net_host_project_id
  role    = "roles/dns.peer"
  member  = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
}

resource "google_project_iam_member" "vertex_ai_dns_peer" {
  count   = var.net_host_project_id != "" ? 1 : 0
  project = var.net_host_project_id
  role    = "roles/dns.peer"
  member  = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform.iam.gserviceaccount.com"
}

resource "google_project_iam_member" "vertex_re_network_admin" {
  project = var.project_id
  role    = "roles/compute.networkAdmin"
  member  = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform-re.iam.gserviceaccount.com"
}

resource "google_project_iam_member" "vertex_ai_network_admin" {
  project = var.project_id
  role    = "roles/compute.networkAdmin"
  member  = "serviceAccount:service-${data.google_project.current.number}@gcp-sa-aiplatform.iam.gserviceaccount.com"
}

resource "google_compute_network_attachment" "psc_attachment" {
  count                 = var.enable_psc_network ? 1 : 0
  name                  = "${local.yaml_name}-psc-attachment-${var.environment}"
  project               = var.project_id
  region                = var.region
  connection_preference = "ACCEPT_AUTOMATIC"

  subnetworks = [
    var.psc_subnet_id != "" ? var.psc_subnet_id : var.subnet_id
  ]
}

# Declaratively define the Vertex AI Reasoning Engine agent
locals {
  # Read and decode agent.yaml if path is provided
  agent_config = try(yamldecode(file(var.agent_config_path)), {})


  # 1. Metadata
  yaml_name = try(local.agent_config.name, var.agent_name)
  yaml_desc = try(local.agent_config.description, "A2A specialist downstream reasoning engine deployed modularly")

  # 2. Compute Resources & Scaling
  yaml_min_inst    = try(local.agent_config.resources.min_instances, null)
  yaml_max_inst    = try(local.agent_config.resources.max_instances, null)
  yaml_concurrency = try(local.agent_config.resources.concurrency, null)
  yaml_cpu         = try(tostring(local.agent_config.resources.cpu), null)
  yaml_memory      = try(local.agent_config.resources.memory, null)

  # 3. Framework
  yaml_framework = try(local.agent_config.framework, "a2a")

  # 4. Environment Variables & Runtime Infrastructure Overrides
  yaml_env_vars = try(local.agent_config.env, {})

  runtime_overrides = {
    GCS_BUCKET                      = try(google_storage_bucket.logs.name, null)
    EVENTS_PROJECT_ID               = var.governance_project_id != "" ? var.governance_project_id : var.project_id
    EVENTS_DATASET_ID               = var.central_events_dataset_id != "" ? var.central_events_dataset_id : try(google_bigquery_dataset.analytics[0].dataset_id, "")
    EVENTS_TABLE_ID                 = "${replace(local.yaml_name, "-", "_")}_events"
    # Outbound identity: the agent's own Agent Identity (no SERVICE_ACCOUNT_EMAIL). The deprecated
    # legacy_shared_invoker fallback makes it impersonate the shared MCP invoker service account.
    SERVICE_ACCOUNT_EMAIL           = var.legacy_shared_invoker && var.mcp_invoker_sa_email != "" ? var.mcp_invoker_sa_email : null
    AGENT_GATEWAY_ROOT_CERTIFICATES = var.agent_gateway_root_certificates
    # Hosts the agent calls with an OAuth2 access token instead of an ID token (esmeralda.auth.token_kind)
    ACCESS_TOKEN_HOSTS = join(",", var.access_token_hosts)
    # Gemini base URL of the model gateway (esmeralda.models); empty = direct Vertex AI calls
    ESMERALDA_MODEL_GATEWAY_URL = var.model_gateway_url
  }

  final_env_vars = merge(
    local.yaml_env_vars,
    { for k, v in local.runtime_overrides : k => v if v != "" && v != null }
  )

  # Canonical GEAP SPIFFE identity (spiffe://...) and IAM principal (principal://...)
  trust_domain         = module.trust_domain.trust_domain
  engine_short_id      = element(split("/", google_vertex_ai_reasoning_engine.agent.id), length(split("/", google_vertex_ai_reasoning_engine.agent.id)) - 1)
  spiffe_resource_path = "resources/aiplatform/projects/${data.google_project.current.number}/locations/${var.region}/reasoningEngines/${local.engine_short_id}"
  spiffe_id            = "spiffe://${local.trust_domain}/${local.spiffe_resource_path}"
  effective_identity   = try(google_vertex_ai_reasoning_engine.agent.spec[0].effective_identity, "")
  agent_identity_principal = (
    startswith(local.effective_identity, "principal://") ? local.effective_identity :
    startswith(local.effective_identity, "spiffe://") ? replace(local.effective_identity, "spiffe://", "principal://") :
    "principal://${local.trust_domain}/${local.spiffe_resource_path}"
  )
  agent_principal = local.agent_identity_principal

  # Split the URI to get registry, repository, and image details dynamically.
  # agent_image_uri is either <registry>/<project>/<repo>/<image>:<tag> (resolved to a digest
  # below) or already pinned, <registry>/<project>/<repo>/<image>@sha256:... (used as-is).
  image_pinned     = can(regex("@sha256:[0-9a-f]{64}$", var.agent_image_uri))
  image_uri_parts  = split("/", split("@", var.agent_image_uri)[0])
  registry_host    = local.image_uri_parts[0]
  registry_project = local.image_uri_parts[1]
  registry_repo    = local.image_uri_parts[2]

  image_name_and_tag = split(":", local.image_uri_parts[3])
  image_name         = local.image_name_and_tag[0]
  image_tag          = length(local.image_name_and_tag) > 1 ? local.image_name_and_tag[1] : "latest"

  registry_region = replace(split(".", local.registry_host)[0], "-docker", "")

  agent_card_json = var.agent_card_json
}

data "google_artifact_registry_docker_image" "agent_image" {
  count         = local.image_pinned ? 0 : 1
  project       = local.registry_project
  location      = local.registry_region
  repository_id = local.registry_repo
  image_name    = "${local.image_name}:${local.image_tag}"
}

resource "google_vertex_ai_reasoning_engine" "agent" {
  provider = google-beta
  # Vertex AI managed sessions are child resources; FORCE lets destroy/replace cascade them.
  deletion_policy = "FORCE"
  display_name    = "${local.yaml_name}-${var.environment}"
  description     = local.yaml_desc
  region          = var.region
  project         = var.project_id
  depends_on = [
    google_storage_bucket.staging,
    google_project_iam_member.vertex_ai_network_admin,
    google_project_iam_member.vertex_re_network_admin,
    google_compute_network_attachment.psc_attachment
  ]

  spec {
    agent_framework = local.yaml_framework
    service_account = var.enable_agent_identity ? null : var.agent_service_account
    identity_type   = var.enable_agent_identity ? "AGENT_IDENTITY" : "SERVICE_ACCOUNT"

    class_methods = jsonencode([
      {
        name           = "on_message_send"
        description    = "Send a message to the A2A agent"
        api_mode       = "a2a_extension"
        a2a_agent_card = local.agent_card_json
      },
      {
        name           = "handle_authenticated_agent_card"
        description    = "Retrieve the authenticated agent card"
        api_mode       = "a2a_extension"
        a2a_agent_card = local.agent_card_json
      },
      {
        name           = "on_get_task"
        description    = "Get a task by ID"
        api_mode       = "a2a_extension"
        a2a_agent_card = local.agent_card_json
      },
      {
        name           = "on_cancel_task"
        description    = "Cancel a task by ID"
        api_mode       = "a2a_extension"
        a2a_agent_card = local.agent_card_json
      }
    ])

    container_spec {
      image_uri = local.image_pinned ? var.agent_image_uri : "${local.registry_host}/${local.registry_project}/${local.registry_repo}/${local.image_name}@${split("@", data.google_artifact_registry_docker_image.agent_image[0].name)[1]}"
    }



    deployment_spec {
      min_instances         = local.yaml_min_inst
      max_instances         = local.yaml_max_inst
      container_concurrency = local.yaml_concurrency

      resource_limits = (local.yaml_cpu != null || local.yaml_memory != null) ? {
        cpu    = local.yaml_cpu
        memory = local.yaml_memory
      } : null


      dynamic "env" {
        for_each = local.final_env_vars
        content {
          name  = env.key
          value = tostring(env.value)
        }
      }



      dynamic "agent_gateway_config" {
        for_each = var.agent_gateway_id != "" ? [1] : []
        content {
          agent_to_anywhere_config {
            agent_gateway = var.agent_gateway_id
          }
        }
      }

      dynamic "psc_interface_config" {
        for_each = var.enable_psc_network && var.agent_gateway_id == "" ? [1] : []
        content {
          network_attachment = google_compute_network_attachment.psc_attachment[0].id

          dynamic "dns_peering_configs" {
            for_each = var.net_host_project_id != "" && var.vpc_name != "" ? ["esmeralda.internal.", "googleapis.com."] : []
            content {
              domain         = dns_peering_configs.value
              target_project = var.net_host_project_id
              target_network = var.vpc_name
            }
          }
        }
      }
    }
  }

  lifecycle {
    # spec.agent_card is output-only in practice: for A2A agents Agent Runtime derives it from the
    # a2a_agent_card in class_methods and rewrites its url to the engine's own A2A endpoint, which
    # embeds the engine ID, so this resource can't set it without referencing itself. The provider
    # marks it optional but not computed, so leaving it unset plans an in-place update to null on
    # every run (#204). The card content is still managed: it reaches the API through class_methods
    # above, so a card change in agent.yaml still plans an update. Only this one attribute is
    # ignored; image, env, class_methods and the rest of spec stay tracked. Guarded by
    # tests/guards/test_terraform_drift_guards.py.
    ignore_changes = [spec[0].agent_card]
  }
}

# -----------------------------------------------------------------------------
# 5. AGENT REGISTRY CORE GOOGLE APIS & SERVICES
# -----------------------------------------------------------------------------

moved {
  from = google_agent_registry_service.core_gapi_services
  to   = google_agent_registry_service.core_gapi_services[0]
}

resource "google_agent_registry_service" "core_gapi_services" {
  count    = var.create_core_gapi_services ? 1 : 0
  provider = google-beta
  project  = var.project_id
  location = var.region
  # Project-level Agent Registry entry (Agent Registry enforces unique interface URLs per project).
  # Set create_core_gapi_services = false on additional agents sharing a project.
  service_id   = var.core_gapi_service_id
  display_name = "gapi.core.services"
  description  = "Core Google APIs and services required for Vertex AI Agent Engine and ADK runtime"

  endpoint_spec {
    type = "NO_SPEC"
  }

  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://telemetry.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://telemetry.mtls.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://${var.region}-aiplatform.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://${var.region}-aiplatform.mtls.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://cloudresourcemanager.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://iamcredentials.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://iamcredentials.mtls.googleapis.com"
  }
  interfaces {
    protocol_binding = "JSONRPC"
    url              = "https://agentregistry.googleapis.com"
  }
}

# -----------------------------------------------------------------------------
# 6. A2A AGENT CARD IN THE CENTRAL GOVERNANCE AGENT REGISTRY
# -----------------------------------------------------------------------------
# Deploy-time and env-specific, so it lives here rather than in the (env-neutral) image build.
# The Agent Gateway only lets callers egress to registered hosts (order-ops-specialist.esmeralda.internal).
locals {
  card = jsondecode(var.agent_card_json)
  registry_card = {
    name               = local.card.name
    description        = local.card.description
    version            = local.card.version
    capabilities       = try(local.card.capabilities, {})
    defaultInputModes  = try(local.card.default_input_modes, ["text/plain"])
    defaultOutputModes = try(local.card.default_output_modes, ["application/json"])
    supportedInterfaces = [
      for i in try(local.card.supported_interfaces, []) : {
        url             = i.url
        protocolBinding = i.protocol_binding
        protocolVersion = try(i.protocol_version, "0.3")
      }
    ]
    skills = try(local.card.skills, [])
  }
}

resource "google_agent_registry_service" "agent_card" {
  provider     = google-beta
  project      = var.governance_project_id
  location     = var.region
  service_id   = local.card.name
  display_name = local.card.name
  # The catalog-compiled description (why the agent exists, then its callers); the card's own
  # description when the unit passes none. The card content below keeps the agent's text.
  description = trimspace(var.registry_description) != "" ? var.registry_description : local.card.description

  agent_spec {
    type    = "A2A_AGENT_CARD"
    content = jsonencode(local.registry_card)
  }
}
