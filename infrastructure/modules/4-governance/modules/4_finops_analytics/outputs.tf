output "chargeback_view_id" {
  value       = google_bigquery_table.vw_monthly_chargeback.table_id
  description = "BigQuery FinOps monthly chargeback view ID"
}

output "partner_apigee_chargeback_view_id" {
  value       = google_bigquery_table.vw_partner_apigee_chargeback.table_id
  description = "BigQuery FinOps partner Apigee gateway chargeback and latency decomposition view ID"
}

output "unified_events_table_id" {
  value       = google_bigquery_table.unified_telemetry_events.table_id
  description = "Unified BigQuery telemetry event envelope table ID"
}

output "usage_events_view_id" {
  value       = google_bigquery_table.usage_events.table_id
  description = "BigQuery view of every esmeralda.usage record, flattened"
}

output "usage_normalized_view_id" {
  value       = google_bigquery_table.vw_usage_normalized.table_id
  description = "BigQuery view unioning native usage records and the legacy token-event shapes, with attribution"
}

output "principal_teams_table_id" {
  value       = google_bigquery_table.principal_teams.table_id
  description = "BigQuery principal -> team attribution table, written by tools such as the catalog compiler"
}

output "principal_teams_view_id" {
  value       = google_bigquery_table.vw_principal_teams.table_id
  description = "BigQuery view of the effective principal -> team mapping (table + Terraform-declared rows)"
}

output "factory_hourly_cost_view_id" {
  value       = google_bigquery_table.vw_factory_hourly_cost.table_id
  description = "BigQuery view of the agent factory's token usage and estimated cost per hour, billed team, agent, owner team and model"
}

output "factory_hourly_budget_enabled" {
  value       = local.factory_budget_enabled
  description = "Whether an hourly factory budget is set (scheduled query + factory_hourly_spend table created)"
}

output "factory_budget_marker" {
  value       = local.factory_budget_marker
  description = "Text the hourly spend scheduled query puts in its error message when a billed team is over budget (the alert matches it)"
}

output "factory_issue_outcomes_table_id" {
  value       = google_bigquery_table.factory_issue_outcomes.table_id
  description = "BigQuery table of GitHub issue outcomes synced by esmeralda factory outcomes"
}

output "factory_cost_per_issue_view_id" {
  value       = google_bigquery_table.vw_factory_cost_per_issue.table_id
  description = "BigQuery view of agent factory cost per issue across all attempts, role split, cache hit ratio, and resolution outcome"
}

output "factory_cost_per_issue_monthly_view_id" {
  value       = google_bigquery_table.vw_factory_cost_per_issue_monthly.table_id
  description = "BigQuery view of monthly agent factory cost per issue summary (median, p90, effective cost per resolved issue) by billing_team and owner_team"
}
