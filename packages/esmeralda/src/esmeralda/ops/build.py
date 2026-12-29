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

"""Image builds (Cloud Build) and the package build.

* ``build_images`` submits each image to Cloud Build in the shared CI/CD project, pushed to the
  shared dev repository as ``:<tag>`` (default ``dev-latest``) and ``:dev-<gitsha>``. The project,
  repository, builder service account and source bucket come from the layer-0 outputs.
* ``build_package`` builds the standalone ``esmeralda-platform`` wheel and sdist into ``dist/``.

The running-image check and release promotion live in ``esmeralda.ops.release``; they use the
same image list (``image_names``) and layer-0 resolution.

Layer-0 resolution (``resolve_cicd_dir``): with the local backend the layer-0 state lives in the
checkout that applied it, so a git worktree has none. When this checkout has no layer-0 state and
the main checkout (``git rev-parse --git-common-dir``) has it, outputs are read from the main
checkout. An explicit ``--cicd-dir`` (or ``$CICD_DIR``) always wins.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from esmeralda.ops import repo
from esmeralda.ops.repo import OpsError

CICD_UNIT = Path("infrastructure/live/shared/layer-0-cicd")
CICD_STATE = Path("infrastructure/live/.local_states/shared/layer-0-cicd/terraform.tfstate")
CICD_DIR_ENV = "CICD_DIR"
BUILD_CONFIG = ".cloudbuild/build-image.yaml"
DEFAULT_TAG = "dev-latest"
LOG_DIR = Path(".esmeralda/build-logs")  # under the repo root; gitignored
TEST_TARGETS = ("lock-check", "test", "test-terraform")  # what `make build-agents` runs first


@dataclass(frozen=True)
class Image:
    """One image: build context, image name, uv package to lock (optional), library wheel (optional).

    ``config`` is the Cloud Build pipeline (default: the generic ``build-image.yaml``); an empty
    ``context`` submits with ``--no-source`` (the pipeline fetches its own sources).
    """

    name: str
    context: str
    package: str | None = None
    wheel: str | None = None
    aliases: tuple[str, ...] = ()
    config: str = BUILD_CONFIG
    retag_if_exists: bool = False


_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


# Same order as the Makefile's build-services / build-agents targets.
SERVICES = (
    Image("knowledge-base", "apps/services/knowledge-base", "knowledge-base", aliases=("service-knowledge-base",)),
    Image("orders", "apps/services/orders", "orders", aliases=("service-orders",)),
    Image("customers", "apps/services/customers", "customers", aliases=("service-customers",)),
    Image("refunds", "apps/services/refunds", "refunds", aliases=("service-refunds",)),
    Image("notifications", "apps/services/notifications", "notifications", aliases=("service-notifications",)),
    Image(
        "envoy-gateway",
        "apps/services/envoy",
        aliases=("envoy", "service-envoy"),
        retag_if_exists=True,
    ),
)
AGENTS = (
    Image("order-ops-specialist", "apps/agents/order-ops-specialist", "order-ops-specialist", "esmeralda"),
    Image("support-assistant", "apps/agents/support-assistant", "support-assistant", "esmeralda"),
)
# Agent factory (env.yaml integrations.scion, Terraform-managed hub): the Gemini CLI harness (the pinned
# Scion release's image chain + the Esmeralda llm-gateway layer), the hub's Cloud Run IAP proxy, the
# daily run-reconciliation Cloud Run job image, and the in-cluster GKE runtime broker. Not part of
# `images` (nor of the running-image check / release promotion): built only for the factory.
FACTORY = (
    Image("scion-gemini-cli", "apps/harnesses/scion-gemini-cli", config=".cloudbuild/scion-gemini-cli.yaml"),
    Image("scion-hub-iap-proxy", "", config=".cloudbuild/scion-hub-iap-proxy.yaml"),
    Image("factory-reconcile", "apps/jobs/factory-reconcile", "esmeralda", "esmeralda"),
    Image("scion-broker", "apps/harnesses/scion-broker", config=".cloudbuild/scion-broker.yaml"),
    Image("scion-hub-tls-proxy", "apps/harnesses/scion-hub-tls-proxy", config=".cloudbuild/scion-hub-tls-proxy.yaml"),
    Image("github-mcp", "apps/mcps/github-mcp", "orders", config=".cloudbuild/github-mcp.yaml"),
)
GROUPS = {"services": SERVICES, "agents": AGENTS, "images": SERVICES + AGENTS, "scion": FACTORY}
TARGETS = ("agents", "services", "images", "scion", "package")


def image_names() -> list[str]:
    return [img.name for img in SERVICES + AGENTS]


def select(target: str) -> list[list[Image]]:
    """The images to build for ``target``, as batches (built concurrently within a batch)."""
    if target == "images":
        return [list(SERVICES), list(AGENTS)]
    if target in GROUPS:
        return [list(GROUPS[target])]
    for img in SERVICES + AGENTS + FACTORY:
        if target == img.name or target in img.aliases:
            return [[img]]
    raise OpsError(
        f"Unknown build target '{target}'. Use one of: {', '.join(TARGETS)}, or an image: {', '.join(image_names())}"
    )


# ------------------------------------------------------------------------------------------
# layer-0 outputs
# ------------------------------------------------------------------------------------------


def main_checkout(root: Path) -> Path | None:
    """The main checkout of ``root``'s repository (``root`` itself unless it is a git worktree)."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    common = Path(res.stdout.strip())
    if not common.is_absolute():
        common = root / common
    return common.resolve().parent


