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

"""Offline unit tests for `esmeralda apigee status|sleep|wake`."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from esmeralda import cli
from esmeralda.ops import apigee, infra, repo, state
from esmeralda.ops.repo import OpsError, UnitState

REPO_ROOT = Path(__file__).resolve().parents[3]


def _fake_state(unit: str, *, deployed: bool, resources: int, outputs: dict | None = None) -> UnitState:
    return UnitState(unit, deployed, resources, outputs or {}, [])


def test_apigee_status_awake_asleep_not_deployed(monkeypatch):
    monkeypatch.setattr(apigee, "capability_order", lambda root, env: ["layer-5-workloads/apigee/capabilities/llm-gateway"])

    # Awake
    def fake_awake(root, env, unit):
        if unit == apigee.PLATFORM_UNIT:
            return _fake_state(
                unit,
                deployed=True,
                resources=14,
                outputs={"org_id": "organizations/test-org", "apigee_env_id": "organizations/test-org/environments/esmeralda-dev", "apigee_env_name": "esmeralda-dev"},
            )
        return _fake_state(unit, deployed=True, resources=4)

    monkeypatch.setattr(repo, "unit_state", fake_awake)
    st = apigee.apigee_status(REPO_ROOT, "dev")
    assert st["state"] == "awake"
    assert st["deployed_capabilities"] == 1

    # Asleep
    def fake_asleep(root, env, unit):
        if unit == apigee.PLATFORM_UNIT:
            return _fake_state(
                unit,
                deployed=True,
                resources=9,
                outputs={"org_id": "organizations/test-org", "apigee_env_id": None, "apigee_env_name": "esmeralda-dev"},
            )
        return _fake_state(unit, deployed=False, resources=0)

    monkeypatch.setattr(repo, "unit_state", fake_asleep)
    st = apigee.apigee_status(REPO_ROOT, "dev")
    assert st["state"] == "asleep"
    assert st["deployed_capabilities"] == 0

    # Not deployed
    monkeypatch.setattr(repo, "unit_state", lambda root, env, unit: _fake_state(unit, deployed=False, resources=0))
    st = apigee.apigee_status(REPO_ROOT, "dev")
    assert st["state"] == "not_deployed"


def test_sleep_refuses_prd_by_default():
    with pytest.raises(OpsError, match="refuses --env prd"):
        apigee.sleep(REPO_ROOT, "prd")


def test_sleep_destroys_capabilities_in_reverse_and_sleeps_platform(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "local_state_refusal", lambda root, env, unit: None)
    monkeypatch.setattr(
        apigee,
        "capability_order",
        lambda root, env: [
            "layer-5-workloads/apigee/capabilities/cross-cloud",
            "layer-5-workloads/apigee/capabilities/partner-mcp",
        ],
    )
    monkeypatch.setattr(repo, "unit_state", lambda root, env, unit: _fake_state(unit, deployed=True, resources=3))

    calls: list[tuple[str, list[str]]] = []

    def fake_run(cmd, *, cwd, timeout, what):
        calls.append((what, list(cmd)))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    plan_rel = ".esmeralda/plans/dev/apigee-platform.tfplan"
    plan_abs = tmp_path / plan_rel
    plan_abs.parent.mkdir(parents=True, exist_ok=True)
    plan_abs.write_text("dummy")

    seen_extra: list[tuple[str, ...]] = []

    def fake_plan(root, env, unit, *, timeout=900.0, extra_args=(), **kwargs):
        seen_extra.append(tuple(extra_args))
        return {
            "env": env,
            "unit": unit,
            "counts": {"destroy": 4},
            "resources": [
                "- google_apigee_environment.env[0]",
                "- google_apigee_envgroup_attachment.env_to_group[0]",
                "- google_apigee_instance_attachment.env_to_instance[0]",
                "- google_apigee_target_server.entrypoint[0]",
            ],
            "plan_file": plan_rel,
        }

    monkeypatch.setattr(repo, "run", fake_run)
    monkeypatch.setattr(infra, "plan_unit", fake_plan)
    monkeypatch.setattr(repo, "env_dir", lambda root, env: REPO_ROOT / "infrastructure" / "live" / env)
    monkeypatch.setattr(repo, "governance_block", lambda root, env: {"apigee": {"enabled": True}})
    monkeypatch.setattr(repo, "unit_dir", lambda root, env, unit: tmp_path)

    res = apigee.sleep(tmp_path, "dev", progress=lambda _: None)
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert seen_extra == [("-var=environment_enabled=false",)]
    # Capabilities destroyed in reverse order: partner-mcp BEFORE cross-cloud, then platform apply
    assert [w for w, _ in calls] == [
        "terragrunt destroy (layer-5-workloads/apigee/capabilities/partner-mcp)",
        "terragrunt destroy (layer-5-workloads/apigee/capabilities/cross-cloud)",
        "terragrunt apply (layer-5-workloads/apigee/platform)",
    ]


def test_sleep_refuses_if_plan_would_destroy_org_or_instance(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "local_state_refusal", lambda root, env, unit: None)
    monkeypatch.setattr(apigee, "capability_order", lambda root, env: [])
    monkeypatch.setattr(repo, "env_dir", lambda root, env: REPO_ROOT / "infrastructure" / "live" / env)
    monkeypatch.setattr(repo, "governance_block", lambda root, env: {"apigee": {"enabled": True}})

    plan_rel = ".esmeralda/plans/dev/apigee-platform.tfplan"
    plan_abs = tmp_path / plan_rel
    plan_abs.parent.mkdir(parents=True, exist_ok=True)
    plan_abs.write_text("dummy")

    def fake_plan(root, env, unit, *, timeout=900.0, extra_args=(), **kwargs):
        return {
            "env": env,
            "unit": unit,
            "counts": {"destroy": 2},
            "resources": [
                "- google_apigee_environment.env[0]",
                "- google_apigee_instance.instance[0]",
            ],
            "plan_file": plan_rel,
        }

    run_called = []
    monkeypatch.setattr(infra, "plan_unit", fake_plan)
    monkeypatch.setattr(repo, "run", lambda *a, **kw: run_called.append(a))

    res = apigee.sleep(tmp_path, "dev", progress=lambda _: None)
    assert res["ok"] is False
    assert res["exit_code"] == 2
    assert res["steps"][-1]["status"] == "refused"
    assert "- google_apigee_instance.instance[0]" in res["steps"][-1]["unsafe_resources"]
    assert not run_called, "apply must never run when unsafe platform destroys are planned"


def test_wake_applies_platform_then_capabilities_in_order(monkeypatch):
    monkeypatch.setattr(state, "local_state_refusal", lambda root, env, unit: None)
    monkeypatch.setattr(
        apigee,
        "capability_order",
        lambda root, env: [
            "layer-5-workloads/apigee/capabilities/cross-cloud",
            "layer-5-workloads/apigee/capabilities/partner-mcp",
        ],
    )

    applied: list[tuple[str, tuple[str, ...]]] = []

    def fake_apply(root, env, unit, *, allow_destroy=False, extra_args=(), **kwargs):
        assert allow_destroy is False
        applied.append((unit, tuple(extra_args)))
        return {"applied": True, "refused": False, "exit_code": 0, "counts": {"add": 2}}

    monkeypatch.setattr(infra, "apply_unit", fake_apply)

    res = apigee.wake(REPO_ROOT, "dev", progress=lambda _: None)
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert applied == [
        ("layer-5-workloads/apigee/platform", ("-var=environment_enabled=true",)),
        ("layer-5-workloads/apigee/capabilities/cross-cloud", ()),
        ("layer-5-workloads/apigee/capabilities/partner-mcp", ()),
    ]


def test_cli_apigee_status_json(monkeypatch, capsys):
    monkeypatch.setattr(
        apigee,
        "apigee_status",
        lambda root, env: {
            "env": env,
            "apigee_enabled": True,
            "billing_type": "PAYG",
            "environment_type": "INTERMEDIATE",
            "state": "asleep",
            "org_id": "organizations/test-org",
            "apigee_env_name": "esmeralda-dev",
            "apigee_env_id": None,
            "platform_resources": 9,
            "capabilities": [],
            "deployed_capabilities": 0,
            "note": "asleep",
        },
    )
    rc = cli.main(["apigee", "status", "--env", "dev", "--repo", str(REPO_ROOT), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "asleep"
