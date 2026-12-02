# ------------------------------------------------------------------------------
# AGENT FACTORY HOURLY COST (vw_factory_hourly_cost) AND HOURLY BUDGET CHECK
# ------------------------------------------------------------------------------
# vw_factory_hourly_cost: the factory's token usage and estimated cost per hour, billed team, agent,
# owner team and model, on top of vw_usage_billable (same attribution and price estimate as
# vw_monthly_agent_chargeback). It joins factory_agent_owners, which the layer-5 iap-egress unit loads
# from the catalog. A view needs its tables at creation, so this layer creates that table when it is
# missing, with the same DDL as the iap-egress loader (CREATE TABLE IF NOT EXISTS: whoever runs first
# creates it, the other is a no-op). Where the factory is off, the table and the view stay empty.
#
# Hourly budget per billed team (var.factory_hourly_budget, env.yaml monitoring_config): off when no
# budget is set. When on, a BigQuery scheduled query (Data Transfer Service, every hour, as its own
# service account) rolls the view up into factory_hourly_spend and fails its run with
# local.factory_budget_marker when a team spent more than its budget in the hour that just ended. The
# log-match alert in modules/3_alert_policies turns that failure into an incident. Why not a log-based
# metric: the gateway usage records carry tokens but neither the paying team (it comes from
# principal_teams, a BigQuery join) nor a cost, and the model hop and the workload record of one
# request would both be counted.

locals {
  factory_owners_table = "${var.governance_project_id}.esmeralda_telemetry_logs_${var.environment}.factory_agent_owners"
  # Same statement as modules/5-workloads/iap-egress/factory_owners.tf (tests/governance keeps them equal).
  factory_owners_ddl = join("\n", [
    "CREATE TABLE IF NOT EXISTS `${local.factory_owners_table}` (agent STRING NOT NULL, owner_team STRING NOT NULL, owner_cost_center STRING, source STRING NOT NULL)",
    "OPTIONS (description = \"Agent factory: agent (usage records' workload_name) -> the team that maintains it. Written by the iap-egress unit from the catalog; the paying team comes from principal_teams.\");",
  ])

  factory_budget_enabled = var.factory_hourly_budget.default_usd > 0 || anytrue([for usd in values(var.factory_hourly_budget.team_usd) : usd > 0])
  factory_budget_marker  = "ESMERALDA_FACTORY_BUDGET_EXCEEDED"
}

resource "random_id" "factory_agent_owners_table" {
  byte_length = 4
  keepers = {
    sql = sha256(local.factory_owners_ddl)
  }
}

resource "google_bigquery_job" "factory_agent_owners_table" {
  project  = var.governance_project_id
  location = var.bigquery_location
  job_id   = "esmeralda_factory_agent_owners_table_${substr(sha256(local.factory_owners_ddl), 0, 12)}_${random_id.factory_agent_owners_table.hex}"

  labels = {
    writer = "layer-4"
  }

  query {
    query              = local.factory_owners_ddl
    use_legacy_sql     = false
    create_disposition = ""
    write_disposition  = ""
  }
}

resource "google_bigquery_table" "vw_factory_hourly_cost" {
  dataset_id  = "esmeralda_telemetry_logs_${var.environment}"
  table_id    = "vw_factory_hourly_cost"
  project     = var.governance_project_id
  description = "[START HERE - FinOps] Agent factory token usage and estimated cost per hour, by billed_team, agent, owner team (factory_agent_owners) and model (built on vw_usage_billable; unattributed units stay visible)."

  view {
    query = templatefile("${path.module}/../../sql/vw_factory_hourly_cost.sql.tpl", {
      dataset_id         = "esmeralda_telemetry_logs_${var.environment}"
      factory_project_id = var.factory_project_id
    })
    use_legacy_sql = false
  }

  depends_on = [
    google_bigquery_table.vw_usage_billable,
    google_bigquery_job.factory_agent_owners_table,
  ]
}

# --- Hourly budget check (only with a budget) ---------------------------------

resource "google_bigquery_table" "factory_hourly_spend" {
  count               = local.factory_budget_enabled ? 1 : 0
  dataset_id          = "esmeralda_telemetry_logs_${var.environment}"
  table_id            = "factory_hourly_spend"
  project             = var.governance_project_id
  deletion_protection = false
  description         = "Agent factory spend per hour and billed team, written every hour by the esmeralda-factory-hourly-spend scheduled query from vw_factory_hourly_cost, with the team's hourly budget (env.yaml monitoring_config)."

  time_partitioning {
    type  = "DAY"
    field = "hour"
  }

  schema = jsonencode([
    { name = "hour", type = "TIMESTAMP", mode = "REQUIRED", description = "Start of the hour (UTC)" },
    { name = "billed_team", type = "STRING", mode = "REQUIRED", description = "Team that pays (vw_factory_hourly_cost.billed_team; 'unattributed' when nobody does)" },
    { name = "llm_calls", type = "INT64", mode = "NULLABLE", description = "Model calls" },
    { name = "input_tokens", type = "INT64", mode = "NULLABLE", description = "Input tokens (includes cached)" },
    { name = "cached_tokens", type = "INT64", mode = "NULLABLE", description = "Cached input tokens" },
    { name = "output_tokens", type = "INT64", mode = "NULLABLE", description = "Output tokens (includes reasoning)" },
    { name = "est_cost_usd", type = "FLOAT64", mode = "NULLABLE", description = "Estimated cost (list-price estimate, see vw_factory_hourly_cost)" },
    { name = "verified_cost_usd", type = "FLOAT64", mode = "NULLABLE", description = "Part of est_cost_usd with a verified caller" },
    { name = "budget_usd", type = "FLOAT64", mode = "NULLABLE", description = "The team's hourly budget when the row was written (0 = none)" },
    { name = "over_budget", type = "BOOL", mode = "NULLABLE", description = "est_cost_usd > budget_usd (with a budget)" },
    { name = "updated_at", type = "TIMESTAMP", mode = "NULLABLE", description = "Last write by the scheduled query" },
  ])
}

