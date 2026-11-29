-- ${view_name}: the ${event_type} rows of the BigQuery Agent Analytics events table ${table}, with the
-- event's JSON payload unnested into typed columns.
--
-- Same SELECT as the per-event-type view that the ADK BigQuery Agent Analytics plugin creates itself
-- when create_views=True (google-adk, google/adk/plugins/bigquery_agent_analytics_plugin.py,
-- _VIEW_SQL_TEMPLATE; Copyright Google LLC, Apache License 2.0). The columns come from
-- modules/8_agent_analytics_views/event_views.json. Esmeralda creates these views in Terraform instead,
-- so agents keep write-only access to the events dataset (no query jobs at startup).
SELECT
  ${join(",\n  ", columns)}
FROM
  `${project}.${dataset}.${table}`
WHERE
  event_type = '${event_type}'
