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

"""The local-state guard: once Layer 0 exports ``tfstate_bucket_name``, nudge off local state.

``doctor`` warns, ``plan`` / ``deploy --dry-run`` print a warning, and ``apply`` / ``deploy`` refuse
units other than ``shared/layer-0-cicd`` unless ``--allow-local-state`` (all offline, Terragrunt mocked).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from esmeralda import cli
from esmeralda.ops import build, deploy, envfile, infra, repo, state

BUCKET = "demo-cicd-tfstate"
MIGRATE = f"esmeralda state migrate --bucket {BUCKET} --write-env"
ADD_PLAN = {"resource_changes": [{"address": "google_x.y", "change": {"actions": ["create"]}}]}

ENV_YAML = """
locals {
  environment   = "dev"
  state_project = ""
  state_bucket  = ""
  gateways = {
    enabled    = []
    default    = "direct"
    host_rules = {}
  }
}
"""


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "isolated-env"))
    monkeypatch.delenv(repo.STATE_BUCKET_VAR, raising=False)
    monkeypatch.delenv(build.CICD_DIR_ENV, raising=False)


def _tfstate(outputs: dict | None = None, resources: int = 1) -> str:
    return json.dumps(
        {
            "version": 4,
            "outputs": {k: {"value": v, "type": "string"} for k, v in (outputs or {}).items()},
            "resources": [{"mode": "managed", "type": "t", "name": f"r{i}", "instances": []} for i in range(resources)],
        }
    )


def _l0_state(root: Path) -> Path:
    return repo.state_path(root, state.LAYER0_ENV, state.LAYER0_UNIT)


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    live = root / "infrastructure" / "live"
    (live / "dev").mkdir(parents=True)
    (live / "root.hcl").write_text("# root\n")
    (live / "dev" / "env.yaml").write_text(ENV_YAML)
    (live / "shared" / "layer-0-cicd").mkdir(parents=True)
    (live / "shared" / "layer-0-cicd" / "terragrunt.hcl").write_text("# layer 0\n")
    for unit in ("layer-1-projects", "layer-5-workloads/entrypoint"):
        (live / "dev" / unit).mkdir(parents=True)
        (live / "dev" / unit / "terragrunt.hcl").write_text("# unit\n")
    l0 = _l0_state(root)
    l0.parent.mkdir(parents=True, exist_ok=True)
    l0.write_text(_tfstate({"cicd_project_id": "demo-cicd", "tfstate_bucket_name": BUCKET}, 4))
    monkeypatch.setenv(repo.REPO_ENV_VAR, str(root))
    return root


@pytest.fixture
def terragrunt(monkeypatch: pytest.MonkeyPatch) -> list[tuple[list[str], Path]]:
    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd, *, cwd, timeout, what):
        calls.append((cmd, Path(cwd)))
        if "show" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(ADD_PLAN), "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(repo, "run", fake_run)
    return calls


def _verbs(calls: list[tuple[list[str], Path]]) -> list[str]:
    return [verb for cmd, _ in calls for verb in ("plan", "apply") if verb in cmd]


# ------------------------------------------------------------------------------------------
# detection
# ------------------------------------------------------------------------------------------


def test_pending_bucket_only_while_local_and_layer0_has_the_output(checkout, monkeypatch):
    assert state.pending_migration_bucket(checkout, "dev") == BUCKET
    monkeypatch.setenv(repo.STATE_BUCKET_VAR, BUCKET)
    assert state.pending_migration_bucket(checkout, "dev") is None  # already on GCS


def test_pending_bucket_none_without_or_with_unreadable_layer0_state(checkout):
    _l0_state(checkout).write_text("{not json")
    assert state.pending_migration_bucket(checkout, "dev") is None
    _l0_state(checkout).write_text(_tfstate({"cicd_project_id": "demo-cicd"}))
    assert state.pending_migration_bucket(checkout, "dev") is None
    _l0_state(checkout).unlink()
    assert state.pending_migration_bucket(checkout, "dev") is None


def test_layer0_is_exempt_by_path_or_short_name():
    assert all(state.is_layer0(name) for name in ("shared/layer-0-cicd", "layer-0-cicd", "/layer-0-cicd/"))
    assert not state.is_layer0("layer-1-projects") and not state.is_layer0(None)


# ------------------------------------------------------------------------------------------
# doctor
# ------------------------------------------------------------------------------------------


def test_doctor_check_warns_with_the_migrate_command(checkout):
    check = state.doctor_check(checkout, "dev")
    assert check["name"] == "state_backend" and check["status"] == "warn" and check["required"] is False
    assert BUCKET in check["detail"]
    assert MIGRATE in check["action"]


def test_doctor_check_green_on_gcs_and_on_local_before_layer0(checkout, monkeypatch):
    monkeypatch.setenv(repo.STATE_BUCKET_VAR, BUCKET)
    check = state.doctor_check(checkout, "dev")
    assert check["status"] == "ok" and f"gs://{BUCKET}" in check["detail"] and "action" not in check

    monkeypatch.delenv(repo.STATE_BUCKET_VAR)
    _l0_state(checkout).unlink()
    check = state.doctor_check(checkout, "dev")
    assert check["status"] == "ok" and "local backend" in check["detail"] and "action" not in check


def test_doctor_output_shows_the_warning_and_the_next_command(checkout, monkeypatch, capsys):
    monkeypatch.setattr(repo, "which", lambda name: None)
    monkeypatch.setattr(repo, "_which_outside_venv", lambda name: None)
    monkeypatch.setattr(repo, "_check_adc", lambda root: (True, "ADC token available"))
    monkeypatch.setattr(repo, "_check_uv_lock", lambda root: (True, "uv.lock ok"))
    data = repo.doctor(checkout, "dev")
    row = next(c for c in data["checks"] if c["name"] == "state_backend")
    assert row["status"] == "warn"
    human = cli._format_doctor(data)
    assert "⚠️ state_backend" in human
    assert f"👉 Move Terraform state to GCS: {MIGRATE}" in human


# ------------------------------------------------------------------------------------------
# apply
# ------------------------------------------------------------------------------------------


def test_apply_refuses_before_any_terragrunt_call(checkout, terragrunt, capsys):
    assert cli.main(["apply", "layer-1-projects", "--env", "dev"]) == 2
    out = capsys.readouterr().out
    assert "Refusing to apply dev/layer-1-projects with local Terraform state" in out
    assert MIGRATE in out and "--allow-local-state" in out
    assert "Plan dev/" not in out  # no misleading empty plan summary
    assert terragrunt == []

    assert cli.main(["apply", "entrypoint", "--env", "dev", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["refused"] is True and payload["local_state_guard"] is True and payload["exit_code"] == 2
    assert payload["state_bucket"] == BUCKET and payload["migrate_command"] == MIGRATE
    assert terragrunt == []


def test_apply_with_allow_local_state_plans_and_applies(checkout, terragrunt, capsys):
    assert cli.main(["apply", "layer-1-projects", "--env", "dev", "--allow-local-state"]) == 0
    assert "Applied dev/layer-1-projects" in capsys.readouterr().out
    assert _verbs(terragrunt) == ["plan", "apply"]


def test_apply_layer0_is_always_allowed_locally(checkout, terragrunt, capsys):
    assert cli.main(["apply", "layer-0-cicd", "--env", "dev"]) == 0
    capsys.readouterr()
    assert _verbs(terragrunt) == ["plan", "apply"]
    assert all(cwd.name == "layer-0-cicd" for _, cwd in terragrunt)


def test_apply_is_not_blocked_when_layer0_outputs_are_unreadable(checkout, terragrunt, capsys):
    _l0_state(checkout).write_text("{truncated")
    assert cli.main(["apply", "layer-1-projects", "--env", "dev"]) == 0
    capsys.readouterr()
    assert _verbs(terragrunt) == ["plan", "apply"]


def test_apply_is_not_blocked_on_the_gcs_backend(checkout, terragrunt, monkeypatch, capsys):
    monkeypatch.setenv(repo.STATE_BUCKET_VAR, BUCKET)
    assert cli.main(["apply", "layer-1-projects", "--env", "dev"]) == 0
    capsys.readouterr()
    assert _verbs(terragrunt) == ["plan", "apply"]


# ------------------------------------------------------------------------------------------
# plan
# ------------------------------------------------------------------------------------------


def test_plan_warns_on_stderr_but_runs(checkout, terragrunt, capsys):
    assert cli.main(["plan", "layer-1-projects", "--env", "dev", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["unit"] == "layer-1-projects"  # stdout stays clean JSON
    warning = [line for line in captured.err.splitlines() if line.strip()]
    assert len(warning) == 1 and MIGRATE in warning[0] and "--allow-local-state" in warning[0]
    assert _verbs(terragrunt) == ["plan"]


def test_plan_of_layer0_or_on_gcs_prints_no_warning(checkout, terragrunt, monkeypatch, capsys):
    assert cli.main(["plan", "layer-0-cicd", "--env", "dev"]) == 0
    assert MIGRATE not in capsys.readouterr().err
    monkeypatch.setenv(repo.STATE_BUCKET_VAR, BUCKET)
    assert cli.main(["plan", "layer-1-projects", "--env", "dev"]) == 0
    assert MIGRATE not in capsys.readouterr().err


# ------------------------------------------------------------------------------------------
# deploy
# ------------------------------------------------------------------------------------------


def test_deploy_stops_at_the_first_non_layer0_unit(checkout, terragrunt, capsys):
    assert cli.main(["deploy", "--layer", "0", "--layer", "1", "--env", "dev"]) == 2
    out = capsys.readouterr().out
    assert "⛔ refused" in out and MIGRATE in out and "+0 ~0 -0" not in out
    applied = [cwd.name for cmd, cwd in terragrunt if "apply" in cmd]
    assert applied == ["layer-0-cicd"]  # layer 0 still bootstraps locally


def test_deploy_with_allow_local_state_applies_every_unit(checkout, terragrunt, capsys):
    rc = cli.main(["deploy", "--layer", "1", "--env", "dev", "--allow-local-state", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["allow_local_state"] is True and data["steps"][0]["status"] == "applied"


def test_deploy_dry_run_warns_once_and_never_refuses(checkout, terragrunt):
    messages: list[str] = []
    opts = deploy.Options(progress=messages.append, dry_run=True)
    steps = deploy.plan_steps(checkout, "dev", layers=[0, 1])
    data = deploy.deploy(checkout, "dev", steps, opts)
    assert data["ok"] and MIGRATE in data["local_state_warning"]
    assert sum(MIGRATE in m for m in messages) == 1
    assert _verbs(terragrunt) == ["plan", "plan"]

    messages.clear()
    data = deploy.deploy(checkout, "dev", deploy.plan_steps(checkout, "dev", layers=[0]), opts)
    assert "local_state_warning" not in data and not any(MIGRATE in m for m in messages)


def test_parser_accepts_allow_local_state_on_apply_and_deploy():
    parser = cli._parser()
    assert parser.parse_args(["apply", "entrypoint", "--allow-local-state"]).allow_local_state is True
    assert parser.parse_args(["apply", "entrypoint"]).allow_local_state is False
    assert parser.parse_args(["deploy", "--layer", "1", "--allow-local-state"]).allow_local_state is True


def test_apply_unit_api_default_refuses_and_flag_overrides(checkout, terragrunt):
    refused = infra.apply_unit(checkout, "dev", "layer-1-projects")
    assert refused["refused"] and refused["local_state_guard"] and terragrunt == []
    applied = infra.apply_unit(checkout, "dev", "layer-1-projects", allow_local_state=True)
    assert applied["applied"] is True
