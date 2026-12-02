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

"""``esmeralda factory reconcile``: recorded run origin vs the hub's agents and ancestry (offline)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import factory_reconcile as rec

USER = "user-1"
PROJECT = "proj-ec"
OTHER_PROJECT = "proj-cx"
TEAMS = {PROJECT: "esmeralda-contributors", OTHER_PROJECT: "cx"}

AGENTS_API = [
    {
        "id": "root-1", "slug": "lead-150", "projectId": PROJECT, "ancestry": [USER],
        "labels": {"team": "esmeralda-contributors"}, "appliedConfig": {"creatorName": "camila.rocha@example.com"},
    },
    {"id": "child-1", "projectId": PROJECT, "ancestry": [USER, "root-1"], "appliedConfig": {"creatorName": "lead-150"}},
    {"id": "grandchild-1", "projectId": PROJECT, "ancestry": [USER, "root-1", "child-1"]},
    {
        "id": "root-2", "projectId": OTHER_PROJECT, "ancestry": [USER], "labels": {"trigger": "t-1"},
        "appliedConfig": {"creatorName": "sa-backend@example-project.iam.gserviceaccount.com"},
    },
]
AGENTS = rec.agents_from_payload({"agents": AGENTS_API})


def row(**overrides: Any) -> dict[str, Any]:
    base = {
        "billing_team": "esmeralda-contributors",
        "billing_status": "catalog_checked",
        "run_origin": "ui",
        "run_initiated_by": "camila.rocha@example.com",
        "run_root": "root-1",
        "run_id": "launch-1",
        "run_parent": "",
        "run_agent": "esmeralda-lead",
        "run_scion_project": PROJECT,
        "records": 3,
        "tokens": 1200,
    }
    base.update(overrides)
    return base


def checks(*rows: dict[str, Any]) -> list[str]:
    return [d.check for d in rec.reconcile(rows, AGENTS, TEAMS)]


def test_hub_agent_tree_fields() -> None:
    by_id = {a.id: a for a in AGENTS}
    assert by_id["root-1"].is_root and by_id["root-1"].root == "root-1"
    assert by_id["grandchild-1"].root == "root-1" and not by_id["grandchild-1"].is_root
    assert by_id["root-1"].creator == "camila.rocha@example.com"


def test_a_consistent_run_tree_has_no_discrepancies() -> None:
    assert checks(
        row(),
        row(run_id="launch-2", run_parent="root-1", run_agent="esmeralda-builder"),
        row(run_id="launch-3", run_parent="child-1", run_agent="esmeralda-reviewer"),
        row(run_root="root-2", run_scion_project=OTHER_PROJECT, billing_team="cx", run_origin="trigger:github",
            run_initiated_by="sa-backend@example-project.iam.gserviceaccount.com"),
        row(run_root="root-2", run_scion_project=OTHER_PROJECT, billing_team="cx", run_origin="api",
            run_initiated_by="sa-backend@example-project.iam.gserviceaccount.com"),
    ) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"run_root": "nobody"}, ["root_unknown"]),
        ({"run_root": "child-1", "run_initiated_by": ""}, ["root_not_a_root"]),
        ({"run_parent": "ghost"}, ["parent_unknown"]),
        ({"run_parent": "root-2"}, ["parent_outside_tree"]),
        ({"run_scion_project": OTHER_PROJECT}, ["project_mismatch"]),
        ({"billing_team": "cx"}, ["payer_mismatch"]),
        ({"run_initiated_by": "someone@example.com"}, ["initiator_mismatch"]),
        ({"run_origin": "trigger:github"}, ["origin_trigger_unlabelled"]),
        ({"run_origin": "api"}, ["origin_api_not_a_service"]),
    ],
)
def test_each_check(overrides: dict[str, Any], expected: list[str]) -> None:
    assert checks(row(**overrides)) == expected


def test_rows_without_a_root_or_declared_values_are_not_flagged() -> None:
    assert checks(row(run_root="", run_id="launch-9")) == []
    assert checks(row(run_scion_project="", billing_team="", run_initiated_by="", run_origin="")) == []
    # A project the catalog doesn't know (not on the hub as a team project) can't be checked for payer.
    assert rec.reconcile([row()], AGENTS, {}) == []


def test_discrepancy_carries_the_declared_and_hub_values() -> None:
    (found,) = rec.reconcile([row(billing_team="cx")], AGENTS, TEAMS)
    assert (found.root_run, found.run, found.declared, found.hub, found.records) == (
        "root-1", "launch-1", "cx", "esmeralda-contributors", 3,
    )


def test_report_and_format() -> None:
    data = rec.report("2026-12-01", [row(), row(billing_team="cx")], AGENTS, TEAMS)
    assert data["records"] == 6 and data["hub_agents"] == 4 and not data["ok"]
    text = rec.format_report(data)
    assert "payer_mismatch" in text and "1 discrepancies" in text
    assert "No discrepancies" in rec.format_report(rec.report("2026-12-01", [row()], AGENTS, TEAMS))


def test_default_day_is_yesterday_utc() -> None:
    now = dt.datetime(2026, 12, 2, 0, 30, tzinfo=dt.timezone.utc)
    assert rec.default_day(now) == "2026-12-01"


class FakeHub:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def find_project(self, slug: str) -> dict[str, Any] | None:
        return {"esmeralda-contributors": {"id": PROJECT}}.get(slug)

    def request(self, method: str, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert (method, path) == ("GET", "/api/v1/agents")
        self.calls.append(dict(params or {}))
        if params and params.get("cursor") == "page-2":
            return {"agents": AGENTS_API[2:3]}
        return {"agents": AGENTS_API[:2], "nextCursor": "page-2"}


def test_hub_projects_and_paginated_agents() -> None:
    hub = FakeHub()
    teams = rec.hub_project_teams(hub, {"esmeralda-contributors": {"team": "esmeralda-contributors"}, "cx": {}})
    assert teams == {PROJECT: "esmeralda-contributors"}
    agents = rec.fetch_hub_agents(hub, teams)
    assert [a.id for a in agents] == ["root-1", "child-1", "grandchild-1"]
    assert all(c["includeDeleted"] == "true" and c["projectId"] == PROJECT for c in hub.calls)
    assert hub.calls[1]["cursor"] == "page-2"


class FakeCredentials:
    token = "synthetic-token"

    def refresh(self, request: Any) -> None:
        pass


def test_query_usage_uses_a_parameterised_bigquery_query() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "jobComplete": True,
            "schema": {"fields": [{"name": "run_root"}, {"name": "records"}]},
            "rows": [{"f": [{"v": "root-1"}, {"v": "3"}]}],
        })

    rows = rec.query_usage("gov-project", "esmeralda_telemetry_logs_dev", "2026-12-01",
                           credentials=FakeCredentials(), transport=httpx.MockTransport(handler))
    assert rows == [{"run_root": "root-1", "records": "3"}]
    assert seen["url"].endswith("/projects/gov-project/queries")
    assert seen["auth"] == "Bearer synthetic-token"
    assert "`gov-project.esmeralda_telemetry_logs_dev.usage_events`" in seen["body"]["query"]
    assert seen["body"]["queryParameters"][0]["parameterValue"] == {"value": "2026-12-01"}
    assert "2026-12-01" not in seen["body"]["query"]  # the day is a parameter, never interpolated


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "infrastructure" / "live").mkdir(parents=True)
    (root / "infrastructure" / "live" / "root.hcl").write_text("# test checkout\n")
    resolved = root / "catalog" / ".resolved"
    resolved.mkdir(parents=True)
    projects = {"esmeralda-contributors": {"team": "esmeralda-contributors", "agents": {}}}
    (resolved / "dev.json").write_text(json.dumps({"factory_agents": {}, "factory_projects": projects}))
    return root


def test_cli_reconcile_from_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                  capsys: pytest.CaptureFixture[str]) -> None:
    from esmeralda.ops import factory

    root = _repo(tmp_path)
    monkeypatch.setattr(factory, "load_context", lambda *a, **k: factory.Context(env="dev"))
    hub_file = tmp_path / "hub.json"
    hub_file.write_text(json.dumps({"agents": AGENTS_API, "project_teams": TEAMS}))
    usage_file = tmp_path / "usage.json"
    usage_file.write_text(json.dumps([row()]))
    base = ["factory", "reconcile", "--env", "dev", "--repo", str(root), "--day", "2026-12-01",
            "--hub-file", str(hub_file), "--usage-file", str(usage_file)]
    assert cli.main(base) == 0
    assert "No discrepancies" in capsys.readouterr().out

    usage_file.write_text(json.dumps([row(billing_team="cx")]))
    assert cli.main([*base, "--json"]) == 3
    data = json.loads(capsys.readouterr().out)
    assert data["discrepancies"][0]["check"] == "payer_mismatch"
