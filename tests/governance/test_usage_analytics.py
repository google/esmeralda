# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline contract tests for Layer 4 usage analytics (esmeralda.usage sink, views, metrics, SLOs)."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
GOVERNANCE = REPO_ROOT / "infrastructure/modules/4-governance"
SINKS_DIR = GOVERNANCE / "modules/1_telemetry_sinks"
ALERTS_DIR = GOVERNANCE / "modules/3_alert_policies"
FINOPS_TF = GOVERNANCE / "modules/4_finops_analytics/main.tf"
SQL_DIR = GOVERNANCE / "sql"

USAGE_FILTER = 'jsonPayload.schema=\\"esmeralda.usage\\"'  # as written inside an HCL string


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _blocks(text: str, kind: str, rtype: str) -> dict[str, str]:
    """Return {name: body} for every `<kind> "<rtype>" "<name>" { ... }` block (brace matched)."""
    out: dict[str, str] = {}
    for m in re.finditer(rf'^{kind} "{re.escape(rtype)}" "([^"]+)" \{{', text, re.M):
        depth, i = 0, m.end() - 1
        while True:
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        out[m.group(1)] = text[m.end() : i]
    return out


def _module_tf(directory: pathlib.Path) -> str:
    return "\n".join(_read(p) for p in sorted(directory.glob("*.tf")))


def _sql_without_comments(name: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in _read(SQL_DIR / name).splitlines())


def _final_select_columns(name: str) -> list[str]:
    """Column aliases of the outermost SELECT ... FROM of a view (good enough for our templates)."""
    sql = _sql_without_comments(name)
    last_select = sql.rindex("\nSELECT")
    body = sql[last_select : sql.index("\nFROM", last_select)]
    cols = []
    depth = 0
    current = ""
    for ch in body[len("\nSELECT") :]:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            cols.append(current)
            current = ""
        else:
            current += ch
    cols.append(current)
    names = []
    for col in cols:
        col = " ".join(col.split())
        m = re.search(r"\bAS (\w+)$", col)
        names.append(m.group(1) if m else col.split(".")[-1])
    return names


# ------------------------------------------------------------------------------
# Sink
# ------------------------------------------------------------------------------


def test_usage_sink_is_keyed_on_schema_never_on_log_name():
    sinks = _module_tf(SINKS_DIR)
    assert f'usage_sink_filter     = "{USAGE_FILTER}"' in sinks
    sink = _blocks(sinks, "resource", "google_logging_project_sink")["usage_events"]
    assert "filter = local.usage_sink_filter" in sink
    assert "logName" not in sink and "=~" not in sink
    assert "use_partitioned_tables = true" in sink
    assert "esmeralda_usage_" in _blocks(sinks, "resource", "google_bigquery_dataset")["usage_events"]
    # Landing tables exist before the sink can auto-create them.
    assert "depends_on = [google_bigquery_table.usage_landing]" in sink
    # Every project that can produce usage: governance (Agent Gateway) + spokes (agents, MCP, Apigee).
    assert "usage_source_projects = toset(concat([var.governance_project_id], var.spoke_project_ids))" in sinks


def test_usage_landing_tables_are_typed_and_day_partitioned():
    sinks = _module_tf(SINKS_DIR)
    landing = _blocks(sinks, "resource", "google_bigquery_table")["usage_landing"]
    assert 'type  = "DAY"' in landing and 'field = "timestamp"' in landing
    assert "schema = jsonencode(local.usage_landing_schema)" in landing
    schema = _read(SINKS_DIR / "usage_schema.tf")
    # Contract fields as Logging exports them (dots -> underscores, numbers -> FLOAT).
    for field in (
        '"schema"',
        '"schema_version", type = "FLOAT"',
        '"source"',
        '"trace_id"',
        '"verified", type = "BOOLEAN"',
        '"usage_input_tokens", type = "FLOAT"',
        '"usage_output_tokens", type = "FLOAT"',
        '"usage_cached_tokens", type = "FLOAT"',
        '"usage_reasoning_tokens", type = "FLOAT"',
        '"request_model"',
        '"dimensions"',
        '"product"',
    ):
        assert f"name = {field}" in schema, field


def test_central_and_audit_sinks_still_route_audit_logs_and_keep_usage_records():
    sinks = _read(SINKS_DIR / "main.tf")
    central = _blocks(sinks, "resource", "google_logging_project_sink")["central_sinks"]
    assert 'logName=~\\"cloudaudit.googleapis.com\\"' in central
    assert "NOT jsonPayload.schema=\\\"esmeralda.usage\\\"" in central  # never excluded as debug noise
    assert 'resource "google_bigquery_dataset_iam_member" "dataset_writers"' in sinks
    assert 'resource "google_storage_bucket" "telemetry_archive"' in sinks
    dlp = _read(GOVERNANCE / "modules/2_dlp_inspection/main.tf")
    assert "google_data_loss_prevention_inspect_template" in dlp


# ------------------------------------------------------------------------------
# Tables and views
# ------------------------------------------------------------------------------


def test_principal_teams_attribution_table_schema():
    finops = _read(FINOPS_TF)
    table = _blocks(finops, "resource", "google_bigquery_table")["principal_teams"]
    assert 'table_id            = "principal_teams"' in table
    assert "schema = jsonencode(local.principal_teams_columns)" in table
    # Base columns, in order, then the extension point.
    cols = re.findall(r'\{ name = "(\w+)", type = "STRING", mode = "(\w+)"', finops)
    assert cols[:4] == [("principal", "REQUIRED"), ("principal_type", "REQUIRED"), ("team", "REQUIRED"), ("source", "NULLABLE")]
    assert "], var.principal_teams_extra_columns)" in finops
    variables = _read(FINOPS_TF.parent / "variables.tf")
    for var in ("principal_teams", "principal_teams_extra_columns", "principal_type_values", "project_numbers"):
        assert f'variable "{var}"' in variables, var
    assert 'source         = optional(string, "terraform")' in variables
    assert '"gcp_project"' in variables


