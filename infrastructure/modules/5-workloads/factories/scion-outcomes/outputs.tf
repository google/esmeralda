# infrastructure/modules/5-workloads/factories/scion-outcomes/outputs.tf

output "job_name" {
  description = "Cloud Run job that runs the daily issue outcomes sync (in the governance project)."
  value       = google_cloud_run_v2_job.outcomes.name
}

output "service_account_email" {
  description = "Least-privilege service account used by the Cloud Run job and Cloud Scheduler trigger."
  value       = google_service_account.outcomes.email
}

output "schedule" {
  description = "Cloud Scheduler cron (UTC) of the daily sync."
  value       = google_cloud_scheduler_job.daily.schedule
}

output "image" {
  description = "Job image digest."
  value       = local.image_by_digest
}

output "alert_policy" {
  description = "Alert policy name for job or schedule failures."
  value       = google_monitoring_alert_policy.failures.name
}
