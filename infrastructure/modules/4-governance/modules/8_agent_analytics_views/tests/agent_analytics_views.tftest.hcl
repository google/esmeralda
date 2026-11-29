# Agent analytics views with a mocked google provider: one view per (existing events table, event type),
# none for a table the plugin hasn't created yet, none before the dataset exists.
# Run by tests/governance/test_agent_analytics_views.py (terraform test).

mock_provider "google" {}
mock_provider "google-beta" {}

variables {
  governance_project_id = "esm-dev-governance-sfx"
  dataset_id            = "esmeralda_telemetry_logs_dev"
  event_tables          = ["agent_a_events", "agent_b_events"]
}

run "views_for_every_existing_events_table" {
  command = apply

  override_data {
    target = data.google_bigquery_datasets.governance
    values = {
      datasets = [{ dataset_id = "esmeralda_telemetry_logs_dev", friendly_name = "", labels = {}, location = "US" }]
    }
  }

  override_data {
    target = data.google_bigquery_tables.telemetry
    values = {
      tables = [
        { table_id = "agent_a_events", labels = {} },
        { table_id = "agent_b_events", labels = {} },
        { table_id = "usage_events", labels = {} },
      ]
    }
  }

  assert {
    condition     = length(google_bigquery_table.event_views) == 2 * length(jsondecode(file("${path.module}/event_views.json")).event_views)
    error_message = "Expected one view per event type for each of the two events tables, got ${length(google_bigquery_table.event_views)}."
  }

  assert {
    condition     = google_bigquery_table.event_views["agent_a_events/LLM_RESPONSE"].table_id == "v_agent_a_llm_response"
    error_message = "View names are v_<agent>_<event type>."
  }

  assert {
    condition     = google_bigquery_table.event_views["agent_b_events/TOOL_COMPLETED"].table_id == "v_agent_b_tool_completed"
    error_message = "Each events table gets its own prefixed views."
  }

  assert {
    condition = alltrue([
      for v in google_bigquery_table.event_views :
      v.project == "esm-dev-governance-sfx" && v.dataset_id == "esmeralda_telemetry_logs_dev" && !v.deletion_protection
    ])
    error_message = "Views live in the telemetry dataset of the governance project and can be removed."
  }

  assert {
    condition     = strcontains(google_bigquery_table.event_views["agent_a_events/LLM_RESPONSE"].view[0].query, "FROM\n  `esm-dev-governance-sfx.esmeralda_telemetry_logs_dev.agent_a_events`\nWHERE\n  event_type = 'LLM_RESPONSE'")
    error_message = "The view reads its own events table, filtered on its event type."
  }

  assert {
    condition     = google_bigquery_table.event_views["agent_a_events/LLM_RESPONSE"].view[0].use_legacy_sql == false
    error_message = "Views use standard SQL."
  }

  assert {
    condition     = length(output.missing_event_tables) == 0
    error_message = "Both tables exist."
  }
}

run "no_views_for_a_table_not_created_yet" {
  command = apply

  override_data {
    target = data.google_bigquery_datasets.governance
    values = {
      datasets = [{ dataset_id = "esmeralda_telemetry_logs_dev", friendly_name = "", labels = {}, location = "US" }]
    }
  }

  override_data {
    target = data.google_bigquery_tables.telemetry
    values = {
      tables = [{ table_id = "agent_a_events", labels = {} }]
    }
  }

  assert {
    condition     = length([for k in keys(google_bigquery_table.event_views) : k if startswith(k, "agent_b_events/")]) == 0
    error_message = "No views over a table that doesn't exist (BigQuery rejects them)."
  }

  assert {
    condition     = output.missing_event_tables == ["agent_b_events"]
    error_message = "The missing table is reported: ${jsonencode(output.missing_event_tables)}"
  }
}

run "no_views_before_the_dataset_exists" {
  command = apply

  override_data {
    target = data.google_bigquery_datasets.governance
    values = {
      datasets = []
    }
  }

  assert {
    condition     = length(data.google_bigquery_tables.telemetry) == 0
    error_message = "The tables of a dataset that doesn't exist yet must not be listed (new environment)."
  }

  assert {
    condition     = length(google_bigquery_table.event_views) == 0
    error_message = "No views on a new environment."
  }

  assert {
    condition     = output.missing_event_tables == ["agent_a_events", "agent_b_events"]
    error_message = "Every configured table is reported missing."
  }
}

run "event_tables_must_be_events_tables" {
  command = plan

  variables {
    event_tables = ["Agent-A"]
  }

  expect_failures = [var.event_tables]
}