def test_principal_teams_view_unions_table_and_terraform_rows():
    view = _blocks(_read(FINOPS_TF), "resource", "google_bigquery_table")["vw_principal_teams"]
    assert "sql/vw_principal_teams.sql.tpl" in view
    assert "rows       = var.principal_teams" in view
    assert "contains(var.principal_type_values, r.principal_type)" in view
    sql = _read(SQL_DIR / "vw_principal_teams.sql.tpl")
    assert "FROM `${dataset_id}.principal_teams`" in sql
    assert "%{ for r in rows ~}" in sql and "jsonencode(r.principal)" in sql


def test_legacy_tables_are_kept_for_historical_data():
    tables = _blocks(_read(FINOPS_TF), "resource", "google_bigquery_table")
    for name in (
        "reasoning_engine_stdout",
        "unified_telemetry_events",
        "cloudaudit_activity",
        "vw_security_audit_trail",
        "apigee_interactions",
    ):
        assert name in tables, name


def test_governance_bigquery_datasets_and_tables_have_readability_metadata():
    sinks = _module_tf(SINKS_DIR)
    datasets = _blocks(sinks, "resource", "google_bigquery_dataset")
    for name in ("telemetry_logs", "usage_events"):
        body = datasets[name]
        assert re.search(r'\bfriendly_name\s*=\s*"[^"]+"', body), name
        assert re.search(r'\bdescription\s*=\s*"[^"]+"', body), name
        for label in ("managed_by", "environment", "layer", "domain"):
            assert re.search(rf"\b{label}\s*=", body), (name, label)
    assert "esmeralda_telemetry_logs_${var.environment}.usage_events" in datasets["usage_events"]
    landing = _blocks(sinks, "resource", "google_bigquery_table")["usage_landing"]
    assert "esmeralda_telemetry_logs_${var.environment}.usage_events" in landing

    for name, body in _blocks(_read(FINOPS_TF), "resource", "google_bigquery_table").items():
        assert re.search(r'\bdescription\s*=\s*"[^"]+"', body), f"missing description on {name}"


@pytest.mark.parametrize(
    ("view", "template", "must_reference", "must_not_reference"),
    [
        ("usage_events", "usage_events.sql.tpl", ["${usage_dataset_id}.${table}"], []),
        (
            "vw_usage_normalized",
            "vw_usage_normalized.sql.tpl",
            [
                "${dataset_id}.usage_events",
                "${dataset_id}.aiplatform_googleapis_com_reasoning_engine_stdout",
                "${dataset_id}.genai_telemetry_events",
                "${dataset_id}.vw_principal_teams",
            ],
            ["${dataset_id}.principal_teams`"],
        ),
        ("vw_usage_billable", "vw_usage_billable.sql.tpl", ["${dataset_id}.vw_usage_normalized"], ["reasoning_engine_stdout", "genai_telemetry_events"]),
        ("vw_monthly_chargeback", "vw_monthly_agent_chargeback.sql.tpl", ["${dataset_id}.vw_usage_billable"], ["reasoning_engine_stdout", "genai_telemetry_events"]),
        ("vw_request_level_telemetry", "vw_request_level_telemetry.sql.tpl", ["${dataset_id}.vw_usage_billable"], ["reasoning_engine_stdout", "genai_telemetry_events"]),
        (
            "vw_partner_apigee_chargeback",
            "vw_partner_apigee_chargeback.sql.tpl",
            ["${dataset_id}.vw_usage_normalized", "${dataset_id}.esmeralda_apigee_interactions", "${dataset_id}.vw_principal_teams"],
            ["${dataset_id}.principal_teams`", "vw_usage_billable", "reasoning_engine_stdout", "genai_telemetry_events"],
        ),
    ],
)
def test_view_references(view, template, must_reference, must_not_reference):
    resource = _blocks(_read(FINOPS_TF), "resource", "google_bigquery_table")[view]
    assert f"sql/{template}" in resource
    sql = _sql_without_comments(template)
    for ref in must_reference:
        assert f"`{ref}`" in sql, ref
    for ref in must_not_reference:
        assert ref not in sql, ref


def test_usage_events_unions_every_landing_table():
    sql = _read(SQL_DIR / "usage_events.sql.tpl")
    assert "%{ for i, table in landing_tables ~}" in sql
    assert "UNION ALL" in sql
    assert "WHERE jsonPayload.schema = 'esmeralda.usage'" in sql
    # Sinks may export an entry twice: one row per (insertId, timestamp), here and in the legacy stdout branch.
    assert "QUALIFY ROW_NUMBER() OVER (PARTITION BY insertId, timestamp) = 1" in sql
    assert "QUALIFY ROW_NUMBER() OVER (PARTITION BY insertId, timestamp) = 1" in _read(SQL_DIR / "vw_usage_normalized.sql.tpl")
    assert '{"name": "insertId", "type": "STRING"' in _read(FINOPS_TF)
    # Logging's export names for the contract's dotted keys.
    for col in ("gen_ai.usage_input_tokens", "gen_ai.usage_output_tokens", "gen_ai.request_model", "caller.verified", "gateway.product"):
        assert f"jsonPayload.{col}" in sql, col


