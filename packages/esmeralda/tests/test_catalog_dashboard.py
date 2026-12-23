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

"""Tests for the bounded overview dashboard and table/tree truncation (Slice 2 of #276)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from test_catalog_findings import _make_large_estate

from esmeralda import catalog, cli
from esmeralda.catalog.format import MAX_WIDTH, _display_width, format_dashboard, format_show

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_sample_dashboard_sections_budget_and_width(env: str, monkeypatch, capsys):
    monkeypatch.setenv("NO_COLOR", "1")
    rc = cli.main(["catalog", "show", "--env", env, "--repo", str(REPO)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "\033[" not in out
    lines = out.splitlines()
    assert len(lines) <= 35, f"dashboard exceeded 35 lines ({len(lines)}):\n{out}"
    for idx, line in enumerate(lines, 1):
        width = _display_width(line)
        assert width <= MAX_WIDTH, f"line {idx} exceeds {MAX_WIDTH} cols ({width}): {line}"
    assert f"Catalog '{env}'" in out
    assert "Who calls whom" in out
    assert "Routes" in out
    assert "Enforcement" in out
    assert "Billing" in out
    assert "Drill down:" in out


def test_large_estate_dashboard_budget_width_determinism_and_speed(monkeypatch, capsys, tmp_path):
    import esmeralda.ops.repo as ops_repo

    estate = _make_large_estate(seed=42)
    ingress = {"default": "direct", "host_rules": {"agent-001": "apigee"}}
    monkeypatch.setattr(cli, "_resolve_root", lambda _repo=None: tmp_path)
    monkeypatch.setattr(catalog, "resolve", lambda _root, _env: estate)
    monkeypatch.setattr(ops_repo, "gateways_block", lambda _root, _env: ingress)
    monkeypatch.setenv("NO_COLOR", "1")

    start = time.monotonic()
    rc = cli.main(["catalog", "show", "--env", "prd"])
    elapsed = time.monotonic() - start
    assert rc == 0
    out1 = capsys.readouterr().out

    rc2 = cli.main(["catalog", "show", "--env", "prd", "--format", "dashboard"])
    assert rc2 == 0
    out2 = capsys.readouterr().out

    assert out1 == out2
    assert "\033[" not in out1
    assert elapsed < 1.0, f"large dashboard took {elapsed:.2f}s"

    lines = out1.splitlines()
    assert len(lines) <= 35, f"large dashboard exceeded 35 lines ({len(lines)}):\n{out1}"
    for idx, line in enumerate(lines, 1):
        width = _display_width(line)
        assert width <= MAX_WIDTH, f"line {idx} exceeds {MAX_WIDTH} cols ({width}): {line}"

    assert "top 8 teams" in out1
    assert "other (8)" in out1
    assert "60 MCP servers (1,000 tools)" in out1
    assert "top payers:" in out1
    assert "--issues unused" in out1
    assert "--issues wide-open" in out1
    assert "--issues unattributed" in out1
    assert "--issues example" in out1
    assert "--issues not-enforced" in out1


def test_inline_billing_for_small_team_count():
    estate = catalog.Resolved(
        env="dev",
        document={
            "policy": {"attribution": {"unmapped_caller": "deny", "declared_mismatch": "reject"}},
            "teams": {
                "alpha": {"cost_centers": ["cc-a"]},
                "beta": {"cost_centers": ["cc-b"]},
            },
            "callers": {},
            "targets": {
                "svc-a": {
                    "kind": "mcp",
                    "owner_team": "alpha",
                    "deploy": {"unit": "services/svc-a", "managed": True},
                    "gateway": "direct",
                    "callers": {},
                }
            },
        },
    )
    data = catalog.show(estate)
    found = catalog.findings(estate)
    out = format_dashboard(data, findings_list=found, teams=estate.teams, color=False)
    assert "calling team pays: alpha → cc-a · beta → cc-b" in out
    assert "top payers:" not in out


def test_table_and_tree_truncation_with_limit_and_all(monkeypatch, capsys, tmp_path):
    estate = _make_large_estate(seed=42)
    monkeypatch.setattr(cli, "_resolve_root", lambda _repo=None: tmp_path)
    monkeypatch.setattr(catalog, "resolve", lambda _root, _env: estate)
    monkeypatch.setenv("NO_COLOR", "1")

    # Default --limit is 20 -> 161 targets => "... and 141 more"
    assert cli.main(["catalog", "show", "--env", "prd", "--format", "table", "--limit", "3", "--no-legend"]) == 0
    out_table = capsys.readouterr().out
    assert "… and 158 more" in out_table

    assert cli.main(["catalog", "show", "--env", "prd", "--format", "tree", "--limit", "2", "--no-legend"]) == 0
    out_tree = capsys.readouterr().out
    assert "… and 159 more" in out_tree

    # --all disables truncation.
    data = catalog.show(estate)
    out_all = format_show(data, fmt="table", legend=False, color=False, limit=2, show_all=True)
    assert "more · narrow" not in out_all
    assert "agent-099" in out_all


def test_negative_limit_rejected(capsys):
    rc = cli.main(["catalog", "show", "--env", "dev", "--limit", "-1", "--repo", str(REPO)])
    assert rc == 2
    assert "non-negative" in capsys.readouterr().err


def test_json_output_unchanged_with_dashboard_and_limit(capsys):
    assert cli.main(["catalog", "show", "--env", "dev", "--json", "--repo", str(REPO)]) == 0
    baseline = capsys.readouterr().out
    assert cli.main(["catalog", "show", "--env", "dev", "--format", "dashboard", "--limit", "1", "--json",
                     "--repo", str(REPO)]) == 0
    assert capsys.readouterr().out == baseline
    parsed = json.loads(baseline)
    assert parsed["env"] == "dev" and len(parsed["targets"]) == 11


def test_truncated_summary_counts_all_route_mismatches():
    data = {
        "env": "prd",
        "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
        "targets": [
            {"target": "a-ok", "kind": "mcp", "owner_team": "t", "gateway": "direct",
             "ingress_backend": "direct", "callers": []},
            {"target": "z-drift", "kind": "mcp", "owner_team": "t", "gateway": "apigee",
             "ingress_backend": "direct", "callers": []},
        ],
    }
    out = format_show(data, fmt="table", legend=False, color=False, limit=1)
    assert "… and 1 more" in out
    assert "2 targets" in out
    assert "1 route mismatch" in out
    out_zero = format_show(data, fmt="table", legend=False, color=False, limit=0)
    assert "… and 2 more" in out_zero
    assert "1 route mismatch" in out_zero


def test_issues_respects_limit_and_all_while_json_stays_full(monkeypatch, capsys, tmp_path):
    estate = _make_large_estate(seed=42)
    monkeypatch.setattr(cli, "_resolve_root", lambda _repo=None: tmp_path)
    monkeypatch.setattr(catalog, "resolve", lambda _root, _env: estate)
    monkeypatch.setenv("NO_COLOR", "1")

    assert cli.main(["catalog", "show", "--env", "prd", "--issues", "all", "--json"]) == 0
    full_json = json.loads(capsys.readouterr().out)
    total = len(full_json["findings"])
    assert total > 2

    assert cli.main(["catalog", "show", "--env", "prd", "--issues", "all", "--limit", "2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == full_json

    assert cli.main(["catalog", "show", "--env", "prd", "--issues", "all", "--limit", "2"]) == 0
    limited_out = capsys.readouterr().out
    assert f"… and {total - 2} more" in limited_out
    assert len(limited_out.splitlines()) <= 2 + 4

    assert cli.main(["catalog", "show", "--env", "prd", "--issues", "all", "--all"]) == 0
    all_out = capsys.readouterr().out
    assert "more · narrow" not in all_out


def test_dashboard_handles_long_names_and_many_routes_within_120_cols():
    teams = {f"very-long-platform-team-name-{i:02d}": {"cost_centers": [f"cc-long-{i:03d}"]} for i in range(12)}
    team_list = list(teams)
    targets = {}
    for i in range(12):
        route = f"custom-gateway-route-{i:02d}"
        targets[f"svc-{i:02d}"] = {
            "kind": "mcp",
            "owner_team": team_list[i],
            "deploy": {"unit": f"services/svc-{i:02d}", "managed": True},
            "gateway": route,
            "tools": [f"t{i}"],
            "callers": {f"caller-{j:02d}": {"gateway": route} for j in range(3)},
        }
    callers = {
        f"caller-{j:02d}": {"team": team_list[j % 12], "identity": {"type": "service_account", "email": f"c{j}@x"}}
        for j in range(3)
    }
    estate = catalog.Resolved(
        env="prd",
        document={
            "policy": {"attribution": {"unmapped_caller": "deny", "declared_mismatch": "reject"}},
            "teams": teams,
            "callers": callers,
            "targets": targets,
        },
    )
    data = catalog.show(estate)
    found = catalog.findings(estate)
    out = format_dashboard(data, findings_list=found, teams=estate.teams, targets_raw=estate.targets, color=False)
    lines = out.splitlines()
    assert len(lines) <= 35
    for idx, line in enumerate(lines, 1):
        width = _display_width(line)
        assert width <= MAX_WIDTH, f"line {idx} exceeds {MAX_WIDTH} cols ({width}): {line}"
