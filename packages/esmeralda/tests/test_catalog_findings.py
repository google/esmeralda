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

"""Tests for ``esmeralda.catalog.findings()``, ``catalog show --issues``, and large-estate scaling."""

from __future__ import annotations

import json
import random
import time
from typing import Any

import pytest

from esmeralda import catalog, cli
from esmeralda.catalog.format import MAX_WIDTH, format_findings


def _make_large_estate(seed: int = 42) -> catalog.Resolved:
    """Build a deterministic synthetic estate (~100 agents, 60 MCP servers, 1,000 tools, 15 teams, ~8,000 grants)."""
    rng = random.Random(seed)
    team_names = [f"team-{i:02d}" for i in range(15)]
    teams = {
        name: {"cost_centers": [f"cc-{i:03d}"], "projects": [f"proj-{i:02d}"]} for i, name in enumerate(team_names)
    }

    targets: dict[str, Any] = {}
    agents = [f"agent-{i:03d}" for i in range(100)]
    for i, name in enumerate(agents):
        owner = team_names[i % len(team_names)]
        targets[name] = {
            "kind": "a2a" if i % 2 == 0 else "adk",
            "owner_team": owner,
            "deploy": {"unit": f"agents/{name}", "managed": True},
            "gateway": "direct",
            "callers": {},
        }

    mcp_servers = [f"mcp-{i:02d}" for i in range(60)]
    for i, name in enumerate(mcp_servers):
        owner = team_names[i % len(team_names)]
        targets[name] = {
            "kind": "mcp",
            "owner_team": owner,
            "deploy": {"unit": f"services/{name}", "managed": True},
            "gateway": "direct",
            "tools": [f"tool_{i:02d}_{j:02d}" for j in range(16 if i < 20 else 17)],
            "callers": {},
        }

    # Add an external unmapped caller, an unused target, an example target, and a wide-open target.
    callers: dict[str, Any] = {
        "partner-unmapped": {
            "team": "",
            "identity": {"type": "apigee_app", "app": "partner-unmapped"},
        }
    }

    # ~8,000 grants across agents and MCP servers (50 grants * 159 active targets = 7,950 + extras).
    all_target_names = agents + mcp_servers
    for idx, tname in enumerate(all_target_names):
        if idx == 0:
            # Keep agent-000 unused to exercise `unused`.
            continue
        t = targets[tname]
        if idx == 1:
            # Make agent-001 wide-open (> 50 callers).
            picked = agents[2:62]
        else:
            picked = rng.sample(agents, 50)
        for cname in picked:
            t["callers"][cname] = {"gateway": t["gateway"]}

    # Add one unattributed + not-enforced grant on an example http target.
    targets["example-http"] = {
        "kind": "http",
        "owner_team": "team-00",
        "example": True,
        "deploy": {"endpoint": "https://example.invalid/api", "managed": False},
        "gateway": "apigee",
        "callers": {"partner-unmapped": {"gateway": "apigee"}},
    }

    document = {
        "policy": {"attribution": {"unmapped_caller": "deny", "declared_mismatch": "reject"}},
        "teams": teams,
        "callers": callers,
        "targets": targets,
    }
    return catalog.Resolved(env="prd", document=document)


def test_findings_detects_all_six_kinds_deterministically():
    estate = _make_large_estate()
    ingress = {"default": "direct", "host_rules": {"agent-001": "apigee"}}

    first = catalog.findings(estate, ingress=ingress)
    second = catalog.findings(estate, ingress=ingress)
    assert first == second

    kinds = {f["kind"] for f in first}
    assert kinds == set(catalog.FINDING_KINDS)

    unused = [f for f in first if f["kind"] == "unused"]
    assert [f["target"] for f in unused] == ["agent-000"]

    wide_open = [f for f in first if f["kind"] == "wide-open"]
    assert [f["target"] for f in wide_open] == ["agent-001"]

    route_mismatch = [f for f in first if f["kind"] == "route-mismatch"]
    assert [f["target"] for f in route_mismatch] == ["agent-001"]

    examples = [f for f in first if f["kind"] == "example"]
    assert [f["target"] for f in examples] == ["example-http"]

    unattributed = [f for f in first if f["kind"] == "unattributed"]
    assert any(f["caller"] == "partner-unmapped" for f in unattributed)

    not_enforced = [f for f in first if f["kind"] == "not-enforced"]
    assert any(f["target"] == "example-http" for f in not_enforced)


def test_large_estate_findings_under_one_second():
    estate = _make_large_estate()
    total_grants = sum(len(t.get("callers") or {}) for t in estate.document["targets"].values())
    assert total_grants >= 7900

    start = time.monotonic()
    found = catalog.findings(estate)
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, f"findings() took {elapsed:.2f}s on {total_grants} grants"
    assert found


def test_format_findings_width_and_no_color(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    estate = _make_large_estate()
    found = catalog.findings(estate, ingress={"default": "direct", "host_rules": {"agent-001": "apigee"}})
    rendered = format_findings(found, env="prd", issue="all")
    assert "\033[" not in rendered
    for line in rendered.splitlines():
        # Emoji in header counts as 2 display columns.
        display_len = len(line) + (1 if line.startswith("⚠️") else 0)
        assert display_len <= MAX_WIDTH, f"line exceeds {MAX_WIDTH} cols ({display_len}): {line}"


def test_negative_wide_open_threshold_rejected():
    estate = _make_large_estate()
    with pytest.raises(catalog.CatalogError, match="non-negative"):
        catalog.findings(estate, wide_open_threshold=-1)


def test_cli_catalog_show_issues_json_and_text(monkeypatch, capsys, tmp_path):
    estate = _make_large_estate()
    monkeypatch.setattr(cli, "_resolve_root", lambda _repo=None: tmp_path)
    monkeypatch.setattr(catalog, "resolve", lambda _root, _env: estate)
    monkeypatch.setenv("NO_COLOR", "1")

    rc = cli.main(["catalog", "show", "--env", "prd", "--issues", "unused", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["env"] == "prd"
    assert payload["issue"] == "unused"
    assert [f["target"] for f in payload["findings"]] == ["agent-000"]

    rc = cli.main(["catalog", "show", "--env", "prd", "--issues", "wide-open"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "agent-001" in out
    assert "\033[" not in out
