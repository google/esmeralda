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

"""Offline unit tests for ``esmeralda state status|migrate`` and GCS-aware ops readers."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

from esmeralda import cli
from esmeralda.ops import build, envfile, infra, repo, state
from esmeralda.ops.repo import OpsError


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never read the developer's real ~/.config/esmeralda/env or shell ESMERALDA_STATE_BUCKET."""
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "isolated-env"))
    monkeypatch.delenv(repo.STATE_BUCKET_VAR, raising=False)
    monkeypatch.delenv(repo.REPO_ENV_VAR, raising=False)


def _tfstate(outputs: dict | None = None, resources: int = 1) -> dict:
    return {
        "version": 4,
        "outputs": {k: {"value": v, "type": "string", "sensitive": False} for k, v in (outputs or {}).items()},
        "resources": [{"mode": "managed", "type": "google_storage_bucket", "name": f"r{i}"} for i in range(resources)],
    }


def _env_yaml(env: str, *, state_bucket: str = "") -> str:
    return (
        "locals {\n"
        f'  environment   = "{env}"\n'
        '  state_project = ""\n'
        f'  state_bucket  = "{state_bucket}"\n'
        "}\n"
    )


@pytest.fixture
def state_checkout(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    live = root / "infrastructure" / "live"
    live.mkdir(parents=True)
    (live / "root.hcl").write_text("# root\n")

    layout = {
        "shared": {
            "layer-0-cicd": _tfstate(
                {"cicd_project_id": "demo-cicd", "tfstate_bucket_name": "demo-cicd-tfstate"},
                resources=4,
            ),
        },
        "dev": {
            "layer-1-projects": _tfstate({"cx_agents_project_id": "demo-cx"}, resources=6),
            "layer-2-networking": _tfstate({"entrypoint_domain": "example.internal"}, resources=5),
            "layer-5-workloads/entrypoint": _tfstate({"ip_address": "10.0.1.3"}, resources=3),
            "layer-5-workloads/test-vm": None,  # no local state file
        },
        "prd": {
            "layer-1-projects": _tfstate({"cx_agents_project_id": "demo-prd-cx"}, resources=6),
        },
    }

    for env_name, unit_map in layout.items():
        (live / env_name).mkdir(parents=True, exist_ok=True)
        (live / env_name / "env.yaml").write_text(_env_yaml(env_name))
        for unit, doc in unit_map.items():
            udir = live / env_name / unit
            udir.mkdir(parents=True, exist_ok=True)
            (udir / "terragrunt.hcl").write_text('include "root" { path = find_in_parent_folders("root.hcl") }\n')
            if doc is not None:
                spath = live / ".local_states" / env_name / unit / "terraform.tfstate"
                spath.parent.mkdir(parents=True, exist_ok=True)
                spath.write_text(json.dumps(doc))
    return root


def _seed_local_cache(unit_dir: Path, backend_type: str = "local") -> None:
    meta = unit_dir / ".terragrunt-cache" / "abc" / "def" / ".terraform" / "terraform.tfstate"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(json.dumps({"version": 3, "backend": {"type": backend_type}}))


# ------------------------------------------------------------------------------------------
# bucket validation & resolution
# ------------------------------------------------------------------------------------------


def test_validate_bucket_name_accepts_valid_and_strips_gs_prefix() -> None:
    assert state.validate_bucket_name("demo-cicd-tfstate") == "demo-cicd-tfstate"
    assert state.validate_bucket_name("  gs://corp-tfstate-bucket/  ") == "corp-tfstate-bucket"
    assert state.validate_bucket_name("my.org_tfstate-01") == "my.org_tfstate-01"

    for bad in ("", "gs://", "ab", "UPPERCASE-bucket", "has space", "-leading", "trailing-", "a..b", "192.168.0.1"):
        with pytest.raises(OpsError):
            state.validate_bucket_name(bad)


def test_resolve_target_bucket_priority(state_checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Auto-discovery from layer-0-cicd local state when env var is unset
    bucket, src = state.resolve_target_bucket(state_checkout)
    assert bucket == "demo-cicd-tfstate"
    assert src == "shared/layer-0-cicd"

    # 2. User-local env file beats layer-0-cicd output
    ef = tmp_path / "envfile"
    ef.write_text("ESMERALDA_STATE_BUCKET=from-env-file-bucket\n")
    ef.chmod(0o600)
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(ef))
    bucket, src = state.resolve_target_bucket(state_checkout)
    assert bucket == "from-env-file-bucket"
    assert src == "env-file"

    # 3. Shell env var beats env file
    monkeypatch.setenv(repo.STATE_BUCKET_VAR, "from-shell-env-bucket")
    bucket, src = state.resolve_target_bucket(state_checkout)
    assert bucket == "from-shell-env-bucket"
    assert src == "env"

    # 4. Explicit --bucket beats everything (BYO corporate bucket)
    bucket, src = state.resolve_target_bucket(state_checkout, bucket="gs://corp-byo-tfstate")
    assert bucket == "corp-byo-tfstate"
    assert src == "--bucket"


def test_resolve_target_bucket_errors_when_no_source(state_checkout: Path) -> None:
    # Remove layer-0 local state so auto-discovery finds nothing
    repo.state_path(state_checkout, "shared", "layer-0-cicd").unlink()
    with pytest.raises(OpsError, match="No target GCS state bucket found"):
        state.resolve_target_bucket(state_checkout)


# ------------------------------------------------------------------------------------------
# state status
# ------------------------------------------------------------------------------------------


def test_state_status_local_and_gcs(state_checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local_info = state.state_status(state_checkout)
    assert local_info["backend"] == "local"
    assert local_info["env_var_configured"] is False
    assert local_info["layer0_tfstate_bucket"] == "demo-cicd-tfstate"
    assert local_info["total_units"] == 6
    assert local_info["local_state_count"] == 5
    assert local_info["non_empty_local_state_count"] == 5
    prefixes = [u["prefix"] for u in local_info["units"]]
    assert prefixes == [
        "shared/layer-0-cicd",
        "dev/layer-1-projects",
        "dev/layer-2-networking",
        "dev/layer-5-workloads/entrypoint",
        "dev/layer-5-workloads/test-vm",
        "prd/layer-1-projects",
    ]
    human = state.format_status(local_info)
    assert "local (" in human
    assert "demo-cicd-tfstate" in human

    monkeypatch.setenv(repo.STATE_BUCKET_VAR, "corp-byo-tfstate")
    gcs_info = state.state_status(state_checkout)
    assert gcs_info["backend"] == "gcs"
    assert gcs_info["bucket"] == "corp-byo-tfstate"
    assert gcs_info["env_var_configured"] is True
    assert gcs_info["env_var_source"] == "env"
    assert gcs_info["backend_display"] == "gcs (gs://corp-byo-tfstate)"
    assert gcs_info["units"][0]["remote_uri"] == "gs://corp-byo-tfstate/shared/layer-0-cicd/default.tfstate"


# ------------------------------------------------------------------------------------------
# state migrate: dry-run, safety guards, live migration, failure abort
# ------------------------------------------------------------------------------------------


def test_state_migrate_dry_run_performs_zero_mutations(state_checkout: Path, tmp_path: Path) -> None:
    backup_target = tmp_path / "backups" / "dryrun"
    called: list[list[str]] = []

    def fail_if_called(cmd, cwd, env, timeout, what):
        called.append(cmd)
        raise AssertionError("dry-run must never invoke subprocesses")

    res = state.migrate(
        state_checkout,
        dry_run=True,
        backup_dir=backup_target,
        runner=fail_if_called,
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["bucket"] == "demo-cicd-tfstate"
    assert res["bucket_source"] == "shared/layer-0-cicd"
    assert not backup_target.exists()
    assert called == []
    assert [s["prefix"] for s in res["steps"]] == [
        "shared/layer-0-cicd",
        "dev/layer-1-projects",
        "dev/layer-2-networking",
        "dev/layer-5-workloads/entrypoint",
        "prd/layer-1-projects",
    ]
    assert res["skipped_no_state"] == ["dev/layer-5-workloads/test-vm"]
    assert res["steps"][0]["target_uri"] == "gs://demo-cicd-tfstate/shared/layer-0-cicd/default.tfstate"
    assert res["env_line"] == "ESMERALDA_STATE_BUCKET=demo-cicd-tfstate"

    human = state.format_migrate(res)
    assert "dry run" in human
    assert "gs://demo-cicd-tfstate/shared/layer-0-cicd/default.tfstate" in human
    assert "ESMERALDA_STATE_BUCKET=demo-cicd-tfstate" in human


def test_state_migrate_refuses_backup_inside_repo_and_requires_yes(state_checkout: Path, tmp_path: Path) -> None:
    with pytest.raises(OpsError, match="inside the repository"):
        state.migrate(state_checkout, dry_run=True, backup_dir=state_checkout / "backups")

    with pytest.raises(OpsError, match="--yes"):
        state.migrate(state_checkout, dry_run=False, yes=False, backup_dir=tmp_path / "outside-backup")


def test_state_migrate_creates_backup_before_init_and_migrates_in_order(
    state_checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backup_dir = tmp_path / "external-backup"
    env_file_path = tmp_path / "esmeralda-env"
    env_file_path.write_text("ESMERALDA_BILLING_ACCOUNT=synthetic-billing\n")
    env_file_path.chmod(0o600)
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(env_file_path))

    # Pre-seed local .terragrunt-cache on layer-0-cicd so it runs only `-migrate-state`;
    # leave dev/layer-1-projects without cache so it runs local init first, then `-migrate-state`.
    _seed_local_cache(state_checkout / "infrastructure/live/shared/layer-0-cicd", "local")

    invocations: list[dict] = []

    def fake_runner(cmd: list[str], cwd: Path, env: dict[str, str], timeout: float, what: str):
        # Backup MUST already exist with mode 0700 and manifest.json before the very first command!
        assert backup_dir.is_dir()
        assert stat.S_IMODE(backup_dir.stat().st_mode) == 0o700
        assert (backup_dir / "manifest.json").is_file()
        invocations.append(
            {
                "cmd": cmd,
                "cwd": cwd.relative_to(state_checkout).as_posix(),
                "bucket_env": env.get(repo.STATE_BUCKET_VAR),
            }
        )
        return subprocess.CompletedProcess(cmd, 0, "Successfully configured the backend \"gcs\"!", "")

    res = state.migrate(
        state_checkout,
        bucket="corp-byo-tfstate",
        env="all",
        yes=True,
        write_env=True,
        backup_dir=backup_dir,
        runner=fake_runner,
        progress=lambda _msg: None,
    )
    assert res["ok"] is True
    assert res["exit_code"] == 0
    assert res["migrated"] == 5
    assert res["files_backed_up"] == 5
    assert res["env_file_written"] == str(env_file_path)

    # Verify backup contents and manifest
    manifest = json.loads((backup_dir / "manifest.json").read_text())
    assert manifest["target_bucket"] == "corp-byo-tfstate"
    assert len(manifest["files"]) == 5
    for entry in manifest["files"]:
        assert Path(entry["backup"]).is_file()
        assert stat.S_IMODE(Path(entry["backup"]).stat().st_mode) == 0o600

    # Verify layer-0-cicd (cached) ran only migrate-state with bucket set
    expected_migrate = [
        "terragrunt", "--non-interactive", "init", "-migrate-state", "-force-copy", "-input=false", "-no-color"
    ]
    assert invocations[0] == {
        "cmd": expected_migrate,
        "cwd": "infrastructure/live/shared/layer-0-cicd",
        "bucket_env": "corp-byo-tfstate",
    }
    # Verify dev/layer-1-projects (no cache) ran local init first (empty bucket), then migrate-state
    assert invocations[1] == {
        "cmd": ["terragrunt", "--non-interactive", "init", "-input=false", "-no-color"],
        "cwd": "infrastructure/live/dev/layer-1-projects",
        "bucket_env": "",
    }
    assert invocations[2] == {
        "cmd": expected_migrate,
        "cwd": "infrastructure/live/dev/layer-1-projects",
        "bucket_env": "corp-byo-tfstate",
    }

    # Verify env file preserved existing keys, added ESMERALDA_STATE_BUCKET, and kept chmod 600
    env_text = env_file_path.read_text()
    assert "ESMERALDA_BILLING_ACCOUNT=synthetic-billing" in env_text
    assert "ESMERALDA_STATE_BUCKET=corp-byo-tfstate" in env_text
    assert stat.S_IMODE(env_file_path.stat().st_mode) == 0o600

    # Verify local state files were preserved untouched
    assert repo.state_path(state_checkout, "shared", "layer-0-cicd").is_file()
    assert repo.state_path(state_checkout, "dev", "layer-1-projects").is_file()


def test_state_migrate_aborts_on_first_failure_and_preserves_local_state(
    state_checkout: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backup_dir = tmp_path / "backup-fail"
    env_file_path = tmp_path / "esmeralda-env"
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(env_file_path))

    for rel in (
        "infrastructure/live/shared/layer-0-cicd",
        "infrastructure/live/dev/layer-1-projects",
        "infrastructure/live/dev/layer-2-networking",
    ):
        _seed_local_cache(state_checkout / rel, "local")

    def failing_runner(cmd: list[str], cwd: Path, env: dict[str, str], timeout: float, what: str):
        if cwd.name == "layer-1-projects":
            return subprocess.CompletedProcess(cmd, 1, "", "Error: storage.objects.create denied")
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    res = state.migrate(
        state_checkout,
        yes=True,
        write_env=True,
        backup_dir=backup_dir,
        runner=failing_runner,
        progress=lambda _msg: None,
    )
    assert res["ok"] is False
    assert res["exit_code"] == 1
    assert res["migrated"] == 1
    assert [s["status"] for s in res["steps"]] == ["migrated", "failed", "pending", "pending", "pending"]
    assert "storage.objects.create denied" in res["steps"][1]["error"]
    # Env file must NOT be written on partial failure
    assert res["env_file_written"] is None
    assert not env_file_path.exists()
    # Backup and original local state remain intact
    assert (backup_dir / "manifest.json").is_file()
    assert repo.state_path(state_checkout, "dev", "layer-1-projects").is_file()


# ------------------------------------------------------------------------------------------
# GCS-aware ops readers (direct .local_states audit)
# ------------------------------------------------------------------------------------------


def test_gcs_backend_detection_and_ops_readers(state_checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Default: local backend reads .local_states directly
    assert repo.backend(state_checkout, "dev") == "local"
    assert repo.unit_state(state_checkout, "dev", "layer-1-projects").outputs["cx_agents_project_id"] == "demo-cx"
    assert build.cicd_outputs(state_checkout / build.CICD_UNIT)["cicd_project_id"] == "demo-cicd"

    # With ESMERALDA_STATE_BUCKET set: backend switches to gcs and skips stale local .local_states files!
    monkeypatch.setenv(repo.STATE_BUCKET_VAR, "demo-cicd-tfstate")
    assert repo.backend(state_checkout, "dev") == "gcs"
    assert repo.backend(state_checkout, "shared") == "gcs"

    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd: list[str], *, cwd: Path, timeout: float, what: str):
        calls.append((cmd, cwd))
        if cwd.name == "layer-0-cicd":
            payload = {"cicd_project_id": {"value": "remote-cicd", "sensitive": False}}
        else:
            payload = {"cx_agents_project_id": {"value": "remote-cx", "sensitive": False}}
        return subprocess.CompletedProcess(cmd, 0, "INFO log line\n" + json.dumps(payload), "")

    monkeypatch.setattr(repo, "run", fake_run)

    # unit_state reads remote outputs instead of stale local file
    st = repo.unit_state(state_checkout, "dev", "layer-1-projects")
    assert st.outputs["cx_agents_project_id"] == "remote-cx"

    # build.cicd_outputs reads remote outputs instead of stale local file
    outs = build.cicd_outputs(state_checkout / build.CICD_UNIT)
    assert outs["cicd_project_id"] == "remote-cicd"

    # build.resolve_cicd_dir uses this checkout directly without falling back to main checkout
    loc, from_main = build.resolve_cicd_dir(state_checkout)
    assert loc == state_checkout / build.CICD_UNIT
    assert from_main is False

    # infra.list_units layer=0 uses remote state
    l0 = infra.list_units(state_checkout, "dev", layer=0)
    assert l0["backend"] == "gcs"
    assert l0["units"][0]["unit"] == "shared/layer-0-cicd"
    assert l0["units"][0]["deployed"] is True
    assert len(calls) >= 3


# ------------------------------------------------------------------------------------------
# CLI wiring
# ------------------------------------------------------------------------------------------


def test_cli_state_status_and_migrate_dry_run(state_checkout: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(["state", "status", "--repo", str(state_checkout), "--json"])
    assert rc == 0
    st_data = json.loads(capsys.readouterr().out)
    assert st_data["backend"] == "local"
    assert st_data["layer0_tfstate_bucket"] == "demo-cicd-tfstate"

    rc = cli.main(["state", "migrate", "--dry-run", "--repo", str(state_checkout), "--json"])
    assert rc == 0
    mig_data = json.loads(capsys.readouterr().out)
    assert mig_data["dry_run"] is True
    assert mig_data["bucket"] == "demo-cicd-tfstate"
    assert len(mig_data["steps"]) == 5

    # Human output
    rc = cli.main(["state", "migrate", "--dry-run", "--env", "shared", "--repo", str(state_checkout)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "shared/layer-0-cicd" in out
    assert "ESMERALDA_STATE_BUCKET=demo-cicd-tfstate" in out

    # Live without --yes exits 2
    rc = cli.main(["state", "migrate", "--repo", str(state_checkout)])
    assert rc == 2
    assert "--yes" in capsys.readouterr().err


def test_ordered_units_respects_terragrunt_dependency_dag(tmp_path: Path) -> None:
    """Layer-5 dependencies migrate before dependents even when alphabetically later (e.g. platform < cross-cloud)."""
    root = tmp_path / "repo"
    live = root / "infrastructure" / "live"
    (live / "dev").mkdir(parents=True)
    (live / "root.hcl").write_text("# root\n")
    (live / "dev" / "env.yaml").write_text(_env_yaml("dev"))

    units = {
        "layer-1-projects": "",
        "layer-5-workloads/apigee/platform": (
            'dependency "projects" {\n  config_path = "../../../layer-1-projects"\n}\n'
        ),
        "layer-5-workloads/apigee/capabilities/cross-cloud": (
            'dependency "platform" {\n  config_path = "../../platform"\n}\n'
        ),
        "layer-5-workloads/entrypoint": (
            'dependency "direct" {\n  config_path = "../gateways/direct"\n}\n'
        ),
        "layer-5-workloads/gateways/direct": (
            'dependency "orders" {\n  config_path = "../../services/orders"\n}\n'
        ),
        "layer-5-workloads/services/orders": "",
    }
    for rel, body in units.items():
        udir = live / "dev" / rel
        udir.mkdir(parents=True, exist_ok=True)
        (udir / "terragrunt.hcl").write_text(body)

    ordered = state.ordered_units(root, "dev")
    assert ordered.index("layer-1-projects") == 0
    assert ordered.index("layer-5-workloads/apigee/platform") < ordered.index(
        "layer-5-workloads/apigee/capabilities/cross-cloud"
    )
    assert ordered.index("layer-5-workloads/services/orders") < ordered.index("layer-5-workloads/gateways/direct")
    assert ordered.index("layer-5-workloads/gateways/direct") < ordered.index("layer-5-workloads/entrypoint")
