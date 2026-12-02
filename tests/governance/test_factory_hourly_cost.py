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

"""Offline contract tests for the agent factory hourly cost view and hourly budget check (layer 4)."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
GOVERNANCE = REPO_ROOT / "infrastructure/modules/4-governance"
FINOPS_DIR = GOVERNANCE / "modules/4_finops_analytics"
FACTORY_TF = FINOPS_DIR / "factory_cost.tf"
ALERTS_DIR = GOVERNANCE / "modules/3_alert_policies"
SQL_DIR = GOVERNANCE / "sql"
VIEW_SQL = "vw_factory_hourly_cost.sql.tpl"
SPEND_SQL = "factory_hourly_spend.sql.tpl"
IAP_EGRESS_OWNERS = REPO_ROOT / "infrastructure/modules/5-workloads/iap-egress/factory_owners.tf"
MARKER = "ESMERALDA_FACTORY_BUDGET_EXCEEDED"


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


def _sql_without_comments(name: str) -> str:
    return "\n".join(line.split("--", 1)[0] for line in _read(SQL_DIR / name).splitlines())


def _tf_binary() -> str | None:
    if os.environ.get("TF_BIN") and shutil.which(os.environ["TF_BIN"]):
        return shutil.which(os.environ["TF_BIN"])
    user_tf = pathlib.Path.home() / ".terraform/bin/terraform"
    for candidate in (os.fspath(user_tf), "terraform", "tofu"):
        if shutil.which(candidate):
            return shutil.which(candidate)
    return None


def _render(tmp_path: pathlib.Path, template: str, variables: str) -> str:
    tf = _tf_binary()
    if tf is None:
        pytest.skip("terraform not available")
    expr = f'templatefile("{SQL_DIR / template}", {variables})'
    res = subprocess.run([tf, f"-chdir={tmp_path}", "console"], input=expr, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert "%{" not in res.stdout and "${" not in res.stdout
    return res.stdout


# ------------------------------------------------------------------------------
# View
# ------------------------------------------------------------------------------


def test_view_is_built_on_billable_units_and_the_owners_table():
    view = _blocks(_read(FACTORY_TF), "resource", "google_bigquery_table")["vw_factory_hourly_cost"]
    assert 'table_id    = "vw_factory_hourly_cost"' in view
    assert f"sql/{VIEW_SQL}" in view
    assert re.search(r'description\s*=\s*"\[START HERE - FinOps\][^"]+"', view)
    assert "google_bigquery_table.vw_usage_billable" in view
    assert "google_bigquery_job.factory_agent_owners_table" in view
    sql = _sql_without_comments(VIEW_SQL)
    assert "`${dataset_id}.vw_usage_billable`" in sql
    assert "`${dataset_id}.factory_agent_owners`" in sql
    # Never the raw usage tables: attribution and token tiering come from vw_usage_billable.
    for raw in ("usage_events", "vw_usage_normalized", "principal_teams", "reasoning_engine_stdout"):
        assert raw not in sql, raw


def test_view_columns_and_grouping():
    sql = _sql_without_comments(VIEW_SQL)
    final = sql[sql.rindex("\nSELECT") :]
    for col in (
        "hour", "billed_team", "agent_id", "owner_team", "owner_cost_center", "model", "llm_calls", "billable_units",
        "input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens", "total_tokens", "est_cost_usd",
        "verified", "attribution", "caller_principal",
    ):
        assert re.search(rf"\b{col}\b", final), col
    assert "TIMESTAMP_TRUNC(b.timestamp, HOUR) AS hour" in sql
    assert ("GROUP BY hour, billed_team, agent_id, owner_team, owner_cost_center, model, verified, attribution, "
            "caller_principal") in sql


def test_view_keeps_unattributed_units():
    sql = _sql_without_comments(VIEW_SQL)
    # The owners join is a LEFT JOIN and nothing filters on who pays: unattributed units stay visible.
    assert "LEFT JOIN owners AS o" in sql
    assert "ON o.agent = b.agent_key" in sql
    where = sql[sql.index("WHERE") : sql.index("\n)", sql.index("WHERE"))]
    assert "billed_team" not in where and "verified" not in where and "attribution" not in where
    assert "o.agent IS NOT NULL" in where


def test_view_cost_matches_the_monthly_chargeback_rates():
    view = _sql_without_comments(VIEW_SQL)
    monthly = _sql_without_comments("vw_monthly_agent_chargeback.sql.tpl")
    rates = re.findall(r"/ 1000000\.0\) \* ([0-9.]+)", monthly)
    # The monthly view lists each rate twice (per component, then in the total).
    assert rates[:4] == rates[4:] == re.findall(r"/ 1000000\.0\) \* ([0-9.]+)", view) == ["0.075", "0.01875", "0.30", "0.30"]
    assert "COALESCE(b.model, 'gemini-3.7-flash') AS model" in view


def test_view_template_renders_with_and_without_the_factory_project(tmp_path):
    rendered = _render(tmp_path, VIEW_SQL, '{dataset_id = "ds", factory_project_id = "example-factory"}')
    assert "`ds.vw_usage_billable`" in rendered and "`ds.factory_agent_owners`" in rendered
    assert 'ENDS_WITH(LOWER(b.caller_principal), "@example-factory.iam.gserviceaccount.com")' in rendered
    off = _render(tmp_path, VIEW_SQL, '{dataset_id = "ds", factory_project_id = ""}')
    assert "ENDS_WITH" not in off and "WHERE o.agent IS NOT NULL\n)" in off


def test_owners_table_ddl_matches_the_iap_egress_loader():
    """Layer 4 creates factory_agent_owners when missing (the view needs it); the iap-egress unit loads it."""
    pattern = r"CREATE TABLE IF NOT EXISTS `\$\{local\.factory_owners_table\}` (\([^)]*\))"
    layer4 = re.search(pattern, _read(FACTORY_TF))
    loader = re.search(pattern, _read(IAP_EGRESS_OWNERS))
    assert layer4 and loader
    assert layer4.group(1) == loader.group(1)
    description = re.compile(r'OPTIONS \(description = \\"([^\\]+)\\"\);')
    assert description.search(_read(FACTORY_TF)).group(1) == description.search(_read(IAP_EGRESS_OWNERS)).group(1)
    job = _blocks(_read(FACTORY_TF), "resource", "google_bigquery_job")["factory_agent_owners_table"]
    assert "random_id.factory_agent_owners_table.hex" in job
    assert "location = var.bigquery_location" in job


# ------------------------------------------------------------------------------
# Hourly budget check
# ------------------------------------------------------------------------------


def test_budget_resources_only_exist_with_a_budget():
    text = _read(FACTORY_TF)
    assert ("factory_budget_enabled = var.factory_hourly_budget.default_usd > 0 || "
            "anytrue([for usd in values(var.factory_hourly_budget.team_usd) : usd > 0])") in text
    gated = {
        "google_bigquery_table": ["factory_hourly_spend"],
        "google_project_service": ["bigquerydatatransfer"],
        "google_service_account": ["factory_spend"],
        "google_project_iam_member": ["factory_spend_job_user"],
        "google_bigquery_table_iam_member": ["factory_spend_writer"],
        "google_project_service_identity": ["bigquerydatatransfer"],
        "google_service_account_iam_member": ["factory_spend_token_creator"],
        "google_bigquery_data_transfer_config": ["factory_hourly_spend"],
    }
    for rtype, names in gated.items():
        blocks = _blocks(text, "resource", rtype)
        for name in names:
            assert "count" in blocks[name] and "local.factory_budget_enabled ? 1 : 0" in blocks[name], (rtype, name)
    viewers = _blocks(text, "resource", "google_bigquery_dataset_iam_member")["factory_spend_viewer"]
    assert "local.factory_budget_enabled ?" in viewers and "toset([])" in viewers
    # Least privilege: read both datasets, write only the spend table.
    assert 'role       = "roles/bigquery.dataViewer"' in viewers
    assert "roles/bigquery.dataEditor" in _blocks(text, "resource", "google_bigquery_table_iam_member")["factory_spend_writer"]
    assert "roles/bigquery.dataEditor" not in viewers


def test_scheduled_query_runs_the_spend_template_hourly_as_its_service_account():
    dts = _blocks(_read(FACTORY_TF), "resource", "google_bigquery_data_transfer_config")["factory_hourly_spend"]
    assert 'data_source_id       = "scheduled_query"' in dts
    assert 'schedule             = "every 1 hours"' in dts
    assert "service_account_name = google_service_account.factory_spend[0].email" in dts
    assert f"sql/{SPEND_SQL}" in dts
    assert "marker         = local.factory_budget_marker" in dts
    assert f'factory_budget_marker  = "{MARKER}"' in _read(FACTORY_TF)
    # Scripts can't have a destination table: the script MERGEs into factory_hourly_spend itself.
    assert "destination_dataset_id" not in dts


def test_spend_script_merges_then_raises_with_the_marker():
    sql = _sql_without_comments(SPEND_SQL)
    assert "DECLARE window_end TIMESTAMP DEFAULT TIMESTAMP_TRUNC(@run_time, HOUR);" in sql
    assert "MERGE `${dataset_id}.factory_hourly_spend` AS t" in sql
    assert "FROM `${dataset_id}.vw_factory_hourly_cost`" in sql
    assert "ON t.hour = s.hour AND t.billed_team = s.billed_team" in sql
    # Only complete hours, the last one checked.
    assert "AND hour < window_end" in sql
    assert "WHERE hour = TIMESTAMP_SUB(window_end, INTERVAL 1 HOUR)" in sql
    assert "s.budget_usd > 0 AND s.est_cost_usd > s.budget_usd" in sql
    assert sql.index("MERGE") < sql.index("RAISE USING MESSAGE")
    assert "'${marker} hour='" in sql
    # Nothing excludes unattributed spend from the check.
    assert "unattributed" not in sql


def test_spend_template_renders_budgets(tmp_path):
    common = 'dataset_id = "ds", lookback_hours = 3, marker = "MARK"'
    rendered = _render(tmp_path, SPEND_SQL, f'{{{common}, default_usd = 0.1, team_usd = {{"team-b" = 2, "team-a" = 0.5}}}}')
    assert 'STRUCT("team-a" AS team, CAST(0.5 AS FLOAT64) AS usd),' in rendered
    assert 'STRUCT("team-b" AS team, CAST(2 AS FLOAT64) AS usd)\n' in rendered
    assert "COALESCE(b.usd, CAST(0.1 AS FLOAT64)) AS budget_usd" in rendered
    assert "INTERVAL 3 HOUR" in rendered and "'MARK hour='" in rendered
    none = _render(tmp_path, SPEND_SQL, f"{{{common}, default_usd = 0.1, team_usd = {{}}}}")
    assert "LIMIT 0" in none and "UNNEST" not in none


def test_budget_alert_matches_the_scheduled_query_failure():
    policy = _blocks(_read(ALERTS_DIR / "factory_budget.tf"), "resource", "google_monitoring_alert_policy")["factory_hourly_budget"]
    assert "count        = var.factory_hourly_budget_enabled ? 1 : 0" in policy
    assert "condition_matched_log" in policy
    assert 'resource.type=\\"bigquery_dts_config\\"' in policy and "severity>=ERROR" in policy
    assert "${var.factory_budget_marker}" in policy
    assert "notification_rate_limit" in policy
    # The governance alert channels (email when ESMERALDA_ALERT_EMAIL is set, plus Pub/Sub).
    assert "notification_channels = local.alert_channel_names" in policy
    variables = _read(ALERTS_DIR / "variables.tf")
    assert f'default     = "{MARKER}"' in variables
    root = _read(GOVERNANCE / "main.tf")
    assert re.search(r"factory_hourly_budget_enabled\s+= module\.finops_analytics\.factory_hourly_budget_enabled\n", root)
    assert re.search(r"factory_budget_marker\s+= module\.finops_analytics\.factory_budget_marker\n", root)


def test_budget_comes_from_env_yaml_monitoring_config():
    variables = _read(GOVERNANCE / "variables.tf")
    assert "factory_hourly_budget_usd      = optional(number, 0)" in variables
    assert "factory_hourly_budget_team_usd = optional(map(number), {})" in variables
    root = _read(GOVERNANCE / "main.tf")
    assert "default_usd = var.monitoring_config.factory_hourly_budget_usd" in root
    assert "team_usd    = var.monitoring_config.factory_hourly_budget_team_usd" in root

    def budget(env: str) -> float:
        text = _read(REPO_ROOT / f"infrastructure/live/{env}/env.yaml")
        block = text[text.index("monitoring_config = {") :]
        block = block[: block.index("\n  }\n")]
        m = re.search(r"^\s+factory_hourly_budget_usd\s+= ([0-9.]+)", block, re.M)
        assert m, env
        assert re.search(r"^\s+factory_hourly_budget_team_usd = \{\}", block, re.M), env
        return float(m.group(1))

    assert budget("prd") == 0  # off in prd
    assert 0 < budget("dev") <= 1  # a small budget in dev
    for env in ("dev", "prd"):
        hcl = _read(REPO_ROOT / f"infrastructure/live/{env}/layer-4-governance/terragrunt.hcl")
        assert 'factory_project_id = try(dependency.projects.outputs.factory_project_id, "")' in hcl, env
