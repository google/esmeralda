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

"""Offline contract tests for Cost per Resolved Issue (layer-4 BQ schema/views + layer-5 scion-outcomes)."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess

import pytest

from esmeralda.ops import factory_outcomes as fo

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
GOVERNANCE = REPO_ROOT / "infrastructure/modules/4-governance"
FINOPS_DIR = GOVERNANCE / "modules/4_finops_analytics"
COST_PER_ISSUE_TF = FINOPS_DIR / "factory_cost_per_issue.tf"
SQL_DIR = GOVERNANCE / "sql"
VIEW_SQL = "vw_factory_cost_per_issue.sql.tpl"
MONTHLY_SQL = "vw_factory_cost_per_issue_monthly.sql.tpl"
HOURLY_SQL = "vw_factory_hourly_cost.sql.tpl"
OUTCOMES_MODULE = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-outcomes"
LIVE = REPO_ROOT / "infrastructure/live"
OUTCOMES_UNIT = "layer-5-workloads/factories/scion-outcomes/terragrunt.hcl"
ENVS = ("dev", "prd")


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _blocks(text: str, kind: str, rtype: str) -> dict[str, str]:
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


def _hcl_resources(text: str) -> dict[tuple[str, str], str]:
    clean = _strip_comments(text)
    found: dict[tuple[str, str], str] = {}
    for match in re.finditer(r'resource\s+"([^"]+)"\s+"([^"]+)"\s*\{', clean):
        depth, i = 1, match.end()
        while depth and i < len(clean):
            depth += {"{": 1, "}": -1}.get(clean[i], 0)
            i += 1
        found[(match.group(1), match.group(2))] = clean[match.end() : i - 1]
    return found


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


# ── layer 4: table schema & views ─────────────────────────────────────────────────────────────


def test_factory_issue_outcomes_table_schema_and_partitioning() -> None:
    tables = _blocks(_read(COST_PER_ISSUE_TF), "resource", "google_bigquery_table")
    tbl = tables["factory_issue_outcomes"]
    assert 'table_id            = "factory_issue_outcomes"' in tbl
    assert 'type  = "DAY"' in tbl and 'field = "synced_at"' in tbl
    assert 'clustering = ["repo", "team", "resolved"]' in tbl
    for col, col_type, mode in (
        ("repo", "STRING", "REQUIRED"),
        ("issue_number", "INT64", "REQUIRED"),
        ("issue_title", "STRING", "NULLABLE"),
        ("issue_state", "STRING", "REQUIRED"),
        ("fork_pr_numbers", "INT64", "REPEATED"),
        ("upstream_pr_numbers", "INT64", "REPEATED"),
        ("resolved", "BOOL", "REQUIRED"),
        ("resolved_at", "TIMESTAMP", "NULLABLE"),
        ("attempts", "INT64", "REQUIRED"),
        ("synced_at", "TIMESTAMP", "REQUIRED"),
        ("team", "STRING", "NULLABLE"),
        ("source", "STRING", "REQUIRED"),
    ):
        assert f'name = "{col}", type = "{col_type}", mode = "{mode}"' in tbl, (col, col_type, mode)


def test_vw_factory_cost_per_issue_wiring_and_pricing_parity() -> None:
    tables = _blocks(_read(COST_PER_ISSUE_TF), "resource", "google_bigquery_table")
    view = tables["vw_factory_cost_per_issue"]
    assert 'table_id    = "vw_factory_cost_per_issue"' in view
    assert f"sql/{VIEW_SQL}" in view
    assert re.search(r'description\s*=\s*"\[START HERE - FinOps\][^"]+"', view)
    for dep in (
        "google_bigquery_table.usage_events",
        "google_bigquery_table.vw_principal_teams",
        "google_bigquery_job.factory_agent_owners_table",
        "google_bigquery_table.factory_issue_outcomes",
    ):
        assert dep in view, dep

    sql = _sql_without_comments(VIEW_SQL)
    for ref in (
        "`${dataset_id}.usage_events`",
        "`${dataset_id}.factory_agent_owners`",
        "`${dataset_id}.vw_principal_teams`",
        "`${dataset_id}.factory_issue_outcomes`",
    ):
        assert ref in sql, ref

    # Exact pricing parity with vw_factory_hourly_cost.
    hourly_rates = re.findall(r"/ 1000000\.0\) \* ([0-9.]+)", _sql_without_comments(HOURLY_SQL))
    issue_rates = re.findall(r"/ 1000000\.0\) \* ([0-9.]+)", sql)
    assert issue_rates == hourly_rates == ["0.075", "0.01875", "0.30", "0.30"]

    final = sql[sql.rindex("\nSELECT") :]
    for col in (
        "billing_month",
        "repo",
        "issue_number",
        "issue_title",
        "issue_state",
        "billing_team",
        "owner_team",
        "owner_teams",
        "resolved",
        "resolved_at",
        "fork_pr_numbers",
        "upstream_pr_numbers",
        "attempt_count",
        "total_llm_calls",
        "cached_input_tokens",
        "total_tokens",
        "cache_hit_ratio_pct",
        "total_est_cost_usd",
        "cost_per_resolved_issue_usd",
        "lead_cost_usd",
        "builder_cost_usd",
        "reviewer_cost_usd",
        "other_cost_usd",
    ):
        assert re.search(rf"\b{col}\b", final), col


def test_vw_factory_cost_per_issue_monthly_has_median_and_p90() -> None:
    tables = _blocks(_read(COST_PER_ISSUE_TF), "resource", "google_bigquery_table")
    monthly = tables["vw_factory_cost_per_issue_monthly"]
    assert 'table_id    = "vw_factory_cost_per_issue_monthly"' in monthly
    assert f"sql/{MONTHLY_SQL}" in monthly
    assert "google_bigquery_table.vw_factory_cost_per_issue" in monthly

    sql = _sql_without_comments(MONTHLY_SQL)
    assert "`${dataset_id}.vw_factory_cost_per_issue`" in sql
    assert "GROUP BY billing_month, billing_team, owner_team" in sql
    assert "APPROX_QUANTILES(total_est_cost_usd, 100)[SAFE_OFFSET(50)]" in sql
    assert "APPROX_QUANTILES(total_est_cost_usd, 100)[SAFE_OFFSET(90)]" in sql
    assert "APPROX_QUANTILES(IF(resolved, total_est_cost_usd, NULL), 100)[SAFE_OFFSET(50)]" in sql
    assert "APPROX_QUANTILES(IF(resolved, total_est_cost_usd, NULL), 100)[SAFE_OFFSET(90)]" in sql
    assert "effective_cost_per_resolved_issue_usd" in sql


def test_sql_templates_render_cleanly(tmp_path: pathlib.Path) -> None:
    r1 = _render(tmp_path, VIEW_SQL, '{dataset_id = "esmeralda_telemetry_logs_dev"}')
    assert "`esmeralda_telemetry_logs_dev.usage_events`" in r1
    assert "`esmeralda_telemetry_logs_dev.factory_issue_outcomes`" in r1
    r2 = _render(tmp_path, MONTHLY_SQL, '{dataset_id = "esmeralda_telemetry_logs_dev"}')
    assert "`esmeralda_telemetry_logs_dev.vw_factory_cost_per_issue`" in r2


def test_layer4_outputs_expose_table_and_views() -> None:
    for path in (FINOPS_DIR / "outputs.tf", GOVERNANCE / "outputs.tf"):
        text = _read(path)
        for name in (
            "factory_issue_outcomes_table_id",
            "factory_cost_per_issue_view_id",
            "factory_cost_per_issue_monthly_view_id",
        ):
            assert f'output "{name}"' in text, (path, name)


# ── layer 5: scion-outcomes unit, env parity & least-privilege IAM ────────────────────────────


@pytest.mark.parametrize("env", ENVS)
def test_outcomes_unit_is_gated_and_excluded_when_disabled(env: str) -> None:
    code = _strip_comments(_read(LIVE / env / OUTCOMES_UNIT))
    assert 'contains(try(local.env_vars.locals.integrations.enabled, []), "scion")' in code
    assert "try(local.outcomes.enabled, false)" in code
    assert "exclude {" in code and "!local.enabled" in code and '"all"' in code
    for literal in ("esm-dev-", "esm-prd-", "sa-factory-outcomes-"):
        assert literal not in code, f"{env}: literal {literal!r}"


def test_outcomes_unit_is_identical_in_dev_and_prd() -> None:
    dev = _read(LIVE / "dev" / OUTCOMES_UNIT).splitlines()[1:]
    prd = _read(LIVE / "prd" / OUTCOMES_UNIT).splitlines()[1:]
    assert dev == prd


def test_outcomes_toggle_is_disabled_with_key_parity_in_dev_and_prd() -> None:
    blocks: dict[str, str] = {}
    for env in ENVS:
        text = _strip_comments(_read(LIVE / env / "env.yaml"))
        chunk = text[text.index("outcomes = {") :]
        chunk = chunk[: chunk.index("}")]
        blocks[env] = chunk
        assert re.search(r"\benabled\s*=\s*false\b", chunk), f"{env}: outcomes must default to enabled = false"
        assert re.search(r'\bschedule\s*=\s*"0 7 \* \* \*"', chunk), f"{env}: unexpected default schedule"
    dev_keys = set(re.findall(r"^\s*([a-z0-9_]+)\s*=", blocks["dev"], re.M))
    prd_keys = set(re.findall(r"^\s*([a-z0-9_]+)\s*=", blocks["prd"], re.M))
    assert dev_keys == prd_keys and {"enabled", "schedule", "repo", "fork_repo"} <= dev_keys
    from esmeralda.ops import infra

    for env in ENVS:
        assert infra.unit_enabled(REPO_ROOT, env, "layer-5-workloads/factories/scion-outcomes") is False, env


def test_outcomes_module_iam_is_least_privilege_and_digest_pinned() -> None:
    code = "\n".join(_read(p) for p in sorted(OUTCOMES_MODULE.glob("*.tf")))
    clean = _strip_comments(code)
    roles = set(re.findall(r'"(roles/[A-Za-z.]+)"', clean))
    assert roles == {
        "roles/artifactregistry.reader",
        "roles/bigquery.jobUser",
        "roles/bigquery.dataEditor",
        "roles/bigquery.dataViewer",
        "roles/run.invoker",
    }, roles
    for forbidden in (
        "bigquery.admin",
        "serviceAccountTokenCreator",
        "iap.httpsResourceAccessor",
        "google_service_account_key",
        "aiplatform.user",
        "roles/owner",
        "roles/editor",
        "allUsers",
        "allAuthenticatedUsers",
    ):
        assert forbidden not in clean, forbidden

    resources = _hcl_resources(code)
    # dataEditor is dataset-scoped to governance_dataset_id ONLY (never project-wide, never usage_dataset_id).
    gov_editor = resources[("google_bigquery_dataset_iam_member", "governance_editor")]
    assert "dataset_id = var.governance_dataset_id" in gov_editor
    assert 'role       = "roles/bigquery.dataEditor"' in gov_editor
    usage_viewer = resources[("google_bigquery_dataset_iam_member", "usage_viewer")]
    assert "dataset_id = var.usage_dataset_id" in usage_viewer
    assert 'role       = "roles/bigquery.dataViewer"' in usage_viewer
    # Job runs digest-pinned CLI image in scheduled mode.
    job = resources[("google_cloud_run_v2_job", "outcomes")]
    assert "image = local.image_by_digest" in job
    assert 'args  = ["factory", "outcomes", "--scheduled"]' in job
    assert f'"{fo.REPO_VAR}"' in job
    # Alert policy watches the Python failure marker.
    alerts = _read(OUTCOMES_MODULE / "alerts.tf")
    assert f'marker_failed  = "{fo.MARKER_FAILED}"' in alerts
    assert "notification_channels = var.notification_channels" in alerts
