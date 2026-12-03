# Outputs for Layer 4 Governance Stack
output "governance_dataset_id" {
  value       = "esmeralda_telemetry_logs_${var.environment}"
  description = "BigQuery dataset ID for telemetry and chargeback analytics"
}

output "monitoring_pubsub_topic" {
  value       = module.alert_policies.pubsub_topic_id
  description = "Pub/Sub topic ID for real-time monitoring alert push notifications"
}

output "dlp_inspect_template_id" {
  value       = module.dlp_inspection.inspect_template_id
  description = "Cloud DLP PII inspection template ID"
}

output "unified_events_table_id" {
  value       = module.finops_analytics.unified_events_table_id
  description = "Unified BigQuery telemetry event envelope table ID"
}

output "chargeback_view_id" {
  value       = module.finops_analytics.chargeback_view_id
  description = "BigQuery FinOps monthly chargeback view ID"
}

output "factory_hourly_cost_view_id" {
  value       = module.finops_analytics.factory_hourly_cost_view_id
  description = "BigQuery view (in governance_dataset_id) of the agent factory's token usage and estimated cost per hour, billed team, agent, owner team and model"
}

output "factory_hourly_budget_enabled" {
  value       = module.finops_analytics.factory_hourly_budget_enabled
  description = "Whether an agent factory hourly budget is set (env.yaml monitoring_config): scheduled spend check, factory_hourly_spend table and alert"
}

output "factory_issue_outcomes_table_id" {
  value       = module.finops_analytics.factory_issue_outcomes_table_id
  description = "BigQuery table (in governance_dataset_id) of GitHub issue outcomes synced by esmeralda factory outcomes"
}

output "factory_cost_per_issue_view_id" {
  value       = module.finops_analytics.factory_cost_per_issue_view_id
  description = "BigQuery view (in governance_dataset_id) of agent factory cost per issue across all attempts, role split, cache hit ratio, and resolution outcome"
}

output "factory_cost_per_issue_monthly_view_id" {
  value       = module.finops_analytics.factory_cost_per_issue_monthly_view_id
  description = "BigQuery view (in governance_dataset_id) of monthly agent factory cost per issue summary (median, p90, effective cost per resolved issue) by billing_team and owner_team"
}

output "usage_dataset_id" {
  value       = module.telemetry_sinks.usage_dataset_id
  description = "BigQuery dataset holding the esmeralda.usage landing tables"
}

output "usage_events_view_id" {
  value       = module.finops_analytics.usage_events_view_id
  description = "BigQuery view (in governance_dataset_id) of every esmeralda.usage record, flattened"
}

output "usage_normalized_view_id" {
  value       = module.finops_analytics.usage_normalized_view_id
  description = "BigQuery view (in governance_dataset_id) of native and legacy usage in one shape, with attribution"
}

output "principal_teams_table_id" {
  value       = module.finops_analytics.principal_teams_table_id
  description = "BigQuery principal -> team attribution table (in governance_dataset_id), filled by the catalog compiler"
}

output "principal_teams_view_id" {
  value       = module.finops_analytics.principal_teams_view_id
  description = "BigQuery view (in governance_dataset_id) of the effective principal -> team mapping (table + Terraform-declared rows)"
}

output "partner_apigee_chargeback_view_id" {
  value       = module.finops_analytics.partner_apigee_chargeback_view_id
  description = "BigQuery FinOps partner Apigee gateway chargeback and latency decomposition view ID"
}

output "agent_analytics_view_ids" {
  value       = module.agent_analytics_views.view_ids
  description = "Per-event-type views (in governance_dataset_id) over the agents' BigQuery Agent Analytics events tables, keyed by <events table>/<EVENT_TYPE>"
}

output "agent_event_tables_missing" {
  value       = module.agent_analytics_views.missing_event_tables
  description = "agent_event_tables that don't exist yet (created on the agent's first start): re-apply this layer afterwards to create their views"
}

output "golden_signals_dashboard_id" {
  value       = module.alert_policies.golden_signals_dashboard_id
  description = "Cloud Monitoring Agent Golden Signals Dashboard ID"
}

output "finops_dashboard_id" {
  value       = module.alert_policies.finops_dashboard_id
  description = "Cloud Monitoring FinOps Token Analytics Dashboard ID"
}

output "model_armor_prompt_template_id" {
  value       = module.model_armor.prompt_template_id
  description = "Model Armor Prompt Inbound Guardrails Template ID"
}

output "model_armor_prompt_template_name" {
  value       = module.model_armor.prompt_template_name
  description = "Model Armor Prompt Inbound Guardrails Template Full Resource Name"
}

output "model_armor_response_template_id" {
  value       = module.model_armor.response_template_id
  description = "Model Armor Response Outbound Guardrails Template ID"
}

output "model_armor_response_template_name" {
  value       = module.model_armor.response_template_name
  description = "Model Armor Response Outbound Guardrails Template Full Resource Name"
}

output "governance_status" {
  value       = "✅ Full Governance, Telemetry Sinks & FinOps SQL Views Deployed."
  description = "Status of the Layer 5 Governance deployment"
}

output "next_steps" {
  value       = "All FinOps BigQuery views and monitoring dashboards are active; they return rows once the agents have served traffic."
  description = "Recommended next steps for governance and analytics"
}

output "agent_gateway_id" {
  value       = module.agent_gateway.agent_gateway_id
  description = "The fully qualified resource ID of the Central Agent Gateway."
}

output "agent_gateway_name" {
  value       = module.agent_gateway.agent_gateway_name
  description = "The name of the Central Agent Gateway."
}

output "ca_cert_secret_id" {
  value       = module.agent_gateway.ca_cert_secret_id
  description = "Secret Manager secret ID containing the Gateway CA root certificate."
}

output "ca_cert_secret_name" {
  value       = module.agent_gateway.ca_cert_secret_name
  description = "Secret Manager secret resource name."
}

output "agw_root_ca_bundle" {
  value       = module.agent_gateway.agw_root_ca_bundle
  description = "PEM bundle agents must trust (Agent Gateway TLS-inspection roots + internal Root CA). Injected at deploy time."
}

output "iap_egress_members" {
  value       = module.agent_gateway.iap_egress_members
  description = "IAM members of the roles/iap.egressor policy on each baseline Google API entry (the agent projects' principalSets); the registry root holds no binding. `esmeralda verify` compares the live policies with it."
}

output "system_endpoint_ids" {
  value       = module.agent_gateway.system_endpoint_ids
  description = "Agent Registry service ids of the baseline Google API entries (catalog policy.agent_gateway.google_apis.baseline), the ones that list iap_egress_members."
}

output "google_api_endpoint_ids" {
  value       = module.agent_gateway.google_api_endpoint_ids
  description = "Agent Registry service ids of every Google API entry (catalog google_apis); per-agent ones are granted by the layer 5 iap-egress unit."
}

output "semantic_governance_manifest" {
  value       = module.semantic_governance.manifest
  description = "Compiled Semantic Governance (Natural Language Constraints) policy manifest (geap.semantic-governance/v1) for a future or external enforcement point. Manifest only: not consumed or enforced by the Central Agent Gateway."
}


output "alert_notification_channels" {
  value       = module.alert_policies.notification_channels
  description = "Notification channel names of the governance alerts (layer 5 iap-egress reuses them for the gateway attribution alert)."
}

output "alert_on_unattributed_usage" {
  value       = var.alert_on_unattributed_usage
  description = "Whether the unattributed-usage alerts are on (layer 5 iap-egress follows it for the gateway attribution alert)."
}
