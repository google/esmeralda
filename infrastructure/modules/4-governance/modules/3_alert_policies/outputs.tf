output "pubsub_topic_id" {
  value       = google_pubsub_topic.monitoring_alerts_topic.id
  description = "Pub/Sub topic ID for monitoring alert push notifications"
}

output "golden_signals_dashboard_id" {
  value       = google_monitoring_dashboard.agent_golden_signals.id
  description = "Cloud Monitoring Agent Golden Signals Dashboard ID"
}

output "finops_dashboard_id" {
  value       = google_monitoring_dashboard.finops_token_analytics.id
  description = "Cloud Monitoring FinOps Token Analytics Dashboard ID"
}

output "notification_channels" {
  value       = local.alert_channel_names
  description = "Notification channel names of the governance alerts: email (if set), monitoring_config.notification_channels, Pub/Sub (reused by layer-5 alerts such as the gateway attribution count)"
}
