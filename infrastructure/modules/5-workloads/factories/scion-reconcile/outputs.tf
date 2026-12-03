# infrastructure/modules/5-workloads/factories/scion-reconcile/outputs.tf

output "job_name" {
  description = "Cloud Run job that runs the daily reconciliation (in the governance project)."
  value       = google_cloud_run_v2_job.reconcile.name
}

output "service_account_email" {
  description = "The job's service account: the hub user that needs project-viewer on every team project (manual hub step)."
  value       = google_service_account.reconciler.email
}

output "schedule" {
  description = "Cloud Scheduler cron (UTC) of the daily run."
  value       = google_cloud_scheduler_job.daily.schedule
}

output "image" {
  description = "Job image digest."
  value       = local.image_by_digest
}

output "alert_policies" {
  description = "Alert policy names: discrepancies found, job or schedule failure."
  value = {
    discrepancies = google_monitoring_alert_policy.discrepancies.name
    failures      = google_monitoring_alert_policy.failures.name
  }
}