def _cicd_uses_gcs(root: Path) -> bool:
    """Whether the shared layer-0 CI/CD unit uses the remote GCS backend."""
    bucket, _ = repo.state_bucket(root, "shared")
    return bool(bucket)


def resolve_cicd_dir(root: Path, override: str | os.PathLike | None = None) -> tuple[Path, bool]:
    """``(layer-0 unit directory, read_from_main_checkout)``, as the Makefile resolved ``CICD_DIR``."""
    explicit = override or os.environ.get(CICD_DIR_ENV)
    if explicit:
        path = Path(explicit).expanduser()
        return (path if path.is_absolute() else (root / path)), False
    if _cicd_uses_gcs(root):
        return root / CICD_UNIT, False
    if not (root / CICD_STATE).is_file():
        main = main_checkout(root)
        if main and main != root.resolve() and (main / CICD_STATE).is_file():
            return main / CICD_UNIT, True
    return root / CICD_UNIT, False


def cicd_outputs(cicd_dir: Path, *, timeout: float = 180.0) -> dict[str, Any]:
    """Layer-0 outputs: local state file when using the local backend, else ``terragrunt output -json``."""
    candidate_root = cicd_dir.resolve().parents[3] if len(cicd_dir.resolve().parents) >= 4 else cicd_dir.resolve()
    shared_env = "shared" if (candidate_root / repo.LIVE / "shared" / "env.yaml").is_file() else None
    use_gcs = bool(repo.state_bucket(candidate_root, shared_env)[0])
    state = cicd_dir.parent.parent / ".local_states" / "shared" / cicd_dir.name / "terraform.tfstate"
    if not use_gcs and state.is_file():
        try:
            return repo.parse_state(cicd_dir.name, json.loads(state.read_text())).outputs
        except (OSError, json.JSONDecodeError) as exc:
            raise OpsError(f"Unreadable layer-0 state {state}: {exc}") from exc
    if not (cicd_dir / repo.UNIT_FILE).is_file():
        return {}
    result = repo.run(repo.terragrunt_cmd("output", "-json"), cwd=cicd_dir, timeout=timeout, what="terragrunt output")
    if result.returncode != 0:
        return {}
    try:
        stdout = result.stdout or "{}"
        start = stdout.find("{")
        return repo.parse_output_json(cicd_dir.name, json.loads(stdout[start:] if start >= 0 else stdout)).outputs
    except json.JSONDecodeError:
        return {}


@dataclass(frozen=True)
class BuildSettings:
    project: str
    repository_url: str
    builder_sa: str
    source_bucket: str


