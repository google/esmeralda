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
    assert "15 teams" in out1
    assert "16 teams" not in out1
    assert "other (7)" in out1
    assert "other (8)" not in out1
    assert "calling team pays · 15 teams · 15 cost centers" in out1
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


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        ("hello", 5),
        ("\u26a0\ufe0f", 2),  # ⚠️ warning with VS16
        ("\u26a0", 1),        # ⚠ bare warning without VS16
        ("\u2139\ufe0f", 2),  # ℹ️ info with VS16
        ("\u2705", 2),        # ✅
        ("\U0001f4c7", 2),    # 📇
        ("\U0001f3af", 2),    # 🎯
        ("—", 1),
        ("→", 1),
        ("·", 1),
        ("…", 1),
        ("↳", 1),
        ("中", 2),
        ("Ａ", 2),
        ("e\u0301", 1),       # combining acute accent
        ("\033[33;1m⚠️ hi\033[0m", 5),
    ],
)
def test_display_width_handles_emoji_vs16_combining_and_ansi(text: str, expected: int):
    assert _display_width(text) == expected


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_default_dashboard_matches_golden_and_aligns_needs_attention(env: str, monkeypatch, capsys):
    golden_path = Path(__file__).resolve().parent / "fixtures" / "catalog_show" / f"{env}.dashboard.txt"
    expected = golden_path.read_text()

    monkeypatch.setenv("NO_COLOR", "1")
    assert cli.main(["catalog", "show", "--env", env, "--repo", str(REPO)]) == 0
    out_default = capsys.readouterr().out
    assert out_default == expected

    assert cli.main(["catalog", "show", "--env", env, "--format", "dashboard", "--repo", str(REPO)]) == 0
    assert capsys.readouterr().out == expected

    # Every "--issues ..." line must align exactly under "list them with".
    lines = out_default.splitlines()
    hdr_idx = next(i for i, line in enumerate(lines) if "Needs attention" in line)
    hdr_col = _display_width(lines[hdr_idx].split("list them with")[0])
    issue_lines = []
    for line in lines[hdr_idx + 1:]:
        if "--issues " not in line:
            break
        issue_lines.append(line)
        col = _display_width(line.split("--issues ")[0])
        assert col == hdr_col, f"misaligned column ({col} != {hdr_col}): {line!r}"
    assert issue_lines


def test_unmapped_excluded_from_team_counts_billing_and_other_bucket():
    # Small catalog (<= 6 real teams): inline Billing must not list "(unmapped) → -".
    small = catalog.Resolved(
        env="dev",
        document={
            "policy": {"attribution": {"unmapped_caller": "deny", "declared_mismatch": "reject"}},
            "teams": {
                "alpha": {"cost_centers": ["cc-a"]},
                "beta": {"cost_centers": ["cc-b"]},
            },
            "callers": {
                "ghost": {"team": "", "identity": {"type": "apigee_app", "app": "ghost"}},
                "alpha-caller": {"team": "alpha", "identity": {"type": "service_account", "email": "a@x"}},
            },
            "targets": {
                "svc-b": {
                    "kind": "http",
                    "owner_team": "beta",
                    "deploy": {"endpoint": "https://b.example.com", "managed": False},
                    "gateway": "apigee",
                    "callers": {
                        "ghost": {"gateway": "apigee"},
                        "alpha-caller": {"gateway": "apigee"},
                    },
                }
            },
        },
    )
    out = format_dashboard(
        catalog.show(small),
        findings_list=catalog.findings(small),
        teams=small.teams,
        color=False,
    )
    assert "2 teams" in out
    assert "3 teams" not in out
    assert "calling team pays: alpha → cc-a · beta → cc-b" in out
    assert "(unmapped) →" not in out
    # Matrix still shows the unmapped grant so totals stay consistent.
    assert "(unmapped)" in out
    assert "1 caller with no team / cost center mapping (ghost)" in out

    # Larger catalog (> 6 real teams) where unmapped has the most outbound grants:
    # unmapped must NOT appear in "top payers:" or inflate "N teams" / "other (N)".
    team_names = [f"t-{i:02d}" for i in range(9)]
    teams = {name: {"cost_centers": [f"cc-{i:02d}"]} for i, name in enumerate(team_names)}
    callers = {
        "ghost": {"team": "", "identity": {"type": "apigee_app", "app": "ghost"}},
        **{
            f"c-{i:02d}": {"team": name, "identity": {"type": "service_account", "email": f"c{i}@x"}}
            for i, name in enumerate(team_names)
        },
    }
    targets = {
        f"svc-{i:02d}": {
            "kind": "http",
            "owner_team": name,
            "deploy": {"endpoint": f"https://s{i}.example.com", "managed": False},
            "gateway": "apigee",
            "callers": {"ghost": {"gateway": "apigee"}, f"c-{i:02d}": {"gateway": "apigee"}},
        }
        for i, name in enumerate(team_names)
    }
    large = catalog.Resolved(
        env="prd",
        document={
            "policy": {"attribution": {"unmapped_caller": "deny", "declared_mismatch": "reject"}},
            "teams": teams,
            "callers": callers,
            "targets": targets,
        },
    )
    out_large = format_dashboard(
        catalog.show(large),
        findings_list=catalog.findings(large),
        teams=large.teams,
        color=False,
    )
    assert "9 teams" in out_large
    assert "10 teams" not in out_large
    assert "other (1)" in out_large
    assert "other (2)" not in out_large
    assert "calling team pays · 9 teams · 9 cost centers" in out_large
    top_payers_line = next(line for line in out_large.splitlines() if "top payers:" in line)
    assert "(unmapped)" not in top_payers_line