def test_billing_never_sums_agent_invocation_rollups():
    sql = _sql_without_comments("vw_usage_billable.sql.tpl")
    assert "WHERE event IN ('llm.call', 'gateway.request')" in sql
    assert "agent.invocation" not in sql
    # Model-hop gateway llm.call wins over agent-ingress gateway.request (never sums both hops).
    assert "IF(gw_model.total_tokens > 0, gw_model, gw_ingress) AS gw" in sql
    # Gateway tokens first, then workload, then legacy.
    assert sql.index("WHEN gw.total_tokens > 0 THEN 'gateway'") < sql.index("WHEN wl.total_tokens > 0 THEN 'workload'")
    # Joined on trace_id + agent.
    assert "CONCAT(trace_id, '|', COALESCE(agent_key, ''))" in sql


def test_attribution_trusts_only_verified_callers():
    sql = _sql_without_comments("vw_usage_normalized.sql.tpl")
    order = [
        "THEN 'legacy'",
        "WHEN r.caller_verified AND r.caller_team IS NOT NULL THEN 'verified'",
        "WHEN r.caller_verified AND cpt.team IS NOT NULL THEN 'principal_table'",
        "WHEN r.source = 'workload' AND wpt.team IS NOT NULL THEN 'workload'",
        "THEN 'declared'",
        "ELSE 'unattributed'",
    ]
    positions = [sql.index(o) for o in order]
    assert positions == sorted(positions)
    assert "ON r.caller_verified AND cpt.principal = r.caller_principal" in sql
    # The workload floor keys on the log project (set by Cloud Logging), never on a payload field.
    assert "ON wpt.project_id = r.workload_project" in sql
    assert "WHEN r.source = 'workload' THEN wpt.team" in sql
    assert "COALESCE(billing_team, 'unattributed') AS billed_team" in sql
    # Declared projects only ever feed declared_team.
    assert "COALESCE(r.caller_team, dpt.team) AS declared_team" in sql
    billable = _sql_without_comments("vw_usage_billable.sql.tpl")
    assert billable.index("WHEN 'principal_table' THEN 0") < billable.index("WHEN 'workload' THEN 1") < billable.index("WHEN 'declared' THEN 2")


def test_project_numbers_are_mapped_to_ids():
    sql = _sql_without_comments("vw_usage_normalized.sql.tpl")
    assert "JSON_VALUE(TO_JSON(jsonPayload.caller.declared), '$.project_id') AS declared_project" in _read(SQL_DIR / "usage_events.sql.tpl")
    assert "LEFT JOIN project_numbers AS cpn ON cpn.project_number = r.caller_project_number" in sql
    assert "COALESCE(cpn.project_id, r.caller_project_number)" in sql
    main = _read(GOVERNANCE / "main.tf")
    assert 'data "google_project" "usage_sources"' in main
    assert "project_numbers               = { for p in data.google_project.usage_sources : p.number => p.project_id }" in main


def test_token_columns_are_int64():
    sql = _sql_without_comments("vw_usage_normalized.sql.tpl")
    # JSON payload numbers can be doubles ("336.0"): CAST(JSON_VALUE(...) AS INT64) would fail.
    assert not re.search(r"CAST\(JSON_VALUE\([^)]*tokens[^)]*\) AS INT64\)", sql)
    for col in ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens", "total_tokens"):
        assert f"CAST({col} AS INT64) AS {col}" in sql or f"AS INT64) AS {col}" in sql, col
        assert f"LAX_INT64(payload.tokens." in sql
    events = _read(SQL_DIR / "usage_events.sql.tpl")
    for key in ("input", "output", "cached", "reasoning"):
        assert f"SAFE_CAST(jsonPayload.gen_ai.usage_{key}_tokens AS INT64) AS {key}_tokens" in events, key


def test_chargeback_columns_are_backwards_compatible():
    cols = _final_select_columns("vw_monthly_agent_chargeback.sql.tpl")
    legacy = [
        "billing_month", "agent_id", "model", "total_requests", "total_tokens", "uncached_prompt_tokens",
        "cached_prompt_tokens", "cache_hit_ratio_pct", "est_uncached_prompt_cost_usd", "est_cached_prompt_cost_usd",
        "est_response_cost_usd", "est_reasoning_cost_usd", "net_total_chargeback_usd",
    ]
    assert cols[: len(legacy)] == legacy
    assert {"billed_team", "verified", "attribution"} <= set(cols)


def test_request_level_columns_are_backwards_compatible():
    cols = _final_select_columns("vw_request_level_telemetry.sql.tpl")
    legacy = [
        "timestamp", "session_id", "trace_id", "user_id", "agent_id", "execution_path", "model", "prompt_tokens",
        "completion_tokens", "thoughts_tokens", "cached_tokens", "total_tokens", "request_cost_usd",
    ]
    assert cols[: len(legacy)] == legacy
    assert {"billed_team", "verified", "token_source"} <= set(cols)


