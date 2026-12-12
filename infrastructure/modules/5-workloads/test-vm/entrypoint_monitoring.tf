resource "google_monitoring_metric_descriptor" "entrypoint_probe" {
  project      = var.project_id
  type         = "custom.googleapis.com/esmeralda/entrypoint_probe_success"
  metric_kind  = "GAUGE"
  value_type   = "INT64"
  description  = "Private entry point probe result: 1 for success, 0 for failure"
  display_name = "Esmeralda entry point probe success"
}

locals {
  entrypoint_probe_filter = join(" AND ", [
    "metric.type = \"${google_monitoring_metric_descriptor.entrypoint_probe.type}\"",
    "resource.type = \"global\"",
    "resource.labels.project_id = \"${var.project_id}\"",
  ])
}

resource "google_monitoring_alert_policy" "entrypoint_probe" {
  project               = var.governance_project_id
  display_name          = "Esmeralda private entry point health (${var.environment})"
  combiner              = "OR"
  notification_channels = var.alert_notification_channels

  conditions {
    display_name = "Private entry point probe fails"
    condition_threshold {
      filter          = local.entrypoint_probe_filter
      comparison      = "COMPARISON_LT"
      threshold_value = 1
      duration        = "300s"

      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  conditions {
    display_name = "Private entry point probe stops reporting"
    condition_absent {
      filter   = local.entrypoint_probe_filter
      duration = "600s"
    }
  }

  documentation {
    mime_type = "text/markdown"
    content   = "On the private test VM, inspect `journalctl -u esmeralda-entrypoint-probe.service`. Check the private DNS record, entry point certificate, and load balancer. If metrics stopped, also check the timer and the VM's connection to Cloud Monitoring."
  }
}
