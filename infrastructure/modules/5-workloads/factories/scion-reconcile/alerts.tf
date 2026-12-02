# infrastructure/modules/5-workloads/factories/scion-reconcile/alerts.tf
# Log-match alerts on the job's structured entries (esmeralda.ops.factory_reconcile MARKER_*), in the
# governance project on the layer-4 channels, like the factory hourly budget alert (#320).

locals {
  marker_discrepancies = "ESMERALDA_FACTORY_RECONCILE_DISCREPANCIES"
  marker_failed        = "ESMERALDA_FACTORY_RECONCILE_FAILED"
  job_logs             = "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${local.job_name}\""
  scheduler_logs       = "resource.type=\"cloud_scheduler_job\" AND resource.labels.job_id=\"${local.job_name}\""
}

resource "google_monitoring_alert_policy" "discrepancies" {
  project      = var.governance_project_id
  display_name = "[Esmeralda ${var.environment}] Agent Factory Run Reconciliation Discrepancies"
  combiner     = "OR"

  documentation {
    content   = <<EOF
### 🔎 AGENT FACTORY RUN ORIGIN DISAGREES WITH THE HUB
**Alert Trigger**: The daily `${local.job_name}` job found usage records whose declared run origin (root run, parent run, Scion project, payer, initiator, origin) disagrees with the Scion hub's agents and ancestry for the day in the alert. The log entry lists the counts per check and up to 50 discrepancies.

#### 🛠️ Immediate On-Call Action Plan:
1. Read the entry: Logs Explorer, `${local.job_logs} AND jsonPayload.message:"${local.marker_discrepancies}"` (fields `checks`, `discrepancies`).
2. Re-run it by hand for that day: `esmeralda factory reconcile --env ${var.environment} --day <day>` (add `--json` for every row).
3. `root_unknown` for runs older than the run-origin headers, or `payer_missing` calls, are expected until the harness sends the headers. A forged payer or initiator (`payer_mismatch`, `initiator_mismatch`) is not: find the agent in the hub and stop it.
EOF
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "Factory reconcile found discrepancies"
    condition_matched_log {
      filter = "${local.job_logs} AND jsonPayload.message:\"${local.marker_discrepancies}\""
      label_extractors = {
        day   = "EXTRACT(jsonPayload.day)"
        count = "EXTRACT(jsonPayload.count)"
      }
    }
  }

  # One run a day: at most one notification a day.
  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "86400s"
  }

  notification_channels = var.notification_channels
}

resource "google_monitoring_alert_policy" "failures" {
  project      = var.governance_project_id
  display_name = "[Esmeralda ${var.environment}] Agent Factory Run Reconciliation Failed"
  combiner     = "OR"

  documentation {
    content   = <<EOF
### ❌ AGENT FACTORY RUN RECONCILIATION DID NOT RUN
**Alert Trigger**: The daily `${local.job_name}` job (or its Cloud Scheduler trigger) logged an error: the check could not run, so the day's run origin was not compared with the hub.

#### 🛠️ Immediate On-Call Action Plan:
1. Read the error: Logs Explorer, `${local.job_logs} AND severity>=ERROR` (the job's own entry starts with `${local.marker_failed}`), or `${local.scheduler_logs}`.
2. `team projects not visible to the reconciler's hub user`: a hub admin must give `${local.account_id}@...` the hub's project-viewer role on those projects (runbook, manual steps).
3. `signJwt` / HTTP 401 or 403 from IAP: the account lost its IAP access on the hub proxy or its token creator binding on itself; re-apply `factories/scion-reconcile`.
4. BigQuery errors: check the `usage_events` view in layer 4. Then start the job again: `gcloud run jobs execute ${local.job_name} --region ${var.region} --project <governance project>`.
EOF
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "Factory reconcile job or schedule error"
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