resource "google_project_service" "bigquerydatatransfer" {
  count              = local.factory_budget_enabled ? 1 : 0
  project            = var.governance_project_id
  service            = "bigquerydatatransfer.googleapis.com"
  disable_on_destroy = false
}

# The Data Transfer Service runs the scheduled query as this account: it reads the views and their
# tables (both datasets) and writes factory_hourly_spend, nothing else.
resource "google_service_account" "factory_spend" {
  count        = local.factory_budget_enabled ? 1 : 0
  project      = var.governance_project_id
  account_id   = "esmeralda-spend-${var.environment}"
  display_name = "Esmeralda factory hourly spend check (${var.environment})"
  description  = "Runs the esmeralda-factory-hourly-spend scheduled query: reads vw_factory_hourly_cost, writes factory_hourly_spend."
}

resource "google_project_iam_member" "factory_spend_job_user" {
  count   = local.factory_budget_enabled ? 1 : 0
  project = var.governance_project_id
  role    = "roles/bigquery.jobUser"
  member  = "serviceAccount:${google_service_account.factory_spend[0].email}"
}

resource "google_bigquery_dataset_iam_member" "factory_spend_viewer" {
  for_each   = local.factory_budget_enabled ? toset(["esmeralda_telemetry_logs_${var.environment}", var.usage_dataset_id]) : toset([])
  project    = var.governance_project_id
  dataset_id = each.value
  role       = "roles/bigquery.dataViewer"
  member     = "serviceAccount:${google_service_account.factory_spend[0].email}"
}

resource "google_bigquery_table_iam_member" "factory_spend_writer" {
  count      = local.factory_budget_enabled ? 1 : 0
  project    = var.governance_project_id
  dataset_id = google_bigquery_table.factory_hourly_spend[0].dataset_id
  table_id   = google_bigquery_table.factory_hourly_spend[0].table_id
  role       = "roles/bigquery.dataEditor"
  member     = "serviceAccount:${google_service_account.factory_spend[0].email}"
}

# The Data Transfer Service agent mints the account's tokens.
resource "google_project_service_identity" "bigquerydatatransfer" {
  count    = local.factory_budget_enabled ? 1 : 0
  provider = google-beta
  project  = var.governance_project_id
  service  = "bigquerydatatransfer.googleapis.com"

  depends_on = [google_project_service.bigquerydatatransfer]
}

resource "google_service_account_iam_member" "factory_spend_token_creator" {
  count              = local.factory_budget_enabled ? 1 : 0
  service_account_id = google_service_account.factory_spend[0].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${google_project_service_identity.bigquerydatatransfer[0].email}"
}

resource "time_sleep" "factory_spend_iam" {
  count           = local.factory_budget_enabled ? 1 : 0
  create_duration = "60s"

  depends_on = [
    google_project_iam_member.factory_spend_job_user,
    google_bigquery_dataset_iam_member.factory_spend_viewer,
    google_bigquery_table_iam_member.factory_spend_writer,
    google_service_account_iam_member.factory_spend_token_creator,
  ]
}

resource "google_bigquery_data_transfer_config" "factory_hourly_spend" {
  count                = local.factory_budget_enabled ? 1 : 0
  project              = var.governance_project_id
  location             = var.bigquery_location
  display_name         = "esmeralda-factory-hourly-spend-${var.environment}"
  data_source_id       = "scheduled_query"
  schedule             = "every 1 hours"
  service_account_name = google_service_account.factory_spend[0].email

  params = {
    query = templatefile("${path.module}/../../sql/factory_hourly_spend.sql.tpl", {
      dataset_id     = "esmeralda_telemetry_logs_${var.environment}"
      default_usd    = var.factory_hourly_budget.default_usd
      team_usd       = var.factory_hourly_budget.team_usd
      lookback_hours = 3
      marker         = local.factory_budget_marker
    })
  }

  depends_on = [
    google_bigquery_table.vw_factory_hourly_cost,
    time_sleep.factory_spend_iam,
  ]
}
