# ------------------------------------------------------------------------------
# AGENT ANALYTICS VIEWS (BigQuery Agent Analytics plugin events tables)
# ------------------------------------------------------------------------------
# Agents that run the ADK BigQuery Agent Analytics plugin stream their events into
# <telemetry dataset>.<agent>_events (Storage Write API; the agent identity only needs
# roles/bigquery.dataEditor). The plugin can also create one view per event type, but it does that
# with CREATE OR REPLACE VIEW query jobs at every start, which would need roles/bigquery.jobUser on the
# governance project: a project-level grant that lets the agent run SQL over every governance dataset.
# The agents run with create_views=False instead, and the platform creates the same views here.
#
# The view columns are the plugin's own (event_views.json, copied from google-adk; Copyright Google LLC,
# Apache License 2.0). tests/governance/test_agent_analytics_views.py fails when the installed
# google-adk defines different views, so an ADK upgrade that adds event types or columns shows up
# offline.
#
# The plugin creates the events table on the agent's first start, and BigQuery won't create a view
# over a table that doesn't exist. So views are only planned for the configured tables that already
# exist: on a new environment, re-apply this layer after the first deploy of an agent that writes
# events (the next plan shows the views to add).

terraform {
  required_providers {
    google = {
      source = "hashicorp/google"
    }
    # The dataset and table listings (google_bigquery_datasets, google_bigquery_tables) come from
    # google-beta: they were missing from the google 5.x line this layer used to pin. Units now run
    # one pinned google / google-beta version (infrastructure/versions.yaml).
    google-beta = {
      source  = "hashicorp/google-beta"
      version = ">= 8.4.0, < 9.0.0"
    }
  }
}

locals {
  definitions    = jsondecode(file("${path.module}/event_views.json"))
  common_columns = local.definitions.common_columns
  event_views    = local.definitions.event_views

  dataset_exists = contains([for d in data.google_bigquery_datasets.governance.datasets : d.dataset_id], var.dataset_id)
  existing_tables = local.dataset_exists ? toset([
    for t in data.google_bigquery_tables.telemetry[0].tables : t.table_id
  ]) : toset([])

  # Configured tables that exist now; the others are reported in the missing_event_tables output.
  ready_tables = { for t in var.event_tables : t => t if contains(local.existing_tables, t) }

  # One view per (events table, event type). The prefix keeps several agents' views apart in the shared
  # dataset: ai_coe_mortgage_specialist_events -> v_ai_coe_mortgage_specialist_llm_request.
  views = merge([
    for table in keys(local.ready_tables) : {
      for event_type, columns in local.event_views :
      "${table}/${event_type}" => {
        table      = table
        event_type = event_type
        view_name  = "v_${trimsuffix(table, "_events")}_${lower(event_type)}"
        columns    = concat(local.common_columns, columns)
      }
    }
  ]...)
}

data "google_bigquery_datasets" "governance" {
  provider = google-beta
  project  = var.governance_project_id
}

data "google_bigquery_tables" "telemetry" {
  provider   = google-beta
  count      = local.dataset_exists ? 1 : 0
  project    = var.governance_project_id
  dataset_id = var.dataset_id
}

resource "google_bigquery_table" "event_views" {
  for_each            = local.views
  project             = var.governance_project_id
  dataset_id          = var.dataset_id
  table_id            = each.value.view_name
  deletion_protection = false
  description         = "${each.value.event_type} events from ${each.value.table} (BigQuery Agent Analytics plugin), JSON payload unnested into typed columns."

  view {
    query = templatefile("${path.module}/../../sql/agent_analytics_event_view.sql.tpl", {
      view_name  = each.value.view_name
      event_type = each.value.event_type
      project    = var.governance_project_id
      dataset    = var.dataset_id
      table      = each.value.table
      columns    = each.value.columns
    })
    use_legacy_sql = false
  }
}