PLACEHOLDERS = BuildSettings("$CICD_PROJ", "$REPO_URL", "$BUILDER_SA", "$SOURCE_BUCKET")


def build_settings(cicd_dir: Path) -> BuildSettings:
    outputs = cicd_outputs(cicd_dir)
    project = outputs.get("cicd_project_id")
    if not project:
        raise OpsError(
            f"No layer-0 CI/CD outputs in {cicd_dir} (no state there?). Deploy layer 0 "
            f"(esmeralda deploy --layer 0), or pass --cicd-dir <checkout with layer-0 state>/{CICD_UNIT.as_posix()}."
        )
    return BuildSettings(
        project=str(project),
        repository_url=str(outputs.get("dev_repository_url")),
        builder_sa=str(outputs.get("builder_sa_email")),
        source_bucket=str(outputs.get("build_source_bucket")),
    )


# ------------------------------------------------------------------------------------------
# commands
# ------------------------------------------------------------------------------------------


def git_sha(root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else "unknown"


def image_commands(img: Image, settings: BuildSettings, *, tag: str, sha: str) -> list[list[str]]:
    """The commands ``make build-<image>`` ran, in order (run from the repo root)."""
    commands: list[list[str]] = []
    if img.package:
        commands.append(
            [
                "uv",
                "export",
                "--frozen",
                "--package",
                img.package,
                "--no-dev",
                "--no-emit-workspace",
                "--quiet",
                "-o",
                f"{img.context}/requirements.lock",
            ]
        )
    if img.wheel:
        commands.append(["rm", "-rf", f"{img.context}/dist"])
        commands.append(
            ["uv", "build", "--package", img.wheel, "--wheel", "--out-dir", f"{img.context}/dist", "--quiet"]
        )
    p = settings.project
    staging = f"--gcs-source-staging-dir=gs://{settings.source_bucket}/source"
    source = [img.context] if img.context else ["--no-source"]
    commands.append(
        [
            "gcloud",
            "builds",
            "submit",
            *source,
            f"--config={img.config}",
            f"--project={p}",
            f"--service-account=projects/{p}/serviceAccounts/{settings.builder_sa}",
            *([staging] if img.context else []),
            f"--substitutions=_IMAGE={img.name},_REPOSITORY_URL={settings.repository_url},_TAG={tag},_SHA_TAG=dev-{sha}",
        ]
    )
    return commands


def _say(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _run_logged(cmd: list[str], *, cwd: Path, log, timeout: float) -> int:
    """Runs ``cmd`` with output appended to ``log``; ``rm -rf`` runs in-process."""
    log.write(f"$ {shlex.join(cmd)}\n")
    log.flush()
    if cmd[:2] == ["rm", "-rf"]:
        for target in cmd[2:]:
            shutil.rmtree(cwd / target, ignore_errors=True)
        return 0
    if not repo.which(cmd[0]):
        raise OpsError(f"{cmd[0]} not found on PATH: {repo.INSTALL_HINTS.get(cmd[0], f'install {cmd[0]}')}")
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=repo.tool_env(),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"{cmd[0]} timed out after {timeout:.0f}s") from exc


def _tail(path: Path, lines: int = 15) -> list[str]:
    try:
        return path.read_text(errors="replace").splitlines()[-lines:]
    except OSError:
        return []


def _existing_image_digest(root: Path, ref: str, *, timeout: float = 60.0) -> str:
    """Returns the ``sha256:...`` digest of ``ref`` in Artifact Registry, or ``""`` if not found."""
    if not repo.which("gcloud"):
        raise OpsError(f"gcloud not found on PATH: {repo.INSTALL_HINTS['gcloud']}")
    try:
        res = subprocess.run(
            ["gcloud", "artifacts", "docker", "images", "describe", ref, "--format=value(image_summary.digest)"],
            cwd=root,
            env=repo.tool_env(),
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"gcloud timed out after {timeout:.0f}s inspecting {ref}") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise OpsError(f"gcloud failed inspecting {ref}: {exc}") from exc
    if res.returncode == 0:
        digest = (res.stdout or "").strip()
        if _DIGEST_RE.match(digest):
            return digest
        raise OpsError(f"Unexpected digest output from gcloud for {ref}: {res.stdout!r}")
    err = (res.stderr or res.stdout or "").strip()
    if "not_found" in err.lower() or "not found" in err.lower():
        return ""
    raise OpsError(f"Failed to inspect {ref}: {err or f'exit {res.returncode}'}")


def _build_one(
    root: Path, img: Image, commands: list[list[str]], *, timeout: float, success_status: str = "built"
) -> dict[str, Any]:
    log_path = root / LOG_DIR / f"{img.name}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    result: dict[str, Any] = {"image": img.name, "log": str(log_path.relative_to(root))}
    try:
        with log_path.open("w") as log:
            for cmd in commands:
                code = _run_logged(cmd, cwd=root, log=log, timeout=timeout)
                if code != 0:
                    result.update(status="failed", exit_code=code, failed_command=shlex.join(cmd))
                    break
            else:
                result.update(status=success_status, exit_code=0)
    except OpsError as exc:
        result.update(status="failed", exit_code=1, error=str(exc))
    result["seconds"] = round(time.monotonic() - started, 1)
    if result["status"] == "failed":
        result["tail"] = _tail(log_path)
    return result


def run_tests(root: Path) -> int:
    """``make lock-check test test-terraform`` (what ``make build-agents`` runs before building)."""
    _say(f"🧪 Running tests before the agent builds: make {' '.join(TEST_TARGETS)} (--skip-tests to skip)")
    return subprocess.run(
        ["make", "--no-print-directory", *TEST_TARGETS], cwd=root, env=repo.tool_env(), check=False
    ).returncode


def build_images(
    root: Path,
    target: str,
    *,
    tag: str | None = None,
    cicd_dir: str | os.PathLike | None = None,
    skip_tests: bool = False,
    dry_run: bool = False,
    timeout: float = 3600.0,
    jobs: int | None = None,
    test_runner: Callable[[Path], int] = run_tests,
) -> dict[str, Any]:
    """Builds ``target`` (``agents``, ``services``, ``images`` or one image) with Cloud Build.

    Images in a batch build concurrently (``jobs``, default: the batch size, as ``make -j``);
    ``images`` builds the services, then the agents. Agent builds run the offline tests first
    unless ``skip_tests``. Stops after the first batch with a failure.
    """
    batches = select(target)
    tag = tag or os.environ.get("BUILD_TAG") or DEFAULT_TAG
    sha = git_sha(root)
    location, from_main = resolve_cicd_dir(root, cicd_dir)
    result: dict[str, Any] = {
        "target": target,
        "tag": tag,
        "sha_tag": f"dev-{sha}",
        "cicd_dir": str(location),
        "dry_run": dry_run,
        "images": [],
    }
    if from_main:
        _say(f"ℹ️  No layer-0 state in this worktree: reading CI/CD outputs from {location}")
    try:
        settings = build_settings(location)
    except OpsError as exc:
        if not dry_run:
            raise
        _say(f"⚠️  {exc} (dry run: showing placeholders)")
        settings = PLACEHOLDERS
    plans = []
    for batch in batches:
        planned_batch: list[tuple[Image, list[list[str]], str]] = []
        for img in batch:
            if not dry_run and target in GROUPS and img.retag_if_exists:
                existing = _existing_image_digest(root, f"{settings.repository_url}/{img.name}:{tag}")
                if existing:
                    retag_cmd = [
                        "gcloud",
                        "artifacts",
                        "docker",
                        "tags",
                        "add",
                        f"{settings.repository_url}/{img.name}@{existing}",
                        f"{settings.repository_url}/{img.name}:dev-{sha}",
                    ]
                    planned_batch.append((img, [retag_cmd], "retagged"))
                    continue
            planned_batch.append((img, image_commands(img, settings, tag=tag, sha=sha), "built"))
        plans.append(planned_batch)

    if dry_run:
        for batch in plans:
            for img, commands, _ in batch:
                entry: dict[str, Any] = {
                    "image": img.name,
                    "status": "dry-run",
                    "commands": [shlex.join(c) for c in commands],
                }
                if target in GROUPS and img.retag_if_exists:
                    entry["note"] = f"re-tags existing :{tag} digest as :dev-{sha} if present, else builds"
                result["images"].append(entry)
        result.update(ok=True, exit_code=0)
        return result

    needs_tests = any(img.wheel for batch in batches for img in batch)
    if needs_tests and not skip_tests:
        code = test_runner(root)
        result["tests"] = "passed" if code == 0 else "failed"
        if code != 0:
            result.update(ok=False, exit_code=code)
            return result
    for batch in plans:
        building = [img.name for img, _, status in batch if status == "built"]
        retagging = [img.name for img, _, status in batch if status == "retagged"]
        if building:
            _say(
                f"🏗️  Building {', '.join(building)} (:{tag}, :dev-{sha}) in the shared CI/CD project "
                f"(logs in {LOG_DIR}/)..."
            )
        if retagging:
            _say(
                f"🏷️  Re-tagging {', '.join(retagging)} (:{tag} -> :dev-{sha}) in the shared CI/CD project "
                f"(logs in {LOG_DIR}/)..."
            )
        workers = max(1, min(jobs or len(batch), len(batch)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            done = list(
                pool.map(
                    lambda item: _build_one(root, item[0], item[1], timeout=timeout, success_status=item[2]), batch
                )
            )
        for item in done:
            icon = "✅" if item["status"] in ("built", "retagged") else "❌"
            _say(f"  {icon} {item['image']} ({item['status']}, {item['seconds']}s, log {item['log']})")
        result["images"].extend(done)
        if any(item["status"] not in ("built", "retagged") for item in done):
            result.update(ok=False, exit_code=1)
            return result
    result.update(ok=True, exit_code=0)
    return result


# ------------------------------------------------------------------------------------------
# package: the standalone esmeralda-platform wheel and sdist
# ------------------------------------------------------------------------------------------


def build_package(root: Path, *, out_dir: str = "dist", dry_run: bool = False) -> dict[str, Any]:
    """Builds ``esmeralda-platform`` (the ``esmeralda`` package renamed) into ``dist/`` and checks the wheel."""
    import zipfile

    from esmeralda.ops import guard

    pkg = root / "packages" / "esmeralda"
    out = root / out_dir
    cmd = ["uv", "build", "<tmp>", "--wheel", "--sdist", "--out-dir", out_dir, "--offline", "--quiet"]
    if dry_run:
        return {"target": "package", "dry_run": True, "commands": [shlex.join(cmd)], "ok": True, "exit_code": 0}
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(pkg / "src", Path(tmp) / "src")
        shutil.copy2(pkg / "README.md", Path(tmp) / "README.md")
        text = (pkg / "pyproject.toml").read_text()
        (Path(tmp) / "pyproject.toml").write_text(
            re.sub(r'^name = "esmeralda"', 'name = "esmeralda-platform"', text, flags=re.MULTILINE)
        )
        cmd[2] = tmp
        if not repo.which("uv"):
            raise OpsError(f"uv not found on PATH: {repo.INSTALL_HINTS['uv']}")
        code = subprocess.run(cmd, cwd=root, env=repo.tool_env(), check=False).returncode
        if code != 0:
            return {"target": "package", "ok": False, "exit_code": code}
    wheels = sorted(out.glob("esmeralda_platform-*.whl"))
    if not wheels:
        raise OpsError(f"No esmeralda_platform wheel in {out_dir}/")
    names = zipfile.ZipFile(wheels[0]).namelist()
    problems = []
    if "esmeralda/cli.py" not in names or not any(n.startswith("esmeralda/ops/") for n in names):
        problems.append("wheel is missing esmeralda/cli.py or esmeralda/ops/")
    problems += [f"{f.where}: {f.rule}" for n in names for f in guard.check_path(n)]
    return {
        "target": "package",
        "wheel": str(wheels[0].relative_to(root)),
        "files": names,
        "artifacts": sorted(str(p.relative_to(root)) for p in out.iterdir()),
        "problems": problems,
        "ok": not problems,
        "exit_code": 0 if not problems else 1,
    }