def test_partner_chargeback_columns_are_backwards_compatible():
    cols = _final_select_columns("vw_partner_apigee_chargeback.sql.tpl")
    legacy = [
        "billing_month", "consumer_app", "caller_identity", "caller_issuer", "proxy_name", "model_name",
        "total_requests", "error_requests", "quota_exceeded_requests", "total_input_tokens", "total_output_tokens",
        "total_thinking_tokens", "total_billed_tokens", "avg_request_gateway_latency_ms",
        "avg_target_backend_latency_ms", "avg_response_gateway_latency_ms", "avg_total_e2e_latency_ms",
        "estimated_cost_usd",
    ]
    assert cols[: len(legacy)] == legacy
    assert cols[len(legacy) :] == ["billed_team", "verified", "attribution"]
    sql = _sql_without_comments("vw_partner_apigee_chargeback.sql.tpl")
    # Contract rows: Apigee partner gateway records only (never standalone workload or model-hop rows);
    # partner-agents tokens are enriched once per trace_id via deduplicated trace_tokens join.
    contract = sql[sql.index("partner_gateway_requests AS") : sql.index("apigee_app_teams AS")]
    assert "AND source = 'gateway'" in contract
    assert "AND gateway_product = 'apigee'" in contract
    assert "AND event = 'gateway.request'" in contract
    assert "source = 'workload'" not in sql
    assert "LEFT JOIN trace_tokens AS tt" in contract
    assert "gateway_name = 'partner-agents'" in contract
    assert "COALESCE(http_status_code, 0) < 400" in contract
    assert "g.trace_join_rank = 1" in contract
    # Trace token enrichment applies gateway > workload > legacy deduplication per (trace_id, agent_key).
    trace_cte = sql[: sql.index("partner_gateway_requests AS")]
    assert "GROUP BY trace_id, agent_key" in trace_cte
    assert trace_cte.index("WHEN gw.total_tokens > 0 THEN gw") < trace_cte.index("WHEN wl.total_tokens > 0 THEN wl")
    # Legacy rows: attribution only from the authenticated Apigee app.
    assert "WHERE principal_type = 'apigee_app'" in sql
    assert "ON pt.principal = a.jsonPayload.consumer_app" in sql
    assert "consumer_client_id" not in sql  # the API key is never read
    # Never double counts a sink export.
    assert "QUALIFY ROW_NUMBER() OVER (PARTITION BY jsonPayload.apigee_message_id, timestamp) = 1" in sql
    assert "GROUP BY 1, 2, 3, 4, 5, 6, billed_team, verified, attribution" in sql


