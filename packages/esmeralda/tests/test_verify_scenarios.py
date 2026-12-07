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

"""Tests for scenario-driven ``esmeralda verify``, per-host gateway probes, and CLI ``--scenario``."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from esmeralda import cli
from esmeralda.ops import runtime, testvm
from esmeralda.ops.repo import OpsError


def _patch_non_query_steps(monkeypatch: pytest.MonkeyPatch, calls: dict[str, int]) -> None:
    def fake_gw(_root: Path, env: str, *, probe: str | None = None, timeout: float = 300.0) -> dict[str, Any]:
        calls["gateway"] = calls.get("gateway", 0) + 1
        return {"env": env, "passed": True, "ok": 2, "failed": 0, "hosts": [], "seconds": 0.1, "probe_filter": probe}

    def fake_reg(_root: Path, env: str) -> dict[str, Any]:
        calls["registry"] = calls.get("registry", 0) + 1
        return {"env": env, "passed": True, "ok": 1, "failed": 0, "checks": [], "seconds": 0.1}

    def fake_cat(_root: Path, env: str, *, strict: bool = False, live: bool = True) -> dict[str, Any]:
        calls["catalog"] = calls.get("catalog", 0) + 1
        return {
            "env": env,
            "step": {"step": "catalog-drift", "passed": True, "warning": False, "seconds": 0.1, "detail": "no drift"},
        }

    monkeypatch.setattr(runtime, "test_gateway", fake_gw)
    monkeypatch.setattr(runtime, "verify_registry_egress", fake_reg)
    monkeypatch.setattr(runtime, "verify_catalog_drift", fake_cat)


def test_verify_scenarios_registry_and_resolution():
    assert set(runtime.VERIFY_SCENARIOS) == {"store"}
    assert runtime.DEFAULT_VERIFY_SCENARIO == "store"
    assert runtime.DEFAULT_VERIFY_AGENTS == ("order-ops-specialist", "support-assistant")

    store = runtime.resolve_verify_scenarios("store")
    assert [s.name for s in store] == ["store"]
    assert store[0].agents == ("order-ops-specialist", "support-assistant")
    assert store[0].a2a_agent == "order-ops-specialist"
    assert store[0].expected_terms == ("ord-2026-4102", "4102")

    all_scenarios = runtime.resolve_verify_scenarios("all")
    assert [s.name for s in all_scenarios] == ["store"]

    with pytest.raises(OpsError, match="Unknown verify scenario 'bogus'"):
        runtime.resolve_verify_scenarios("bogus")


def test_verify_default_scenario_is_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)
    queried: list[tuple[str, str, str | None]] = []

    async def fake_query(
        _root: Path, env: str, agent: str, message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        queried.append((agent, message, session))
        answer = "Order ORD-2026-4102 is eligible for an auto-approved refund."
        return {"env": env, "agent": agent, "passed": True, "answer": answer, "seconds": 0.2}

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev"))
    assert result["passed"] is True
    assert result["scenario"] == "store"
    assert calls == {"gateway": 1, "registry": 1, "catalog": 1}

    step_names = [s["step"] for s in result["steps"]]
    assert step_names == [
        "gateway",
        "registry-egress",
        "catalog-drift",
        "order-ops-specialist",
        "order-ops-specialist:context",
        "support-assistant",
    ]
    assert [q[0] for q in queried] == [
        "order-ops-specialist",
        "order-ops-specialist",
        "support-assistant",
    ]
    assert queried[0][1] == runtime.VERIFY_SCENARIOS["store"].message
    assert queried[1][1] == runtime.VERIFY_SCENARIOS["store"].followup
    assert queried[0][2] == queried[1][2] and queried[0][2] is not None
    assert queried[2][2] is None


def test_verify_store_scenario(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)
    queried: list[tuple[str, str, str | None]] = []

    async def fake_query(
        _root: Path, env: str, agent: str, message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        queried.append((agent, message, session))
        answer = "Order ORD-2026-4102 is eligible for an auto-approved refund."
        return {"env": env, "agent": agent, "passed": True, "answer": answer, "seconds": 0.2}

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev", scenario="store"))
    assert result["passed"] is True
    assert result["scenario"] == "store"
    assert calls == {"gateway": 1, "registry": 1, "catalog": 1}

    step_names = [s["step"] for s in result["steps"]]
    assert step_names == [
        "gateway",
        "registry-egress",
        "catalog-drift",
        "order-ops-specialist",
        "order-ops-specialist:context",
        "support-assistant",
    ]
    assert [q[0] for q in queried] == [
        "order-ops-specialist",
        "order-ops-specialist",
        "support-assistant",
    ]
    assert queried[0][1] == runtime.VERIFY_SCENARIOS["store"].message
    assert queried[1][1] == runtime.VERIFY_SCENARIOS["store"].followup
    assert queried[0][2] == queried[1][2] and queried[0][2] is not None
    assert queried[2][2] is None


def test_verify_store_scenario_fails_when_a2a_context_does_not_recall_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)

    async def fake_query(
        _root: Path, env: str, agent: str, message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        if "Without me repeating it" in message:
            answer = "I have no prior order in memory."
        else:
            answer = "Order ORD-2026-4102 is eligible."
        return {"env": env, "agent": agent, "passed": True, "answer": answer, "seconds": 0.1}

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev", scenario="store"))
    assert result["passed"] is False
    assert result["queries"]["order-ops-specialist"]["passed"] is True
    assert result["queries"]["order-ops-specialist:context"]["passed"] is False
    assert any("ord-2026-4102" in e for e in result["queries"]["order-ops-specialist:context"]["errors"])


def test_verify_all_runs_shared_checks_once_and_queries_all_scenarios(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)
    queried: list[tuple[str, str]] = []

    async def fake_query(
        _root: Path, env: str, agent: str, message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        queried.append((agent, message))
        answer = "Order ORD-2026-4102 eligible."
        return {"env": env, "agent": agent, "passed": True, "answer": answer, "seconds": 0.1}

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev", scenario="all"))
    assert result["passed"] is True
    assert result["scenario"] == "all"
    assert calls == {"gateway": 1, "registry": 1, "catalog": 1}

    step_names = [s["step"] for s in result["steps"]]
    assert step_names == [
        "gateway",
        "registry-egress",
        "catalog-drift",
        "order-ops-specialist",
        "order-ops-specialist:context",
        "support-assistant",
    ]
    assert queried[0] == ("order-ops-specialist", runtime.VERIFY_SCENARIOS["store"].message)


def test_verify_explicit_message_overrides_scenario_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)
    seen_messages: list[str] = []

    async def fake_query(
        _root: Path, env: str, agent: str, message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        seen_messages.append(message)
        return {"env": env, "agent": agent, "passed": True, "answer": "Custom response.", "seconds": 0.1}

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev", scenario="store", message="Custom override prompt"))
    assert result["passed"] is True
    assert seen_messages[0] == "Custom override prompt"
    assert seen_messages[2] == "Custom override prompt"


def test_verify_invalid_scenario_raises_ops_error(tmp_path: Path):
    with pytest.raises(OpsError, match="Unknown verify scenario 'invalid'"):
        asyncio.run(runtime.verify(tmp_path, "dev", scenario="invalid"))


def test_cli_verify_scenario_parsing_and_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys):
    parser = cli._parser()
    assert parser.parse_args(["verify"]).scenario == "store"
    assert parser.parse_args(["verify", "--scenario", "store"]).scenario == "store"
    assert parser.parse_args(["verify", "--scenario", "all"]).scenario == "all"

    with pytest.raises(SystemExit):
        parser.parse_args(["verify", "--scenario", "unknown"])

    captured: dict[str, Any] = {}

    async def fake_verify(root: Path, env: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(root=root, env=env, **kwargs)
        return {"env": env, "scenario": kwargs["scenario"], "passed": True, "steps": []}

    monkeypatch.setattr(cli, "_resolve_root", lambda _arg: tmp_path)
    monkeypatch.setattr(runtime, "verify", fake_verify)

    rc = cli.main(["verify", "--env", "dev", "--scenario", "store", "--json"])
    assert rc == 0
    assert captured["scenario"] == "store"
    payload = json.loads(capsys.readouterr().out)
    assert payload["scenario"] == "store"


def test_gateway_query_vars_per_host_and_override():
    routes = [
        {"host": "support-assistant.esmeralda.internal", "probe": "query", "token": "access", "backend": "direct"},
        {"host": "orders.esmeralda.internal", "probe": "mcp", "token": "id", "backend": "envoy"},
        {"host": "custom-orchestrator.esmeralda.internal", "probe": "query", "token": "access", "backend": "direct"},
    ]

    default_vars = runtime.gateway_query_vars(routes)
    fallback_body = json.loads(default_vars["QUERY_BODY"])
    assert fallback_body["input"]["message"] == runtime.VERIFY_SCENARIOS["store"].message
    assert "QUERY_BODIES" not in default_vars

    override_vars = runtime.gateway_query_vars(routes, override="Override prompt")
    assert json.loads(override_vars["QUERY_BODY"])["input"]["message"] == "Override prompt"
    assert "QUERY_BODIES" not in override_vars


def test_run_gateway_probes_passes_query_body(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    script = tmp_path / runtime.GATEWAY_PROBES
    script.parent.mkdir(parents=True)
    script.write_text("#!/usr/bin/env bash\nexit 0\n")

    vm = testvm.TestVM(
        env="dev",
        project="p",
        zone="us-central1-a",
        name="test-vm-dev",
        entry_ip="10.0.1.3",
        domain="esmeralda.internal",
        ca_pem="PEM",
    )
    routes = [
        {"host": "support-assistant.esmeralda.internal", "probe": "query", "token": "access", "backend": "direct"},
    ]
    seen_vars: dict[str, str] = {}

    monkeypatch.setattr(testvm, "resolve", lambda _r, _e: vm)
    monkeypatch.setattr(runtime, "gateway_routes", lambda _r, _e: routes)
    monkeypatch.setattr(runtime, "attribution_vars", lambda _r, _e, _routes: {})
    monkeypatch.delenv(runtime.QUERY_ENV_VAR, raising=False)

    def fake_run(_vm: Any, _script: str, *, vars: dict[str, str], timeout: float) -> subprocess.CompletedProcess[str]:
        seen_vars.update(vars)
        return subprocess.CompletedProcess(["ssh"], 0, "", "")

    monkeypatch.setattr(testvm, "run", fake_run)

    res = runtime.run_gateway_probes(tmp_path, "dev")
    assert res.returncode == 0
    body = json.loads(seen_vars["QUERY_BODY"])
    assert body["input"]["message"] == runtime.VERIFY_SCENARIOS["store"].message


def test_verify_fails_orchestrator_when_a2a_specialist_has_tool_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)

    async def fake_query(
        _root: Path, env: str, agent: str, _message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        if agent == "order-ops-specialist":
            return {
                "env": env,
                "agent": agent,
                "passed": True,
                "tool_errors": 1,
                "answer": "Unable to verify ORD-2026-4102 because MCP tools denied access.",
                "seconds": 0.1,
            }
        return {
            "env": env,
            "agent": agent,
            "passed": True,
            "tool_errors": 0,
            "answer": "I am unable to verify order ORD-2026-4102; tools are unavailable.",
            "seconds": 0.1,
        }

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev", scenario="store"))
    assert result["passed"] is False
    assert result["queries"]["order-ops-specialist"]["passed"] is False
    assert result["queries"]["support-assistant"]["passed"] is False
    assert any("order-ops-specialist" in e for e in result["queries"]["support-assistant"]["errors"])


def test_verify_fails_when_answer_misses_expected_terms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, int] = {}
    _patch_non_query_steps(monkeypatch, calls)

    async def fake_query(
        _root: Path, env: str, agent: str, _message: str, *, timeout: float = 300.0, session: str | None = None
    ) -> dict[str, Any]:
        if agent == "support-assistant":
            return {
                "env": env,
                "agent": agent,
                "passed": True,
                "tool_errors": 0,
                "answer": "I cannot complete your request right now.",
                "seconds": 0.1,
            }
        return {
            "env": env,
            "agent": agent,
            "passed": True,
            "tool_errors": 0,
            "answer": "Order ORD-2026-4102 is eligible.",
            "seconds": 0.1,
        }

    monkeypatch.setattr(runtime, "query_agent", fake_query)

    result = asyncio.run(runtime.verify(tmp_path, "dev", scenario="store"))
    assert result["passed"] is False
    assert result["queries"]["order-ops-specialist"]["passed"] is True
    assert result["queries"]["support-assistant"]["passed"] is False
    assert any("expected term" in e for e in result["queries"]["support-assistant"]["errors"])