def test_team_matrix_separates_caller_rows_and_owner_cols_and_sorts_by_axis():
    # heavy-owner: 1 out / 20 in  (should rank LAST among rows, FIRST among cols)
    # heavy-caller: 20 out / 0 in (should rank FIRST among rows, absent from cols)
    # only-caller: 3 out / 0 in   (present in rows only, absent from cols)
    # only-owner: 0 out / 4 in    (absent from rows, present in cols only)
    teams = {
        "heavy-owner": {"cost_centers": ["cc-ho"]},
        "heavy-caller": {"cost_centers": ["cc-hc"]},
        "only-caller": {"cost_centers": ["cc-oc"]},
        "only-owner": {"cost_centers": ["cc-oo"]},
    }
    callers = {
        f"hc-{i:02d}": {"team": "heavy-caller", "identity": {"type": "service_account", "email": f"hc{i}@x"}}
        for i in range(20)
    }
    callers["ho-00"] = {"team": "heavy-owner", "identity": {"type": "service_account", "email": "ho@x"}}
    callers.update(
        {
            f"oc-{i:02d}": {"team": "only-caller", "identity": {"type": "service_account", "email": f"oc{i}@x"}}
            for i in range(3)
        }
    )
    targets = {
        "ho-svc": {
            "kind": "mcp",
            "owner_team": "heavy-owner",
            "deploy": {"unit": "services/ho-svc", "managed": True},
            "gateway": "direct",
            "callers": {f"hc-{i:02d}": {"gateway": "direct"} for i in range(20)},
        },
        "oo-svc": {
            "kind": "mcp",
            "owner_team": "only-owner",
            "deploy": {"unit": "services/oo-svc", "managed": True},
            "gateway": "direct",
            "callers": {
                "ho-00": {"gateway": "direct"},
                **{f"oc-{i:02d}": {"gateway": "direct"} for i in range(3)},
            },
        },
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
    out = format_dashboard(
        catalog.show(estate),
        findings_list=catalog.findings(estate),
        teams=estate.teams,
        color=False,
    )
    lines = out.splitlines()
    hdr_idx = next(i for i, line in enumerate(lines) if "caller \\ owner" in line)
    header = lines[hdr_idx]
    data_rows = []
    for line in lines[hdr_idx + 1:]:
        if not line.strip():
            break
        data_rows.append(line)

    # Columns are owners only, sorted by inbound desc: heavy-owner (20), only-owner (4).
    col_part = header.split("caller \\ owner")[1].split("total")[0].split()
    assert col_part == ["heavy-owner", "only-owner"]

    # Rows are callers only, sorted by outbound desc: heavy-caller (20), only-caller (3), heavy-owner (1).
    row_names = [line.split()[0] for line in data_rows]
    assert row_names == ["heavy-caller", "only-caller", "heavy-owner"]

    # No all-dash rows or columns.
    parsed_grid = []
    for line in data_rows:
        cells = line.split()[1:-1]  # strip row name and total
        assert any(c != "—" for c in cells), f"all-dash row: {line}"
        parsed_grid.append(cells)
    for col_i in range(len(col_part)):
        assert any(row[col_i] != "—" for row in parsed_grid), f"all-dash column: {col_part[col_i]}"


def test_team_matrix_asymmetric_overflow_uses_top_callers_label():
    teams = {f"c-team-{i:02d}": {"cost_centers": [f"cc-c{i}"]} for i in range(10)}
    teams["owner-a"] = {"cost_centers": ["cc-oa"]}
    teams["owner-b"] = {"cost_centers": ["cc-ob"]}
    callers = {
        f"caller-{i:02d}": {"team": f"c-team-{i:02d}", "identity": {"type": "service_account", "email": f"c{i}@x"}}
        for i in range(10)
    }
    targets = {
        "svc-a": {
            "kind": "mcp",
            "owner_team": "owner-a",
            "deploy": {"unit": "services/svc-a", "managed": True},
            "gateway": "direct",
            "callers": {f"caller-{i:02d}": {"gateway": "direct"} for i in range(10)},
        },
        "svc-b": {
            "kind": "mcp",
            "owner_team": "owner-b",
            "deploy": {"unit": "services/svc-b", "managed": True},
            "gateway": "direct",
            "callers": {f"caller-{i:02d}": {"gateway": "direct"} for i in range(5)},
        },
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
    out = format_dashboard(
        catalog.show(estate),
        findings_list=catalog.findings(estate),
        teams=estate.teams,
        color=False,
    )
    assert "top 8 callers" in out
    assert "other (2)" in out
    lines = out.splitlines()
    assert len(lines) <= 35
    assert all(_display_width(line) <= MAX_WIDTH for line in lines)


@pytest.mark.parametrize(
    "extra_args",
    [
        ("--target", "orders"),
        ("--caller", "test-vm"),
        ("--target", "orders", "--caller", "test-vm"),
    ],
)
def test_format_dashboard_rejects_target_or_caller_filter(extra_args: tuple[str, ...], capsys):
    rc = cli.main(["catalog", "show", "--env", "dev", "--format", "dashboard", *extra_args, "--repo", str(REPO)])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--format dashboard" in err
    assert "--format table" in err
    assert "--format tree" in err


def test_default_dashboard_calls_catalog_show_once(monkeypatch, capsys):
    calls: list[tuple] = []
    real_show = catalog.show

    def spy_show(*args, **kwargs):
        calls.append((args, kwargs))
        return real_show(*args, **kwargs)

    monkeypatch.setattr(catalog, "show", spy_show)
    monkeypatch.setenv("NO_COLOR", "1")
    rc = cli.main(["catalog", "show", "--env", "dev", "--repo", str(REPO)])
    assert rc == 0
    _ = capsys.readouterr()
    assert len(calls) == 1


def test_needs_attention_shows_single_item_names_inline_and_clips_long_names():
    long_target = "very-long-target-name-" + ("x" * 70)
    data = {
        "env": "prd",
        "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
        "targets": [
            {"target": long_target, "kind": "mcp", "owner_team": "alpha", "gateway": "direct",
             "ingress_backend": "direct", "callers": []},
        ],
    }
    findings_list = [
        {"kind": "not-enforced", "target": "billing", "target_kind": "http", "owner_team": "alpha",
         "caller": "ops-caller", "caller_team": "beta", "via": "apigee", "detail": "declared only"},
        {"kind": "unused", "target": long_target, "target_kind": "mcp", "owner_team": "alpha",
         "caller": None, "caller_team": None, "via": "direct", "detail": "0 callers"},
        {"kind": "wide-open", "target": "hub-agent", "target_kind": "a2a", "owner_team": "alpha",
         "caller": None, "caller_team": None, "via": "direct", "detail": "55 callers"},
        {"kind": "unattributed", "target": "billing", "target_kind": "http", "owner_team": "alpha",
         "caller": "mystery-app", "caller_team": "-", "via": "apigee", "detail": "missing team"},
        {"kind": "route-mismatch", "target": "orders", "target_kind": "mcp", "owner_team": "alpha",
         "caller": None, "caller_team": None, "via": "envoy", "detail": "gateway=envoy != ingress=direct"},
        {"kind": "example", "target": "demo-api", "target_kind": "http", "owner_team": "alpha",
         "caller": None, "caller_team": None, "via": "apigee", "detail": "[example]"},
    ]
    out = format_dashboard(data, findings_list=findings_list, teams={"alpha": {"cost_centers": ["cc-a"]}}, color=False)
    assert "(ops-caller → billing)" in out
    assert "(hub-agent)" in out
    assert "(mystery-app)" in out
    assert "(orders)" in out
    assert "(demo-api)" in out
    assert "very-long-target-name-" in out
    assert "…" in out
    for line in out.splitlines():
        assert _display_width(line) <= MAX_WIDTH, f"line too wide ({_display_width(line)}): {line}"


def test_cli_docstring_mentions_dashboard_limit_and_all():
    assert cli.__doc__ is not None
    assert "--format dashboard|table|tree" in cli.__doc__
    assert "--limit N" in cli.__doc__
    assert "--all" in cli.__doc__