def test_partner_chargeback_trace_join_rank_ignores_non_qualifying_rows():
    """Earlier partner-mcp, usage-metering, or >= 400 calls sharing trace_id must not steal rank 1."""
    sql = _sql_without_comments("vw_partner_apigee_chargeback.sql.tpl")
    pgr_cte = sql[sql.index("partner_gateway_requests AS (") : sql.index("contract_interactions AS (")]
    ci_cte = sql[sql.index("contract_interactions AS (") : sql.index("apigee_app_teams AS (")]
    partition_match = re.search(r"PARTITION\s+BY\s+([^\n]+(?:\n[^\n]+)*?)\s+ORDER\s+BY", pgr_cte)
    assert partition_match is not None
    partition_expr = " ".join(partition_match.group(1).split())
    assert "trace_id" in partition_expr
    assert "gateway_name = 'partner-agents'" in partition_expr
    assert "COALESCE(http_status_code, 0) < 400" in partition_expr

    if sqlite3.sqlite_version_info < (3, 32, 0):
        pytest.skip("sqlite3 >= 3.32.0 required for window functions and IIF()")

    def _bq_to_sqlite(fragment: str) -> str:
        fragment = fragment.replace("`${dataset_id}.vw_usage_normalized`", "vw_usage_normalized")
        fragment = re.sub(r"\bIF\(", "IIF(", fragment)
        fragment = fragment.replace("FORMAT_TIMESTAMP('%Y-%m', g.timestamp)", "strftime('%Y-%m', g.timestamp)")
        return re.sub(r"\bGREATEST\(", "MAX(", fragment)

    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE vw_usage_normalized (
            record_id TEXT, timestamp TEXT, record_origin TEXT, source TEXT, gateway_product TEXT,
            event TEXT, trace_id TEXT, gateway_name TEXT, http_status_code INTEGER, caller_principal TEXT,
            model TEXT, billed_team TEXT, verified INTEGER, attribution TEXT, error_type TEXT,
            input_tokens INTEGER, output_tokens INTEGER, reasoning_tokens INTEGER, total_tokens INTEGER,
            latency_ms REAL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE trace_tokens (
            trace_id TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER,
            reasoning_tokens INTEGER, total_tokens INTEGER
        )
        """
    )
    rows = [
        (
            "r1", "2026-12-20T10:00:01Z", "usage_events", "gateway", "apigee", "gateway.request",
            "trace-mcp", "partner-mcp", 200, "app1", None, "team-a", 1, "principal_table",
            None, 0, 0, 0, 0, 10.0,
        ),
        (
            "r2", "2026-12-20T10:00:02Z", "usage_events", "gateway", "apigee", "gateway.request",
            "trace-mcp", "partner-agents", 200, "app1", None, "team-a", 1, "principal_table",
            None, 0, 0, 0, 0, 120.0,
        ),
        (
            "r3", "2026-12-20T10:01:01Z", "usage_events", "gateway", "apigee", "gateway.request",
            "trace-retry", "partner-agents", 429, "app1", None, "team-a", 1, "principal_table",
            "http_429", 0, 0, 0, 0, 5.0,
        ),
        (
            "r4", "2026-12-20T10:01:02Z", "usage_events", "gateway", "apigee", "gateway.request",
            "trace-retry", "partner-agents", 200, "app1", None, "team-a", 1, "principal_table",
            None, 0, 0, 0, 0, 150.0,
        ),
        (
            "r5", "2026-12-20T10:01:03Z", "usage_events", "gateway", "apigee", "gateway.request",
            "trace-retry", "partner-agents", 200, "app1", None, "team-a", 1, "principal_table",
            None, 0, 0, 0, 0, 160.0,
        ),
    ]
    conn.executemany("INSERT INTO vw_usage_normalized VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO trace_tokens VALUES ('trace-mcp', 'gemini-3.7-flash', 1000, 300, 50, 1300)")
    conn.execute("INSERT INTO trace_tokens VALUES ('trace-retry', 'gemini-3.7-flash', 2000, 500, 100, 2500)")

    ranks = dict(
        conn.execute(
            "WITH "
            + _bq_to_sqlite(pgr_cte).rstrip().rstrip(",")
            + " SELECT record_id, trace_join_rank FROM partner_gateway_requests"
        ).fetchall()
    )
    assert ranks == {"r1": None, "r2": 1, "r3": None, "r4": 1, "r5": 2}

    billed = conn.execute(
        "WITH "
        + _bq_to_sqlite(pgr_cte)
        + _bq_to_sqlite(ci_cte).rstrip().rstrip(",")
        + " SELECT proxy_name, status_code, input_tokens, output_tokens, thinking_tokens, total_tokens"
        + " FROM contract_interactions ORDER BY total_e2e_latency_ms"
    ).fetchall()
    assert billed == [
        ("partner-agents", 429, 0, 0, 0, 0),
        ("partner-mcp", 200, 0, 0, 0, 0),
        ("partner-agents", 200, 1000, 250, 50, 1300),
        ("partner-agents", 200, 2000, 400, 100, 2500),
        ("partner-agents", 200, 0, 0, 0, 0),
    ]


def test_partner_chargeback_tokens_are_int64():
    sql = _sql_without_comments("vw_partner_apigee_chargeback.sql.tpl")
    for key in ("input", "output", "thinking", "total"):
        assert f"CAST(SAFE_CAST(a.jsonPayload.gen_ai_usage_{key}_tokens AS FLOAT64) AS INT64)" in sql, key
    assert "CAST(ROUND(latency_ms) AS INT64) AS total_e2e_latency_ms" in sql


def test_partner_chargeback_attribution_tiers():
    sql = _sql_without_comments("vw_partner_apigee_chargeback.sql.tpl")
    order = ["THEN 'legacy'", "THEN 'principal_table'", "ELSE 'unattributed'"]
    positions = [sql.index(o) for o in order]
    assert positions == sorted(positions)
    assert "COALESCE(pt.team, 'unattributed') AS billed_team" in sql
    assert "pt.team IS NOT NULL AS verified" in sql
    # Contract rows keep vw_usage_normalized's attribution as is.
    contract = sql[sql.index("contract_interactions AS") : sql.index("apigee_app_teams AS")]
    for col in ("billed_team,", "verified,", "attribution,"):
        assert f"    {col}" in contract, col


def test_partner_chargeback_template_renders(tmp_path):
    rendered = _render(tmp_path, "vw_partner_apigee_chargeback.sql.tpl", '{dataset_id = "ds"}')
    for table in ("vw_usage_normalized", "vw_principal_teams", "esmeralda_apigee_interactions"):
        assert f"`ds.{table}`" in rendered, table


def test_dev_attribution_rows_come_from_project_outputs():
    hcl = _read(REPO_ROOT / "infrastructure/live/dev/layer-4-governance/terragrunt.hcl")
    block = hcl[hcl.index("principal_teams = [") : hcl.index("]", hcl.index("principal_teams = ["))]
    # No literal project ids: every principal is a layer-1 output.
    principals = re.findall(r"principal = ([^,]+),", block)
    assert principals and all(p.startswith("dependency.projects.outputs.") for p in principals)


def _tf_binary() -> str | None:
    if os.environ.get("TF_BIN") and shutil.which(os.environ["TF_BIN"]):
        return shutil.which(os.environ["TF_BIN"])
    user_tf = pathlib.Path.home() / ".terraform/bin/terraform"
    for candidate in (os.fspath(user_tf), "terraform", "tofu"):
        if shutil.which(candidate):
            return shutil.which(candidate)
    return None


def test_usage_events_template_renders_one_branch_per_landing_table(tmp_path):
    tf = _tf_binary()
    if tf is None:
        pytest.skip("terraform not available")
    expr = (
        f'templatefile("{SQL_DIR / "usage_events.sql.tpl"}", '
        '{usage_dataset_id = "esmeralda_usage_dev", landing_tables = ["table_a", "table_b", "table_c"]})'
    )
    res = subprocess.run([tf, f"-chdir={tmp_path}", "console"], input=expr, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    rendered = res.stdout
    assert rendered.count("UNION ALL") == 2
    for t in ("table_a", "table_b", "table_c"):
        assert f"`esmeralda_usage_dev.{t}`" in rendered
    assert "%{" not in rendered and "${" not in rendered


def _render(tmp_path, template: str, variables: str) -> str:
    tf = _tf_binary()
    if tf is None:
        pytest.skip("terraform not available")
    expr = f'templatefile("{SQL_DIR / template}", {variables})'
    res = subprocess.run([tf, f"-chdir={tmp_path}", "console"], input=expr, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert "%{" not in res.stdout and "${" not in res.stdout
    return res.stdout


def test_envoy_stdout_lands_in_usage_events_with_typed_fields(tmp_path):
    tf = _tf_binary()
    if tf is None:
        pytest.skip("terraform not available")
    variables = _read(GOVERNANCE / "variables.tf")
    landing_tables = re.search(r'^variable\s+"usage_landing_tables"\s*\{.*?^\}', variables, re.MULTILINE | re.DOTALL)
    assert landing_tables is not None
    (tmp_path / "main.tf").write_text(_read(SINKS_DIR / "usage_schema.tf") + "\n" + landing_tables[0])
    expression = "jsonencode({tables = var.usage_landing_tables, schema = local.usage_landing_schema})"
    result = subprocess.run(
        [tf, f"-chdir={tmp_path}", "console"], input=expression, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    landing = json.loads(json.loads(result.stdout))
    assert "run_googleapis_com_stdout" in landing["tables"]

    root = _read(GOVERNANCE / "main.tf")
    assert re.search(r"\busage_landing_tables\s*=\s*var\.usage_landing_tables\b", root)
    assert re.search(r"\busage_landing_tables\s*=\s*module\.telemetry_sinks\.usage_landing_table_ids\b", root)
    outputs = _read(SINKS_DIR / "outputs.tf")
    assert re.search(
        r"\[\s*for\s+t\s+in\s+var\.usage_landing_tables\s*:\s*"
        r"google_bigquery_table\.usage_landing\s*\[\s*t\s*\]\.table_id\s*\]",
        outputs,
    )
    assert re.search(r"\bfor_each\s*=\s*toset\(\s*var\.usage_landing_tables\s*\)", _read(SINKS_DIR / "main.tf"))
    assert re.search(r"\blanding_tables\s*=\s*var\.usage_landing_tables\b", _read(FINOPS_TF))

    rendered = _render(
        tmp_path,
        "usage_events.sql.tpl",
        '{usage_dataset_id = "usage", landing_tables = ["run_googleapis_com_stdout"]}',
    )
    assert "FROM `usage.run_googleapis_com_stdout`" in rendered
    fields = {field["name"]: field for field in landing["schema"]}
    assert fields["timestamp"]["type"] == "TIMESTAMP"
    assert fields["severity"]["type"] == "STRING"
    for path, field_type, projection in (
        ("schema", "STRING", "jsonPayload.schema AS schema"),
        ("schema_version", "FLOAT", "SAFE_CAST(jsonPayload.schema_version AS INT64) AS schema_version"),
        ("event", "STRING", "jsonPayload.event AS event"),
        ("source", "STRING", "jsonPayload.source AS source"),
        (
            "trace_id",
            "STRING",
            "COALESCE(jsonPayload.trace_id, REGEXP_EXTRACT(trace, r'/traces/([0-9a-fA-F]+)$')) AS trace_id",
        ),
        ("error_type", "STRING", "jsonPayload.error_type AS error_type"),
        ("caller.principal", "STRING", "jsonPayload.caller.principal AS caller_principal"),
        ("caller.verified", "BOOLEAN", "COALESCE(jsonPayload.caller.verified, FALSE) AS caller_verified"),
        ("workload.name", "STRING", "jsonPayload.workload.name AS workload_name"),
        ("gateway.product", "STRING", "jsonPayload.gateway.product AS gateway_product"),
        ("http.request_method", "STRING", "jsonPayload.http.request_method AS http_method"),
        (
            "http.response_status_code",
            "FLOAT",
            "SAFE_CAST(jsonPayload.http.response_status_code AS INT64) AS http_status_code",
        ),
        ("http.route", "STRING", "jsonPayload.http.route AS http_route"),
        ("status", "STRING", "jsonPayload.status AS status"),
        ("latency_ms", "FLOAT", "jsonPayload.latency_ms AS latency_ms"),
    ):
        field = fields["jsonPayload"]
        for part in path.split("."):
            field = next(child for child in field["fields"] if child["name"] == part)
        assert field["type"] == field_type, path
        assert projection in rendered, path


def test_normalized_template_renders_project_numbers(tmp_path):
    rendered = _render(
        tmp_path,
        "vw_usage_normalized.sql.tpl",
        '{dataset_id = "ds", project_numbers = {"111" = "example-a", "222" = "example-b"}}',
    )
    assert 'STRUCT("111" AS project_number, "example-a" AS project_id),' in rendered
    assert 'STRUCT("222" AS project_number, "example-b" AS project_id)\n' in rendered
    empty = _render(tmp_path, "vw_usage_normalized.sql.tpl", '{dataset_id = "ds", project_numbers = {}}')
    assert "LIMIT 0" in empty and "UNNEST" not in empty


def test_principal_teams_template_renders_terraform_rows(tmp_path):
    rendered = _render(
        tmp_path,
        "vw_principal_teams.sql.tpl",
        '{dataset_id = "ds", rows = [{principal = "example-a", principal_type = "gcp_project", team = "cx", source = "terraform"}]}',
    )
    assert "FROM `ds.principal_teams`" in rendered
    assert 'SELECT "example-a", "gcp_project", "cx", "terraform"' in rendered
    assert rendered.count("UNION ALL") == 1


# ------------------------------------------------------------------------------
# Metrics, alerts, dashboards, SLOs
# ------------------------------------------------------------------------------


def test_no_regex_or_stdout_only_finops_metric_remains():
    alerts = _module_tf(ALERTS_DIR)
    metrics = _blocks(alerts, "resource", "google_logging_metric")
    # The pre-contract metrics keyed on stdout events are gone.
    assert "genai/" not in alerts
    for legacy in ("genai_token_consumption", "mcp_tool_execution", "reasoning_engine_stdout"):
        assert legacy not in alerts, legacy
    usage_metrics = {n: b for n, b in metrics.items() if n.startswith("usage_")}
    assert set(usage_metrics) == {"usage_tokens", "usage_tool_calls", "usage_unattributed_records",
                                  "usage_unattributed_guarded_records"}
    assert f'usage_record_filter   = "{USAGE_FILTER}"' in alerts
    for name, body in usage_metrics.items():
        filter_line = next(line for line in body.splitlines() if line.strip().startswith("filter"))
        assert "local.usage_record_filter" in filter_line, name
        assert "=~" not in body and "textPayload" not in body and "logName" not in body, name
    # Only security (audit log) and ops (Envoy) metrics remain besides the usage ones.
    assert set(metrics) - set(usage_metrics) == {
        "gateway_token_fetch_failures",
        "iam_privilege_changes",
        "secret_access_operations",
        "reasoning_engine_deployments",
    }


def test_token_metrics_cover_team_agent_model_and_tools_by_status():
    alerts = _module_tf(ALERTS_DIR)
    for key in ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens"):
        assert f"    {key} = {{" in alerts, key
    for label in ("caller_team", "verified", "workload", "workload_team", "model"):
        assert re.search(rf"^\s+{label}\s+= \"EXTRACT\(", alerts, re.M), label
    tools = _blocks(alerts, "resource", "google_logging_metric")["usage_tool_calls"]
    assert 'jsonPayload.event=\\"tool.call\\"' in tools
    for label in ('"tool"', '"server"', '"status"'):
        assert label in tools


def test_alerts_run_on_usage_metrics():
    alerts = _module_tf(ALERTS_DIR)
    policies = _blocks(alerts, "resource", "google_monitoring_alert_policy")
    runaway = policies["runaway_loop_token_cap"]
    assert 'local.usage_promql["rate|input_tokens_bucket|5m"]' in runaway
    assert 'local.usage_promql["increase|input_tokens_sum|5m"]' in policies["token_anomaly_spike"]
    unattributed = policies["unattributed_usage"]
    assert 'local.usage_promql["increase|unattributed_guarded_records|5m"]' in unattributed
    assert ") > 0" in unattributed
    # Usage metrics span several monitored resource types: no metric-filter (single-resource) conditions.
    for name in ("runaway_loop_token_cap", "token_anomaly_spike", "unattributed_usage"):
        assert "condition_prometheus_query_language" in policies[name] and "condition_threshold" not in policies[name], name
    # Usage metrics live on several monitored resource types and Cloud Monitoring PromQL needs one exact
    # monitored_resource per selector: queries use the per-type unions, never a bare selector.
    assert 'monitored_resource=\\"%s\\"}[%s])' in alerts
    assert "for t in var.usage_metric_resource_types" in alerts
    terms = set(re.findall(r'"((?:increase|rate)\|\w+\|\w+)",?', alerts))
    for path in (ALERTS_DIR / "main.tf", ALERTS_DIR / "dashboards.tf"):
        for line in _read(path).splitlines():
            if "query" in line.lower():
                assert "logging_googleapis_com:user_usage_" not in line, line
                for used in re.findall(r'usage_promql(?:_json)?\["([^"]+)"\]', line):
                    assert used in terms, used
    unattributed_metric = _blocks(alerts, "resource", "google_logging_metric")["usage_unattributed_records"]
    assert "NOT jsonPayload.caller.verified=true" in unattributed_metric
    # Security alerting is kept.
    assert "privilege_escalation_alert" in policies


def test_dashboards_are_valid_json_and_read_usage_metrics():
    text = _read(ALERTS_DIR / "dashboards.tf")
    bodies = re.findall(r"dashboard_json = <<EOF\n(.*?)\nEOF", text, re.S)
    assert len(bodies) == 2
    for body in bodies:
        json.loads(re.sub(r'\$\{local\.usage_promql_json\["[^"]+"\]\}', "q", body.replace("${var.environment}", "dev")))
    assert "timeSeriesQueryLanguage" not in text  # no MQL on removed metrics
    assert 'usage_promql_json["increase|input_tokens_sum|1m"]' in bodies[1]
    assert 'usage_promql_json["increase|tool_calls|1m"]' in bodies[1]
    assert "gen_ai.invoke_agent.duration_bucket" in bodies[0]  # native ADK OTel ops tiles


def test_slos_target_real_services():
    slo = "\n".join(line.split("#", 1)[0] for line in _read(ALERTS_DIR / "slo.tf").splitlines())
    # The orchestrator runs on Agent Engine: no CLOUD_RUN basic service pointing at it.
    assert "CLOUD_RUN" not in slo and "basic_service" not in slo
    assert "support-assistant" not in slo
    services = _blocks(slo, "resource", "google_monitoring_custom_service")
    assert set(services) == {"mcp", "agents", "entrypoint"}
    slos = _blocks(slo, "resource", "google_monitoring_slo")
    assert set(slos) == {"mcp_availability", "mcp_latency", "agent_availability", "agent_latency", "entrypoint_availability"}
    assert "run.googleapis.com/request_latencies" in slos["mcp_latency"]
    assert "aiplatform.googleapis.com/reasoning_engine/request_latencies" in slos["agent_latency"]


def _env_monitoring_config(env: str) -> str:
    text = _read(REPO_ROOT / f"infrastructure/live/{env}/env.yaml")
    block = text[text.index("monitoring_config = {") :]
    return block[: block.index("\n  }\n")]


def _labeled_block(text: str, kind: str, name: str) -> str:
    """Body of a one-label block such as `variable "<name>" { ... }` or `module "<name>" { ... }` ("" if absent)."""
    header = f'\n{kind} "{name}" {{'
    if header not in text:
        return ""
    start = text.index(header) + 1
    return text[start : text.index("\n}\n", start)]


def _object_attrs(variables_tf: str, name: str) -> dict[str, str]:
    """{attribute: optional(...) default} of an object-typed variable."""
    block = _labeled_block(variables_tf, "variable", name)
    return dict(re.findall(r"^\s+(\w+)\s+= optional\([^,]+, (.+)\)$", block, re.M))


def test_monitoring_config_wiring():
    # Issue #150: every env.yaml monitoring_config key is used. A key missing from the Terraform object
    # type is silently dropped on conversion, so every key must be declared and then read somewhere.
    root_attrs = _object_attrs(_read(GOVERNANCE / "variables.tf"), "monitoring_config")
    alerts_attrs = _object_attrs(_read(ALERTS_DIR / "variables.tf"), "monitoring_config")
    root_main = _read(GOVERNANCE / "main.tf")
    alerts = _module_tf(ALERTS_DIR)
    for env in ("dev", "prd"):
        keys = set(re.findall(r"^    (\w+)\s+=", _env_monitoring_config(env), re.M))
        assert keys, env
        assert keys <= set(root_attrs), f"{env}: monitoring_config keys dropped by layer 4: {keys - set(root_attrs)}"
        for key in keys:
            used = f"var.monitoring_config.{key}" in alerts if key in alerts_attrs else f"var.monitoring_config.{key}" in root_main
            assert used, f"{env}: monitoring_config.{key} is declared but never used"

    # The alert submodule takes the whole object, with the same defaults as the root (and as the values
    # that were hard-coded before), so an env.yaml without a key keeps today's alerts.
    module_block = _labeled_block(root_main, "module", "alert_policies")
    assert re.search(r"^\s+monitoring_config\s+= var\.monitoring_config$", module_block, re.M)
    assert "gateway_error_rate_threshold_pct" not in alerts + root_main
    defaults = {
        "notification_channels": "[]",
        "token_anomaly_threshold_5m": "500000",
        "p95_latency_threshold_ms": "10000",
        "error_rate_threshold_pct": "2.0",
        "enable_tco_volume_alerts": "true",
        "enable_reasoning_engine_alerts": "true",
    }
    for key, default in defaults.items():
        assert alerts_attrs.get(key) == default, key
        assert root_attrs.get(key) == default, key

    # Each key drives its alert (no hard-coded threshold left).
    policies = _blocks(alerts, "resource", "google_monitoring_alert_policy")
    assert "threshold_value = var.monitoring_config.p95_latency_threshold_ms" in policies["p95_latency"]
    assert "threshold_value = 10000" not in alerts
    assert "> ${var.monitoring_config.token_anomaly_threshold_5m}" in policies["token_anomaly_spike"]
    assert "token_anomaly_threshold = 500000" not in alerts
    assert "threshold_value         = var.monitoring_config.error_rate_threshold_pct / 100" in policies["gateway_5xx_ratio"]
    assert "count        = var.monitoring_config.enable_tco_volume_alerts ? 1 : 0" in policies["token_anomaly_spike"]
    assert "count        = var.monitoring_config.enable_reasoning_engine_alerts ? 1 : 0" in policies["reasoning_engine_quota"]
    # Optional now, but the deployed policies are kept (moved to [0], never destroyed and re-created).
    for name in ("reasoning_engine_quota", "token_anomaly_spike"):
        assert f"from = google_monitoring_alert_policy.{name}\n  to   = google_monitoring_alert_policy.{name}[0]" in alerts, name
    assert re.search(r"email_channel_names = concat\(.*var\.monitoring_config\.notification_channels\)", alerts)
    # The extra channels reach the layer-5 alerts too (alert_notification_channels output).
    assert "value       = local.alert_channel_names" in _read(ALERTS_DIR / "outputs.tf")
    # The p95 alert title keeps reading "(>10s)" with the default threshold.
    assert 'High P95 Latency (>${local.p95_latency_seconds}s)' in policies["p95_latency"]

    # notification_channels holds existing channels (numeric IDs), never placeholders: an unknown
    # channel fails the apply of every alert.
    for env in ("dev", "prd"):
        m = re.search(r"^\s+notification_channels = \[(.*?)\]", _env_monitoring_config(env), re.M | re.S)
        assert m, env
        for channel in re.findall(r'"([^"]*)"', m.group(1)):
            assert re.fullmatch(r"projects/[^/]+/notificationChannels/\d+", channel), f"{env}: {channel}"


def test_entrypoint_slo_defined():
    # Issue #150: platform availability from the entry point load balancer.
    slo = "\n".join(line.split("#", 1)[0] for line in _read(ALERTS_DIR / "slo.tf").splitlines())
    services = _blocks(slo, "resource", "google_monitoring_custom_service")
    assert "entrypoint" in services, "no custom service for the entry point load balancer"
    assert 'service_id   = "esmeralda-entrypoint-${var.environment}"' in services["entrypoint"]
    slos = _blocks(slo, "resource", "google_monitoring_slo")
    assert "entrypoint_availability" in slos, "no entry point availability SLO"
    entrypoint_slo = slos["entrypoint_availability"]
    assert "service      = google_monitoring_custom_service.entrypoint.service_id" in entrypoint_slo
    assert "goal                = var.slo_config.entrypoint_availability_goal" in entrypoint_slo
    assert "rolling_period_days = 30" in entrypoint_slo
    for path in (GOVERNANCE / "variables.tf", ALERTS_DIR / "variables.tf"):
        assert _object_attrs(_read(path), "slo_config").get("entrypoint_availability_goal") == "0.999", path

    # The entry point is a regional internal Application Load Balancer (INTERNAL_MANAGED): its metrics
    # are https/internal/* on internal_http_lb_rule, and the SLI is scoped to its forwarding rule.
    entrypoint = _read(REPO_ROOT / "infrastructure/modules/5-workloads/entrypoint/main.tf")
    rule = _blocks(entrypoint, "resource", "google_compute_forwarding_rule")["entrypoint"]
    assert 'load_balancing_scheme = "INTERNAL_MANAGED"' in rule
    rule_name = re.search(r'^\s+name\s+= "([^"]+)"', rule, re.M).group(1)
    requests = slo[slo.index("entrypoint_requests = join(") :]
    requests = requests[: requests.index("])")]
    assert '\\"internal_http_lb_rule\\"' in requests
    assert '\\"loadbalancing.googleapis.com/https/internal/request_count\\"' in requests
    assert f'resource.labels.forwarding_rule_name = \\"{rule_name}\\"' in requests

    # response_code_class on load balancer metrics is an INT64 (500), unlike Cloud Run's "5xx" string:
    # a "5xx" filter would match nothing and report 100% availability.
    good_total = entrypoint_slo[entrypoint_slo.index("good_total_ratio") :]
    assert "bad_service_filter   = \"${local.entrypoint_requests} AND metric.labels.response_code_class = 500\"" in good_total
    assert "5xx" not in good_total
    assert "total_service_filter = local.entrypoint_requests" in good_total
