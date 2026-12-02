# ==============================================================================
# ESMERALDA LAYER 4 GOVERNANCE & OBSERVABILITY ORCHESTRATOR MODULE
# ==============================================================================

terraform {
  required_version = ">= 1.5.0"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 5.0"
    }
    google-beta = {
      source  = "hashicorp/google-beta"
      version = ">= 5.0"
    }
  }
}

locals {
  monitored_projects = toset(var.spoke_project_ids)
}

# 1. Attach Workload Spoke Projects to Central Governance Metrics Scope
resource "google_monitoring_monitored_project" "spoke_projects" {
  for_each      = local.monitored_projects
  metrics_scope = "locations/global/metricsScopes/${var.governance_project_id}"
  name          = each.value
}

# 2. Submodule 1: Telemetry Sinks (Log Sinks & Dataset Permissions; esmeralda.usage sink and landing tables)
module "telemetry_sinks" {
  source                = "./modules/1_telemetry_sinks"
  environment           = var.environment
  governance_project_id = var.governance_project_id
  spoke_project_ids     = var.spoke_project_ids
  usage_landing_tables  = var.usage_landing_tables
}

# 3. Submodule 2: DLP Inspection Templates
module "dlp_inspection" {
  source                = "./modules/2_dlp_inspection"
  governance_project_id = var.governance_project_id
}

# 4. Submodule 3: Alert Policies, usage metrics, dashboards, SLOs & Pub/Sub notification channel
module "alert_policies" {
  source                           = "./modules/3_alert_policies"
  environment                      = var.environment
  governance_project_id            = var.governance_project_id
  spoke_project_ids                = var.spoke_project_ids
  alert_email_address              = var.alert_email_address
  runaway_loop_token_threshold     = var.runaway_loop_token_threshold
  gateway_service_name             = var.ingress_gateway_service_name
  gateway_error_rate_threshold_pct = var.monitoring_config.error_rate_threshold_pct
  slo_mcp_services                 = var.slo_mcp_services
  slo_config                       = var.slo_config
  alert_on_unattributed_usage      = var.alert_on_unattributed_usage
  factory_hourly_budget_enabled    = module.finops_analytics.factory_hourly_budget_enabled
  factory_budget_marker            = module.finops_analytics.factory_budget_marker
}

# 5. Submodule 4: FinOps Analytics (usage_events, attribution table, normalized + chargeback views,
# agent factory hourly cost view and budget check)
# Agent Runtime reports project numbers (caller.declared.project_id); the views map them back to IDs.
data "google_project" "usage_sources" {
  for_each   = toset(concat([var.governance_project_id], var.spoke_project_ids))
  project_id = each.value
}

module "finops_analytics" {
  source                        = "./modules/4_finops_analytics"
  environment                   = var.environment
  governance_project_id         = var.governance_project_id
  usage_dataset_id              = module.telemetry_sinks.usage_dataset_id
  usage_landing_tables          = module.telemetry_sinks.usage_landing_table_ids
  project_numbers               = { for p in data.google_project.usage_sources : p.number => p.project_id }
  principal_teams               = var.principal_teams
  principal_teams_extra_columns = var.principal_teams_extra_columns
  bigquery_location             = module.telemetry_sinks.dataset_location
  factory_project_id            = var.factory_project_id
  factory_hourly_budget = {
    default_usd = var.monitoring_config.factory_hourly_budget_usd
    team_usd    = var.monitoring_config.factory_hourly_budget_team_usd
  }
  depends_on = [module.telemetry_sinks]
}

# 5b. Submodule 8: Agent Analytics views (per-event-type views over the agents' BigQuery Agent Analytics
# events tables, created here so the agents need no query jobs). The dataset ID is passed as a literal,
# not as module.telemetry_sinks.dataset_id: the submodule looks the tables up at plan time.
module "agent_analytics_views" {
  source                = "./modules/8_agent_analytics_views"
  governance_project_id = var.governance_project_id
  dataset_id            = "esmeralda_telemetry_logs_${var.environment}"
  event_tables          = var.agent_event_tables
}

# 6. Submodule 5: Model Armor Guardrail Templates (+ Vertex AI floor settings, model_armor.tf)
module "model_armor" {
  source                = "./modules/5_model_armor"
  environment           = var.environment
  governance_project_id = var.governance_project_id
  region                = var.region
  model_calls           = local.model_armor_model_calls
  model_calls_sdp       = var.model_armor_config.model_calls_sdp
  pi_confidence         = var.model_armor_config.model_calls_pi_confidence
  template_sdp          = var.model_armor_config.gateway_sdp
  enable_cloud_logging  = var.model_armor_config.enable_cloud_logging
  agent_project_ids     = var.agent_project_ids
}

# 7. Submodule 6: Central Agent Gateway & Registry (August 2026 Release)
module "agent_gateway" {
  source                    = "./modules/6_agent_gateway"
  environment               = var.environment
  governance_project_id     = var.governance_project_id
  region                    = var.region
  subnet_self_link          = var.subnet_self_link
  net_host_project_id       = var.net_host_project_id
  vpc_name                  = var.vpc_name
  model_armor_template_name = module.model_armor.prompt_template_name
  model_armor_response_tpl  = module.model_armor.response_template_name
  model_armor_gateway       = local.model_armor_gateway_enabled
  model_armor_fail_open     = var.model_armor_config.gateway_fail_open
  model_armor_timeout_ms    = var.model_armor_config.gateway_timeout_ms
  agent_invoker_sa_emails   = var.agent_invoker_sa_emails
  agent_project_ids         = var.agent_project_ids
  org_id                    = var.org_id
  google_api_endpoints      = var.google_api_endpoints
  enable_agent_gateway      = var.enable_agent_gateway
  internal_root_ca_pem      = var.internal_root_ca_pem
}


# ------------------------------------------------------------------------------
# TERRAFORM MOVED BLOCKS (Refactoring root resources into submodules)
# ------------------------------------------------------------------------------

moved {
  from = google_logging_project_sink.central_sinks
  to   = module.telemetry_sinks.google_logging_project_sink.central_sinks
}

moved {
  from = google_bigquery_dataset_iam_member.dataset_writers
  to   = module.telemetry_sinks.google_bigquery_dataset_iam_member.dataset_writers
}

moved {
  from = google_data_loss_prevention_inspect_template.pii_redaction
  to   = module.dlp_inspection.google_data_loss_prevention_inspect_template.pii_redaction
}

moved {
  from = google_pubsub_topic.monitoring_alerts_topic
  to   = module.alert_policies.google_pubsub_topic.monitoring_alerts_topic
}

moved {
  from = google_monitoring_notification_channel.email_alert
  to   = module.alert_policies.google_monitoring_notification_channel.email_alert
}

moved {
  from = google_monitoring_notification_channel.pubsub_alert
  to   = module.alert_policies.google_monitoring_notification_channel.pubsub_alert
}

moved {
  from = google_monitoring_alert_policy.runaway_loop_token_cap
  to   = module.alert_policies.google_monitoring_alert_policy.runaway_loop_token_cap
}

moved {
  from = google_monitoring_alert_policy.reasoning_engine_quota
  to   = module.alert_policies.google_monitoring_alert_policy.reasoning_engine_quota
}

moved {
  from = google_bigquery_table.token_events
  to   = module.finops_analytics.google_bigquery_table.token_events
}

moved {
  from = google_bigquery_table.vw_monthly_chargeback
  to   = module.finops_analytics.google_bigquery_table.vw_monthly_chargeback
}
