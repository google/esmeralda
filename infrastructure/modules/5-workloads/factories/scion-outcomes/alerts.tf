# infrastructure/modules/5-workloads/factories/scion-outcomes/alerts.tf
# Log-match alert on job or scheduler failures (esmeralda.ops.factory_outcomes MARKER_FAILED),
# wired to layer-4's notification channels.

locals {
  marker_failed  = "ESMERALDA_FACTORY_OUTCOMES_FAILED"
  job_logs       = "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${local.job_name}\""
  scheduler_logs = "resource.type=\"cloud_scheduler_job\" AND resource.labels.job_id=\"${local.job_name}\""
}

resource "google_monitoring_alert_policy" "failures" {
  project      = var.governance_project_id
  display_name = "[Esmeralda ${var.environment}] Agent Factory Issue Outcomes Sync Failed"
  combiner     = "OR"

  documentation {
    content   = <<EOF
### ❌ AGENT FACTORY ISSUE OUTCOMES SYNC DID NOT RUN
**Alert Trigger**: The daily `${local.job_name}` job (or its Cloud Scheduler trigger) logged an error: GitHub issue resolution outcomes were not synced into `factory_issue_outcomes`.

#### 🛠️ Immediate On-Call Action Plan:
1. Read the error: Logs Explorer, `${local.job_logs} AND severity>=ERROR` (the job's own entry starts with `${local.marker_failed}`), or `${local.scheduler_logs}`.
2. GitHub HTTP 403 rate-limit errors: verify whether the repository needs a token or retry once the rate-limit window resets.
3. BigQuery errors: verify `factory_issue_outcomes` and `usage_events` exist in layer 4, then re-run: `gcloud run jobs execute ${local.job_name} --region ${var.region} --project <governance project>`.
EOF
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "Factory outcomes job or schedule error"
    condition_matched_log {
      filter = "((${local.job_logs}) OR (${local.scheduler_logs})) AND severity>=ERROR"
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "86400s"
  }

  notification_channels = var.notification_channels
}
