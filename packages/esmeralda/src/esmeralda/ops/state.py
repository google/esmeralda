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

"""Terraform/Terragrunt state backend inspection and safe local-to-GCS migration.

Supports two workflows without committing real bucket or project IDs to the repository:

1. **Zero-to-one bootstrap (Layer 0 GCS bucket):** apply ``shared/layer-0-cicd`` with the default
   local backend to provision the hardened ``<cicd-project>-tfstate`` bucket, then run
   ``esmeralda state migrate`` (auto-discovers ``tfstate_bucket_name`` from layer-0 local state).
2. **BYO corporate state bucket:** pass ``--bucket <existing-bucket>`` (or set
   ``ESMERALDA_STATE_BUCKET=<existing-bucket>`` in ``~/.config/esmeralda/env``).

Live migrations always back up ``infrastructure/live/.local_states`` outside the repository
(default ``~/.config/esmeralda/state-backups/<UTC-timestamp>/``, mode ``0700``) before running
``terragrunt init -migrate-state -force-copy`` per unit in safe dependency order, and never delete
local state files automatically.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from esmeralda.ops import envfile, repo
from esmeralda.ops.repo import OpsError

DEFAULT_BACKUP_BASE = Path("~/.config/esmeralda/state-backups")
DEFAULT_TIMEOUT = 600.0
LAYER0_ENV = "shared"
LAYER0_UNIT = "layer-0-cicd"
LAYER0_BUCKET_OUTPUT = "tfstate_bucket_name"

_ENV_ORDER = {"shared": 0, "dev": 1, "prd": 2}
_FOUNDATION_ORDER = {
    "layer-0-cicd": 0,
    "layer-1-projects": 1,
    "layer-2-networking": 2,
    "layer-3-security": 3,
    "layer-4-governance": 4,
}
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$")
_IPV4_RE = re.compile(r"^\d+\.\d+\.\d+\.\d+$")

Runner = Callable[[list[str], Path, dict[str, str], float, str], subprocess.CompletedProcess[str]]


# ------------------------------------------------------------------------------------------
# bucket validation and resolution
# ------------------------------------------------------------------------------------------


def validate_bucket_name(raw: str) -> str:
    """Normalizes (strips ``gs://`` and trailing ``/``) and validates a GCS bucket name."""
    cleaned = raw.strip()
    if cleaned.startswith("gs://"):
        cleaned = cleaned[len("gs://") :]
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        raise OpsError("GCS state bucket name cannot be empty.")
    if not _BUCKET_RE.match(cleaned) or ".." in cleaned or _IPV4_RE.match(cleaned):
        raise OpsError(
            f"Invalid GCS bucket name {raw!r}: must be 3-63 lowercase letters, digits, hyphens, "
            "underscores, or dots, starting and ending with a letter or digit."
        )
    return cleaned


def layer0_tfstate_bucket(root: Path) -> str | None:
    """Reads ``tfstate_bucket_name`` from the local ``shared/layer-0-cicd`` state file, if present."""
    path = repo.state_path(root, LAYER0_ENV, LAYER0_UNIT)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    parsed = repo.parse_state(LAYER0_UNIT, data)
    raw = parsed.outputs.get(LAYER0_BUCKET_OUTPUT)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def resolve_target_bucket(
    root: Path,
    *,
    bucket: str | None = None,
    env: str = "all",
    environ: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Resolves ``(bucket_name, source)`` for migration.

    Priority: explicit ``--bucket`` > ``ESMERALDA_STATE_BUCKET`` (env or ``~/.config/esmeralda/env``)
    > ``shared/layer-0-cicd`` local output ``tfstate_bucket_name`` > ``env.yaml`` ``state_bucket``.
    """
    if bucket is not None and bucket.strip():
        return validate_bucket_name(bucket), "--bucket"

    from_env, src = repo.state_bucket(root, env=None, environ=environ)
    if from_env:
        return validate_bucket_name(from_env), src

    from_l0 = layer0_tfstate_bucket(root)
    if from_l0:
        return validate_bucket_name(from_l0), f"{LAYER0_ENV}/{LAYER0_UNIT}"

    candidate_envs = select_environments(root, env)
    for candidate in candidate_envs:
        from_yaml, yaml_src = repo.state_bucket(root, env=candidate, environ=environ)
        if from_yaml:
            return validate_bucket_name(from_yaml), f"{candidate}/{yaml_src}"

    raise OpsError(
        "No target GCS state bucket found. Either:\n"
        "  1. Deploy Layer 0 first (`esmeralda deploy --layer 0`) so `shared/layer-0-cicd` exports "
        "`tfstate_bucket_name`, then re-run `esmeralda state migrate`; or\n"
        "  2. Pass an existing BYO GCS bucket with `--bucket <name>` (or set "
        f"`{repo.STATE_BUCKET_VAR}=<name>` in `{envfile.env_file_path()}`)."
    )


# ------------------------------------------------------------------------------------------
# local-state guard (nudge off local state once Layer 0 has created the bucket)
# ------------------------------------------------------------------------------------------

LAYER0_LABEL = f"{LAYER0_ENV}/{LAYER0_UNIT}"
ALLOW_LOCAL_STATE_FLAG = "--allow-local-state"


def is_layer0(unit: str | None) -> bool:
    """Whether ``unit`` (path or short name) is the shared Layer 0 unit, which always bootstraps locally."""
    return (unit or "").strip().strip("/") in (LAYER0_UNIT, LAYER0_LABEL)


def migrate_command(bucket: str) -> str:
    return f"esmeralda state migrate --bucket {bucket} --write-env"


def pending_migration_bucket(root: Path, env: str, *, environ: dict[str, str] | None = None) -> str | None:
    """Layer 0's ``tfstate_bucket_name`` when ``env`` still uses the local backend, else ``None``.

    Cheap and offline: reads ``ESMERALDA_STATE_BUCKET`` / ``env.yaml`` and the local Layer 0 state
    file only (no Terragrunt call). Anything unreadable returns ``None`` so callers never block on it.
    """
    try:
        configured, _ = repo.state_bucket(root, env, environ=environ)
        if configured:
            return None
        return layer0_tfstate_bucket(root)
    except (OpsError, OSError, ValueError):
        return None


def local_state_refusal(root: Path, env: str, unit: str) -> dict[str, Any] | None:
    """The refusal ``apply`` returns for ``unit`` while local state is still in use, or ``None``.

    Layer 0 is exempt: it is applied locally to create the bucket in the first place.
    """
    if is_layer0(unit):
        return None
    bucket = pending_migration_bucket(root, env)
    if not bucket:
        return None
    return {
        "env": env,
        "unit": unit,
        "applied": False,
        "refused": True,
        "exit_code": 2,
        "local_state_guard": True,
        "state_bucket": bucket,
        "migrate_command": migrate_command(bucket),
        "reason": (
            f"Refusing to apply {env}/{unit} with local Terraform state: Layer 0 already created the GCS state "
            f"bucket {bucket}. Move the state there first: `{migrate_command(bucket)}` (preview with --dry-run, "
            f"then run it with --yes). Pass {ALLOW_LOCAL_STATE_FLAG} to apply with local state anyway."
        ),
    }


def local_state_warning(root: Path, env: str, unit: str | None = None) -> str | None:
    """One-line warning for read-only commands (``plan``, ``deploy --dry-run``), or ``None``."""
    if unit is not None and is_layer0(unit):
        return None
    bucket = pending_migration_bucket(root, env)
    if not bucket:
        return None
    return (
        f"⚠️  {env} uses local Terraform state although Layer 0 created the GCS state bucket {bucket}: run "
        f"`{migrate_command(bucket)}` before applying (apply/deploy refuse without {ALLOW_LOCAL_STATE_FLAG})."
    )


def doctor_check(root: Path, env: str) -> dict[str, Any]:
    """``esmeralda doctor`` row for the state backend: warns while Layer 0's bucket is unused."""
    try:
        configured, source = repo.state_bucket(root, env)
    except (OpsError, OSError, ValueError):
        configured, source = "", "none"
    if configured:
        return {
            "name": "state_backend",
            "status": "ok",
            "required": False,
            "detail": f"remote GCS backend gs://{configured} (from {source})",
        }
    bucket = pending_migration_bucket(root, env)
    if bucket:
        return {
            "name": "state_backend",
            "status": "warn",
            "required": False,
            "detail": (
                f"local backend, but Layer 0 created the GCS state bucket {bucket}: apply/deploy refuse "
                f"units other than {LAYER0_LABEL} until the state is migrated"
            ),
            "action": f"Move Terraform state to GCS: {migrate_command(bucket)} (preview with --dry-run, then --yes)",
        }
    return {
        "name": "state_backend",
        "status": "ok",
        "required": False,
        "detail": (
            f"local backend ({repo.LIVE}/.local_states); no Layer 0 {LAYER0_BUCKET_OUTPUT} in this checkout's "
            f"local state yet (after applying {LAYER0_LABEL}, run `esmeralda state migrate`)"
        ),
    }


# ------------------------------------------------------------------------------------------
# unit discovery and ordering
# ------------------------------------------------------------------------------------------


def select_environments(root: Path, env: str = "all") -> list[str]:
    """Environments to inspect or migrate, ordered ``shared`` -> ``dev`` -> ``prd`` -> others."""
    known = repo.environments(root)
    if env == "all":
        return sorted(known, key=lambda name: (_ENV_ORDER.get(name, 99), name))
    repo.env_dir(root, env)
    return [env]


def ordered_units(root: Path, env: str) -> list[str]:
    """Units of ``env`` in safe dependency order (foundations 0..4 first, then layer 5 by DAG depth).

    Migrating dependencies before dependents prevents Terragrunt from auto-initializing an
    unmigrated dependency against GCS with an empty state while resolving ``dependency`` blocks.
    """
    from esmeralda.ops import infra

    found = repo.units(root, env)
    inside = set(found)
    deps = {u: [d for d in infra.unit_dependencies(root, env, u) if d in inside and d != u] for u in found}
    depth: dict[str, int] = {}

    def level(unit: str, seen: tuple[str, ...] = ()) -> int:
        if unit in depth:
            return depth[unit]
        if unit in seen:
            raise OpsError(f"Dependency cycle in {env}: {' -> '.join((*seen, unit))}")
        depth[unit] = 1 + max((level(d, (*seen, unit)) for d in deps[unit]), default=-1)
        return depth[unit]

    return sorted(found, key=lambda u: (_FOUNDATION_ORDER.get(u, 50), level(u), u))


def _local_state_resources(path: Path) -> int | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OpsError(f"Unreadable local state file {path}: {exc}") from exc
    return repo.parse_state(path.parent.name, data).resources


def _cache_backend_type(unit_dir: Path) -> str | None:
    """The Terraform backend type recorded in ``.terragrunt-cache/*/*/.terraform/terraform.tfstate``."""
    cache_root = unit_dir / ".terragrunt-cache"
    if not cache_root.is_dir():
        return None
    candidates = sorted(
        cache_root.rglob(".terraform/terraform.tfstate"),
        key=lambda p: p.stat().st_mtime if p.is_file() else 0.0,
        reverse=True,
    )
    for state_meta in candidates:
        try:
            doc = json.loads(state_meta.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        backend_type = (doc.get("backend") or {}).get("type")
        if isinstance(backend_type, str) and backend_type:
            return backend_type
    return None


def _remote_uri(bucket: str, prefix: str) -> str:
    return f"gs://{bucket}/{prefix}/default.tfstate"


# ------------------------------------------------------------------------------------------
# status
# ------------------------------------------------------------------------------------------


def state_status(
    root: Path,
    *,
    env: str = "all",
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Current state backend configuration and discovered units with local state files."""
    envs = select_environments(root, env)
    env_var_origin = envfile.source(repo.STATE_BUCKET_VAR, environ=environ)
    env_bucket, env_bucket_source = repo.state_bucket(root, env=None, environ=environ)
    l0_bucket = layer0_tfstate_bucket(root)

    # Active backend per selected env (and overall summary).
    env_backends: dict[str, dict[str, Any]] = {}
    for name in envs:
        bname, bsrc = repo.state_bucket(root, env=name, environ=environ)
        env_backends[name] = {
            "backend": "gcs" if bname else "local",
            "bucket": bname or None,
            "source": bsrc,
        }

    if env_bucket:
        active_backend = "gcs"
        active_bucket: str | None = env_bucket
        active_source = env_bucket_source
    else:
        yaml_buckets = [v["bucket"] for v in env_backends.values() if v["bucket"]]
        if yaml_buckets and len(set(yaml_buckets)) == 1 and len(yaml_buckets) == len(envs):
            active_backend = "gcs"
            active_bucket = yaml_buckets[0]
            active_source = "env.yaml"
        else:
            active_backend = "local"
            active_bucket = None
            active_source = "default"

    unit_rows: list[dict[str, Any]] = []
    for env_name in envs:
        env_b = env_backends[env_name]["bucket"] or l0_bucket
        for unit in ordered_units(root, env_name):
            prefix = f"{env_name}/{unit}"
            spath = repo.state_path(root, env_name, unit)
            exists = spath.is_file()
            resources = _local_state_resources(spath) if exists else None
            unit_rows.append(
                {
                    "env": env_name,
                    "unit": unit,
                    "prefix": prefix,
                    "local_state_exists": exists,
                    "local_state_path": spath.relative_to(root).as_posix(),
                    "resources": resources,
                    "remote_uri": _remote_uri(env_b, prefix) if env_b else None,
                }
            )

    local_units = [u for u in unit_rows if u["local_state_exists"]]
    return {
        "backend": active_backend,
        "backend_display": f"gcs (gs://{active_bucket})" if active_bucket else f"local ({repo.LIVE}/.local_states)",
        "bucket": active_bucket,
        "bucket_source": active_source,
        "env_var": repo.STATE_BUCKET_VAR,
        "env_var_configured": env_var_origin != "missing",
        "env_var_source": env_var_origin,
        "env_file": str(envfile.env_file_path(environ)),
        "layer0_tfstate_bucket": l0_bucket,
        "environments": env_backends,
        "units": unit_rows,
        "total_units": len(unit_rows),
        "local_state_count": len(local_units),
        "non_empty_local_state_count": sum(1 for u in local_units if (u["resources"] or 0) > 0),
    }


# ------------------------------------------------------------------------------------------
# backup and migration
# ------------------------------------------------------------------------------------------


def default_backup_dir(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return DEFAULT_BACKUP_BASE.expanduser() / stamp


def _validate_backup_dir(root: Path, backup_dir: Path) -> Path:
    resolved_root = root.resolve()
    resolved_backup = backup_dir.expanduser().resolve()
    if resolved_backup == resolved_root or resolved_root in resolved_backup.parents:
        raise OpsError(
            f"Refusing to write state backup inside the repository ({resolved_backup}). "
            f"Use a directory outside the repo (default: {DEFAULT_BACKUP_BASE}/<timestamp>)."
        )
    return resolved_backup


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_local_states(
    root: Path,
    items: list[dict[str, Any]],
    backup_dir: Path,
    *,
    bucket: str,
) -> dict[str, Any]:
    """Copies every planned local state file into ``backup_dir`` (mode ``0700``) outside the repo."""
    target_dir = _validate_backup_dir(root, backup_dir)
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    try:
        target_dir.parent.chmod(0o700)
    except OSError:
        pass
    target_dir.mkdir(parents=True, exist_ok=True)
    target_dir.chmod(0o700)

    entries: list[dict[str, Any]] = []
    for item in items:
        src = root / item["local_state_path"]
        if not src.is_file():
            raise OpsError(f"Expected local state file missing before backup: {src}")
        rel = Path(item["local_state_path"])
        dest = target_dir / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
        dest.chmod(0o600)
        if dest.stat().st_size != src.stat().st_size:
            raise OpsError(f"Backup size mismatch for {rel}: aborting before modifying state")
        entries.append(
            {
                "prefix": item["prefix"],
                "source": item["local_state_path"],
                "backup": str(dest),
                "bytes": dest.stat().st_size,
                "sha256": _sha256(dest),
            }
        )
        # Copy Terraform's local .backup sidecar if one exists next to terraform.tfstate.
        sidecar = src.with_name(f"{src.name}.backup")
        if sidecar.is_file():
            sidecar_dest = dest.with_name(f"{dest.name}.backup")
            shutil.copy2(sidecar, sidecar_dest)
            sidecar_dest.chmod(0o600)

    manifest_path = target_dir / "manifest.json"
    manifest = {
        "created_at_utc": datetime.now(UTC).isoformat(),
        "repo": str(root.resolve()),
        "target_bucket": bucket,
        "files": entries,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    manifest_path.chmod(0o600)
    return {
        "backup_dir": str(target_dir),
        "manifest": str(manifest_path),
        "files_backed_up": len(entries),
    }


def _default_runner(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    what: str,
) -> subprocess.CompletedProcess[str]:
    if not repo.which(cmd[0]):
        raise OpsError(f"{cmd[0]} not found on PATH: {repo.INSTALL_HINTS.get(cmd[0], f'install {cmd[0]}')}")
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"{what} timed out after {timeout:.0f}s in {cwd}") from exc


def _default_progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def migrate(
    root: Path,
    *,
    bucket: str | None = None,
    env: str = "all",
    dry_run: bool = False,
    yes: bool = False,
    write_env: bool = False,
    backup_dir: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    progress: Callable[[str], None] = _default_progress,
    runner: Runner = _default_runner,
    environ: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Migrates local ``.local_states`` units to the GCS state bucket via ``terragrunt init -migrate-state``.

    * ``dry_run=True``: returns the exact ordered plan with zero filesystem, subprocess, or env mutations.
    * Live mode requires ``yes=True``, backs up all local states outside the repo first, migrates
      ``shared/layer-0-cicd`` -> ``dev/*`` -> ``prd/*``, stops on the first failure (leaving local state
      and the backup intact), and prints (or with ``write_env=True`` writes) the
      ``ESMERALDA_STATE_BUCKET=<bucket>`` entry for ``~/.config/esmeralda/env``.
    """
    target_bucket, bucket_source = resolve_target_bucket(root, bucket=bucket, env=env, environ=environ)
    envs = select_environments(root, env)
    planned_backup = _validate_backup_dir(root, Path(backup_dir) if backup_dir else default_backup_dir())
    env_file = envfile.env_file_path(environ)
    env_line = f"{repo.STATE_BUCKET_VAR}={target_bucket}"

    plan_items: list[dict[str, Any]] = []
    skipped_no_state: list[str] = []
    for env_name in envs:
        for unit in ordered_units(root, env_name):
            prefix = f"{env_name}/{unit}"
            spath = repo.state_path(root, env_name, unit)
            if not spath.is_file():
                skipped_no_state.append(prefix)
                continue
            udir = repo.unit_dir(root, env_name, unit)
            cache_backend = _cache_backend_type(udir)
            # When .terragrunt-cache is absent, Terraform has no .terraform/terraform.tfstate recording the
            # local backend and `init -migrate-state` would silently create an empty GCS state. Running a
            # local `init` first binds the cache to the existing local state file before migrating.
            needs_local_init = cache_backend is None
            migrate_cmd = repo.terragrunt_cmd("init", "-migrate-state", "-force-copy", "-input=false", "-no-color")
            commands: list[list[str]] = []
            if needs_local_init:
                commands.append(repo.terragrunt_cmd("init", "-input=false", "-no-color"))
            commands.append(migrate_cmd)
            plan_items.append(
                {
                    "env": env_name,
                    "unit": unit,
                    "prefix": prefix,
                    "unit_dir": udir.relative_to(root).as_posix(),
                    "local_state_path": spath.relative_to(root).as_posix(),
                    "target_uri": _remote_uri(target_bucket, prefix),
                    "resources": _local_state_resources(spath),
                    "cache_backend": cache_backend,
                    "needs_local_init": needs_local_init,
                    "commands": [" ".join(c) for c in commands],
                    "status": "dry-run" if dry_run else "pending",
                }
            )

    if dry_run:
        return {
            "ok": True,
            "exit_code": 0,
            "dry_run": True,
            "bucket": target_bucket,
            "bucket_source": bucket_source,
            "env": env,
            "environments": envs,
            "backup_dir": str(planned_backup),
            "env_file": str(env_file),
            "env_line": env_line,
            "write_env": write_env,
            "steps": plan_items,
            "skipped_no_state": skipped_no_state,
            "migrated": 0,
        }

    if not yes:
        raise OpsError(
            f"Refusing to migrate {len(plan_items)} unit(s) to gs://{target_bucket} without --yes. "
            "Inspect the migration plan with `esmeralda state migrate --dry-run` first, then re-run with `--yes`."
        )

    if not plan_items:
        written_path = (
            str(envfile.set_key(repo.STATE_BUCKET_VAR, target_bucket, path=env_file)) if write_env else None
        )
        return {
            "ok": True,
            "exit_code": 0,
            "dry_run": False,
            "bucket": target_bucket,
            "bucket_source": bucket_source,
            "env": env,
            "environments": envs,
            "backup_dir": None,
            "files_backed_up": 0,
            "env_file": str(env_file),
            "env_file_written": written_path,
            "env_line": env_line,
            "steps": [],
            "skipped_no_state": skipped_no_state,
            "migrated": 0,
        }

    progress(f"💾 Backing up {len(plan_items)} local state file(s) to {planned_backup} ...")
    backup_info = backup_local_states(root, plan_items, planned_backup, bucket=target_bucket)

    base_env = dict(repo.tool_env() if environ is None else environ)
    base_env.setdefault("TG_NON_INTERACTIVE", "true")

    results: list[dict[str, Any]] = []
    exit_code = 0
    started_all = time.monotonic()

    for index, item in enumerate(plan_items, 1):
        prefix = item["prefix"]
        udir = root / item["unit_dir"]
        step_started = time.monotonic()
        progress(f"▶ [{index}/{len(plan_items)}] migrate {prefix} -> {item['target_uri']}")
        outcome = dict(item)
        try:
            if item["needs_local_init"]:
                local_env = dict(base_env)
                local_env[repo.STATE_BUCKET_VAR] = ""
                local_cmd = repo.terragrunt_cmd("init", "-input=false", "-no-color")
                res_local = runner(local_cmd, udir, local_env, timeout, f"terragrunt init local ({prefix})")
                if res_local.returncode != 0:
                    raise repo.failure(f"terragrunt init local ({prefix})", res_local)

            gcs_env = dict(base_env)
            gcs_env[repo.STATE_BUCKET_VAR] = target_bucket
            migrate_cmd = repo.terragrunt_cmd("init", "-migrate-state", "-force-copy", "-input=false", "-no-color")
            res_mig = runner(migrate_cmd, udir, gcs_env, timeout, f"terragrunt init -migrate-state ({prefix})")
            if res_mig.returncode != 0:
                raise repo.failure(f"terragrunt init -migrate-state ({prefix})", res_mig)

            outcome["status"] = "migrated"
        except OpsError as exc:
            outcome["status"] = "failed"
            outcome["error"] = str(exc)
            exit_code = 1
        outcome["seconds"] = round(time.monotonic() - step_started, 1)
        results.append(outcome)
        if exit_code != 0:
            break

    pending = [dict(item, status="pending") for item in plan_items[len(results) :]]
    all_steps = results + pending
    migrated_count = sum(1 for s in all_steps if s["status"] == "migrated")

    written_path: str | None = None
    if exit_code == 0 and write_env:
        written_path = str(envfile.set_key(repo.STATE_BUCKET_VAR, target_bucket, path=env_file))

    return {
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "dry_run": False,
        "bucket": target_bucket,
        "bucket_source": bucket_source,
        "env": env,
        "environments": envs,
        **backup_info,
        "env_file": str(env_file),
        "env_file_written": written_path,
        "env_line": env_line,
        "steps": all_steps,
        "skipped_no_state": skipped_no_state,
        "migrated": migrated_count,
        "seconds": round(time.monotonic() - started_all, 1),
    }


# ------------------------------------------------------------------------------------------
# formatting
# ------------------------------------------------------------------------------------------


def format_status(data: dict[str, Any]) -> str:
    env_var_state = f"configured ({data['env_var_source']})" if data["env_var_configured"] else "not set"
    lines = [
        f"🗄️  Terraform State Backend: {data['backend_display']} (source: {data['bucket_source']})",
        f"   • {data['env_var']}: {env_var_state} (env file: {data['env_file']})",
    ]
    if data.get("layer0_tfstate_bucket"):
        lines.append(f"   • layer-0-cicd tfstate_bucket_name: {data['layer0_tfstate_bucket']}")
    lines.append(
        f"   • Local state files: {data['local_state_count']}/{data['total_units']} unit(s) "
        f"({data['non_empty_local_state_count']} non-empty)"
    )

    local_units = [u for u in data.get("units") or [] if u["local_state_exists"]]
    if local_units:
        lines.append("")
        lines.append("Units with local state:")
        w_prefix = max(len(u["prefix"]) for u in local_units)
        for u in local_units:
            res = "-" if u["resources"] is None else f"{u['resources']} resource(s)"
            target = f" -> {u['remote_uri']}" if u.get("remote_uri") else ""
            lines.append(f"  • {u['prefix']:<{w_prefix}}  ({res}){target}")
    return "\n".join(lines)


def format_migrate(data: dict[str, Any]) -> str:
    icons = {"dry-run": "📝", "migrated": "✅", "failed": "❌", "pending": "⏸️"}
    mode = " (dry run: no backup, no init, no env file changes)" if data.get("dry_run") else ""
    lines = [
        f"🚚 State Migration -> gs://{data['bucket']} (from {data['bucket_source']}){mode}",
        f"   Backup directory: {data.get('backup_dir') or '(none: no local state files)'}",
    ]
    steps = data.get("steps") or []
    if not steps:
        lines.append("   (no local state files found to migrate)")
    else:
        for step in steps:
            icon = icons.get(step.get("status", ""), "•")
            res = "-" if step.get("resources") is None else f"{step['resources']} res"
            secs = f" ({step['seconds']}s)" if step.get("seconds") is not None else ""
            lines.append(f"  {icon} {step['status']:<8} {step['prefix']} ({res}) -> {step['target_uri']}{secs}")
            if data.get("dry_run"):
                lines.append(f"      local: {step['local_state_path']}")
                for cmd in step.get("commands") or []:
                    lines.append(f"      $ {cmd}")
            if step.get("error"):
                lines.append(f"      {step['error']}")

    if data.get("skipped_no_state"):
        lines.append(f"   Skipped ({len(data['skipped_no_state'])} unit(s) without local state)")

    if data.get("dry_run"):
        lines.append("")
        lines.append("Next steps:")
        lines.append(f"  1. Re-run with `--yes` to back up local states and migrate {len(steps)} unit(s).")
        lines.append(f"  2. Add to {data['env_file']} (or pass `--write-env`):")
        lines.append(f"       {data['env_line']}")
    elif data.get("ok"):
        lines.append("")
        lines.append(f"✅ Migrated {data['migrated']}/{len(steps)} unit(s) to gs://{data['bucket']}.")
        if data.get("backup_dir"):
            lines.append(f"   Backup saved outside the repo at: {data['backup_dir']}")
        if data.get("env_file_written"):
            lines.append(f"   Updated {data['env_file_written']} with: {data['env_line']}")
        else:
            lines.append(f"   Add this line to {data['env_file']} (chmod 600):")
            lines.append(f"     {data['env_line']}")
        lines.append(
            "   Local .local_states/ files were preserved; "
            "verify with `esmeralda plan --all --env dev` before archiving them."
        )
    else:
        lines.append("")
        lines.append(
            f"❌ Migration stopped after {data['migrated']}/{len(steps)} unit(s). "
            f"Local states remain untouched and backed up at: {data.get('backup_dir')}"
        )
    return "\n".join(lines)
