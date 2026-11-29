output "view_ids" {
  description = "Per-event-type views created, keyed by <events table>/<EVENT_TYPE>."
  value       = { for k, v in google_bigquery_table.event_views : k => v.table_id }
}

output "missing_event_tables" {
  description = "Configured events tables that don't exist yet (the plugin creates them on the agent's first start): re-apply this layer afterwards to create their views."
  value       = [for t in var.event_tables : t if !contains(keys(local.ready_tables), t)]
}
