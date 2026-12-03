# Agent factory hourly budget alert (only when an hourly budget is set: env.yaml
# monitoring_config.factory_hourly_budget_usd / factory_hourly_budget_team_usd).
#
# The spend per billed team is computed in BigQuery, not from a log-based metric: the paying team comes
# from the principal_teams join and the cost from the price estimate, neither of which is in the
# gateway's usage records. The hourly scheduled query of modules/4_finops_analytics (factory_cost.tf)
# fails its run with var.factory_budget_marker when a team is over budget for the hour that just ended;
# the Data Transfer Service logs that failure, and this log-match condition opens an incident.
resource "google_monitoring_alert_policy" "factory_hourly_budget" {
  count        = var.factory_hourly_budget_enabled ? 1 : 0
  project      = var.governance_project_id
  display_name = "[Esmeralda ${var.environment}] Agent Factory Hourly Spend Over Budget"
  combiner     = "OR"

  documentation {
    content   = <<EOF
### 💸 AGENT FACTORY HOURLY SPEND OVER BUDGET
**Alert Trigger**: In the hour that just ended, at least one billed team spent more on agent factory model calls than its hourly budget (estimated USD, env.yaml `monitoring_config`). The log entry names the hour, each team over budget, its spend, its budget and its call count.

#### 🛠️ Immediate On-Call Action Plan:
1. See who spent it (agent, owner team, model):
   `SELECT * FROM esmeralda_telemetry_logs_${var.environment}.vw_factory_hourly_cost WHERE hour = TIMESTAMP('<hour from the alert>') ORDER BY est_cost_usd DESC`
2. History per team: `SELECT * FROM esmeralda_telemetry_logs_${var.environment}.factory_hourly_spend ORDER BY hour DESC`
3. A runaway agent: stop it from the Scion Hub, or lower its quota. `billed_team = 'unattributed'`: the caller has no principal_teams row (check the catalog).
4. A planned spike: raise the team's budget (`factory_hourly_budget_team_usd`) and re-apply layer 4.
EOF
    mime_type = "text/markdown"
  }

  conditions {
    display_name = "Agent factory hourly spend over a billed team's budget"
    condition_matched_log {
      filter = "resource.type=\"bigquery_dts_config\" AND severity>=ERROR AND jsonPayload.message:\"${var.factory_budget_marker}\""
      label_extractors = {
        hour = "REGEXP_EXTRACT(jsonPayload.message, \"hour=([0-9T:-]+Z)\")"
      }
    }
  }

  # Log-match conditions need a notification rate limit; one run per hour, so one notification per hour.
  alert_strategy {
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "3600s"
  }

  notification_channels = local.alert_channel_names
}
