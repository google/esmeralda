# ------------------------------------------------------------------------------
# AGENT FACTORY COST PER RESOLVED ISSUE (factory_issue_outcomes + views)
# ------------------------------------------------------------------------------
# factory_issue_outcomes: GitHub issue outcomes (issue state, fork PRs, merged upstream PRs,
# resolution status, attempt counts) synced idempotently by `esmeralda factory outcomes` (manual or
# scheduled via layer-5 unit factories/scion-outcomes). Pre-created here so the views deploy cleanly
# on Day 1 and stay empty wherever the factory is off.
#
# vw_factory_cost_per_issue: joins gateway-metered usage_events (factory runs with run_issue /
# run_root), vw_principal_teams, factory_agent_owners, and factory_issue_outcomes to measure total
# cost across all attempts (including failed attempts), role split (lead/builder/reviewer), cache
# hit ratio, and resolution outcome per issue.
#
# vw_factory_cost_per_issue_monthly: monthly summary (median, p90, resolution rate, effective cost
# per resolved issue) by billing_team and owner_team.

resource "google_bigquery_table" "factory_issue_outcomes" {
  dataset_id          = "esmeralda_telemetry_logs_${var.environment}"
  table_id            = "factory_issue_outcomes"
  project             = var.governance_project_id
  deletion_protection = false
  description         = "GitHub issue resolution outcomes (fork PRs, merged upstream PRs, attempts, resolution status) synced by esmeralda factory outcomes; joined by vw_factory_cost_per_issue."

  time_partitioning {
    type  = "DAY"
    field = "synced_at"
  }

  clustering = ["repo", "team", "resolved"]

  schema = jsonencode([
    { name = "repo", type = "STRING", mode = "REQUIRED", description = "Upstream GitHub repository (owner/name)" },
    { name = "issue_number", type = "INT64", mode = "REQUIRED", description = "Upstream GitHub issue number" },
    { name = "issue_title", type = "STRING", mode = "NULLABLE", description = "Upstream GitHub issue title" },
    { name = "issue_state", type = "STRING", mode = "REQUIRED", description = "Upstream GitHub issue state (open | closed | unknown)" },
    { name = "fork_pr_numbers", type = "INT64", mode = "REPEATED", description = "Fork pull request numbers referencing this issue" },
    { name = "upstream_pr_numbers", type = "INT64", mode = "REPEATED", description = "Merged upstream pull request numbers referencing this issue" },
    { name = "resolved", type = "BOOL", mode = "REQUIRED", description = "TRUE when closed as completed or linked to a merged upstream PR" },
    { name = "resolved_at", type = "TIMESTAMP", mode = "NULLABLE", description = "Resolution timestamp (earliest merged upstream PR or issue closed_at)" },
    { name = "first_pr_at", type = "TIMESTAMP", mode = "NULLABLE", description = "Creation timestamp of the earliest PR (fork or upstream) referencing this issue" },
    { name = "issue_size", type = "STRING", mode = "NULLABLE", description = "Optional GitHub size label (e.g. size/S, size/M, size/L) for cost normalization" },
    { name = "attempts", type = "INT64", mode = "REQUIRED", description = "Total factory attempts for this issue (max of usage root runs and fork PRs)" },
    { name = "synced_at", type = "TIMESTAMP", mode = "REQUIRED", description = "UTC timestamp of the sync run that wrote this row" },
    { name = "team", type = "STRING", mode = "NULLABLE", description = "Paying catalog team associated with this issue's factory runs" },
    { name = "source", type = "STRING", mode = "REQUIRED", description = "Sync source identifier (e.g. github_sync | scheduled)" },
  ])
}

resource "google_bigquery_table" "vw_factory_cost_per_issue" {
  dataset_id  = "esmeralda_telemetry_logs_${var.environment}"
  table_id    = "vw_factory_cost_per_issue"
  project     = var.governance_project_id
  description = "[START HERE - FinOps] Agent factory cost per issue across all attempts (including failed runs), role split (lead/builder/reviewer), cache hit ratio, and GitHub resolution outcome (usage_events + factory_agent_owners + factory_issue_outcomes)."

  view {
    query = templatefile("${path.module}/../../sql/vw_factory_cost_per_issue.sql.tpl", {
      dataset_id = "esmeralda_telemetry_logs_${var.environment}"
    })
    use_legacy_sql = false
  }

  depends_on = [
    google_bigquery_table.usage_events,
    google_bigquery_table.vw_principal_teams,
    google_bigquery_job.factory_agent_owners_table,
    google_bigquery_table.factory_issue_outcomes,
  ]
}

resource "google_bigquery_table" "vw_factory_cost_per_issue_monthly" {
  dataset_id  = "esmeralda_telemetry_logs_${var.environment}"
  table_id    = "vw_factory_cost_per_issue_monthly"
  project     = var.governance_project_id
  description = "[START HERE - FinOps] Monthly agent factory cost per issue summary (median, p90, resolution rate, effective cost per resolved issue) by billing_team and owner_team (built on vw_factory_cost_per_issue)."

  view {
    query = templatefile("${path.module}/../../sql/vw_factory_cost_per_issue_monthly.sql.tpl", {
      dataset_id = "esmeralda_telemetry_logs_${var.environment}"
    })
    use_legacy_sql = false
  }

  depends_on = [
    google_bigquery_table.vw_factory_cost_per_issue,
  ]
}
