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

"""The checkout: repository root, environments, Terragrunt units, state outputs and subprocesses.

The repository root is ``$ESMERALDA_REPO`` if set, else the first parent of the working directory
that contains ``infrastructure/live/root.hcl``.

Unit outputs come from the local state file (``infrastructure/live/.local_states/<env>/<unit>``)
when the environment uses the local backend, which is instant; otherwise from
``terragrunt output -json``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from esmeralda.ops import envfile

REPO_ENV_VAR = "ESMERALDA_REPO"
STATE_BUCKET_VAR = "ESMERALDA_STATE_BUCKET"
LIVE = Path("infrastructure/live")
UNIT_FILE = "terragrunt.hcl"
_SKIP_DIRS = {".terragrunt-cache", ".terraform", ".local_states"}

# One-release fallback for units flattened from layer-5-workloads/services/* to layer-5-workloads/*.
_MOVED_UNITS: dict[str, str] = {
    "layer-5-workloads/services/test-vm": "layer-5-workloads/test-vm",
    "layer-5-workloads/services/iap-egress": "layer-5-workloads/iap-egress",
}
_LEGACY_UNIT_PATHS: dict[str, str] = {v: k for k, v in _MOVED_UNITS.items()}


class OpsError(Exception):
    """An operation failed; the message says what to do about it."""


# ------------------------------------------------------------------------------------------
# repository, environments, units
# ------------------------------------------------------------------------------------------


def checkout(path: str | os.PathLike) -> Path:
    """``path`` as a repository root; raises if it is not an Esmeralda checkout."""
    root = Path(path).expanduser().resolve()
    if not (root / LIVE / "root.hcl").is_file():
        raise OpsError(f"{path} is not an Esmeralda checkout (no {LIVE}/root.hcl)")
    return root


def repo_root(start: str | os.PathLike | None = None) -> Path:
    """``$ESMERALDA_REPO``, else the nearest parent of ``start`` (default: cwd) with the live tree."""
    explicit = os.environ.get(REPO_ENV_VAR)
    if explicit:
        return checkout(explicit)
    here = Path(start or os.getcwd()).resolve()
    for candidate in (here, *here.parents):
        if (candidate / LIVE / "root.hcl").is_file():
            return candidate
    raise OpsError(f"No Esmeralda checkout at or above {here}: run from the repo or set {REPO_ENV_VAR}=<repo root>")


def environments(root: Path) -> list[str]:
    """Environments: directories of ``infrastructure/live`` with an ``env.yaml``."""
    live = root / LIVE
    return sorted(p.name for p in live.iterdir() if (p / "env.yaml").is_file())


def env_dir(root: Path, env: str) -> Path:
    envs = environments(root)
    if env not in envs:
        raise OpsError(f"Unknown env '{env}'. Known: {', '.join(envs) or '(none)'}")
    return root / LIVE / env


def units(root: Path, env: str) -> list[str]:
    """Unit paths relative to the env directory (``layer-5-workloads/agents/x``), in apply-ish order."""
    base = env_dir(root, env)
    found = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        if UNIT_FILE in filenames:
            found.append(Path(dirpath).relative_to(base).as_posix())
    return sorted(found)


def unit_dir(root: Path, env: str, unit: str) -> Path:
    unit = unit.strip().strip("/")
    known = units(root, env)
    if unit not in known and unit in _MOVED_UNITS and _MOVED_UNITS[unit] in known:
        unit = _MOVED_UNITS[unit]
    if unit not in known:
        close = [u for u in known if unit and unit.split("/")[-1] in u]
        hint = f" Did you mean: {', '.join(close)}?" if close else f" Known: {', '.join(known)}"
        raise OpsError(f"Unknown unit '{unit}' in {env}.{hint}")
    return env_dir(root, env) / unit


def env_locals(root: Path, env: str) -> str:
    return (env_dir(root, env) / "env.yaml").read_text(encoding="utf-8")


def _hcl_string(text: str, key: str) -> str:
    match = re.search(rf'^\s*{key}\s*=\s*"([^"]*)"', text, re.MULTILINE)
    return match.group(1) if match else ""


def state_bucket(root: Path, env: str | None = None, *, environ: dict[str, str] | None = None) -> tuple[str, str]:
    """``(bucket_name, source)`` matching ``root.hcl``: ``ESMERALDA_STATE_BUCKET`` wins over ``env.yaml``.

    ``source`` is one of ``env``, ``env-file``, ``env.yaml``, or ``none``.
    """
    env_map = os.environ if environ is None else environ
    from_env = (env_map.get(STATE_BUCKET_VAR) or "").strip()
    if from_env:
        return from_env, "env"
    found = envfile.read(env_map)
    from_file = (found.values.get(STATE_BUCKET_VAR) or "").strip()
    if from_file:
        return from_file, "env-file"
    if env:
        env_yaml = root / LIVE / env / "env.yaml"
        if env_yaml.is_file():
            from_yaml = _hcl_string(env_yaml.read_text(), "state_bucket").strip()
            if from_yaml:
                return from_yaml, "env.yaml"
    return "", "none"


def backend(root: Path, env: str) -> str:
    """``gcs`` when ``ESMERALDA_STATE_BUCKET`` or ``env.yaml`` ``state_bucket`` is set, else ``local``."""
    bucket, _ = state_bucket(root, env)
    return "gcs" if bucket else "local"


def _strip_hcl_comments(text: str) -> str:
    """``text`` without ``#``, ``//`` and ``/* */`` comments; comment markers inside strings are kept."""
    out: list[str] = []
    i, n, in_string = 0, len(text), False
    while i < n:
        char = text[i]
        if in_string:
            if char == "\\" and i + 1 < n:
                out.append(text[i : i + 2])
                i += 2
                continue
            in_string = char != '"'
            out.append(char)
            i += 1
        elif char == '"':
            in_string = True
            out.append(char)
            i += 1
        elif char == "#" or text.startswith("//", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            out.append(" ")
        else:
            out.append(char)
            i += 1
    return "".join(out)


def _hcl_block_body(text: str, key: str) -> str | None:
    """The body of the first ``key = { ... }`` map in comment-free ``text``, matched by brace depth.

    Nested maps (such as a multi-line ``host_rules = { ... }``) stay inside the body; braces inside
    strings are ignored. ``None`` when the key is absent or its map is never closed.
    """
    start = re.search(rf"(?<![\w-]){key}\s*=\s*\{{", text)
    if not start:
        return None
    depth, in_string = 1, False
    i = start.end()
    while i < len(text):
        char = text[i]
        if in_string:
            if char == "\\":
                i += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start.end() : i]
        i += 1
    return None


def gateways_block(root: Path, env: str) -> dict[str, Any]:
    """The ``gateways = { enabled, default, host_rules }`` block of env.yaml, parsed."""
    body = _hcl_block_body(_strip_hcl_comments(env_locals(root, env)), "gateways")
    if body is None:
        return {}
    rules = _hcl_block_body(body, "host_rules")
    top_level = body.replace(rules, "") if rules else body
    enabled = re.search(r"(?<![\w-])enabled\s*=\s*\[([^\]]*)\]", top_level)
    default = re.search(r'(?<![\w-])default\s*=\s*"([^"]*)"', top_level)
    return {
        "enabled": re.findall(r'"([^"]+)"', enabled.group(1)) if enabled else [],
        "default": default.group(1) if default else None,
        "host_rules": dict(re.findall(r'"?([\w.-]+)"?\s*=\s*"([^"]+)"', rules)) if rules else {},
    }


def governance_block(root: Path, env: str) -> dict[str, Any]:
    """The ``governance = { apigee = { enabled = ... }, capabilities = { ... } }`` block of env.yaml, parsed."""
    text = re.sub(r"#.*", "", env_locals(root, env))
    start_match = re.search(r"^\s*governance\s*=\s*\{", text, re.MULTILINE)
    if not start_match:
        return {}
    depth = 1
    idx = start_match.end()
    while idx < len(text) and depth > 0:
        if text[idx] == "{":
            depth += 1
        elif text[idx] == "}":
            depth -= 1
        idx += 1
    body = text[start_match.end() : idx - 1]
    apigee_match = re.search(r"apigee\s*=\s*\{([^}]*)\}", body, re.DOTALL)
    apigee_cfg: dict[str, Any] = {"enabled": False}
    if apigee_match:
        apigee_body = apigee_match.group(1)
        en_match = re.search(r"\benabled\s*=\s*(true|false)", apigee_body)
        if en_match:
            apigee_cfg["enabled"] = en_match.group(1) == "true"
        for str_key in ("environment_type", "billing_type"):
            m = re.search(rf'\b{str_key}\s*=\s*"([^"]+)"', apigee_body)
            if m:
                apigee_cfg[str_key] = m.group(1)
    caps_match = re.search(r"capabilities\s*=\s*\{([^}]*)\}", body, re.DOTALL)
    capabilities: dict[str, str] = {}
    if caps_match:
        capabilities = dict(re.findall(r'([\w_]+)\s*=\s*"([^"]+)"', caps_match.group(1)))
    return {
        "apigee": apigee_cfg,
        "capabilities": capabilities,
    }


def _balanced_body(text: str, start: re.Match[str] | None) -> str | None:
    """The text between the ``{`` that ``start`` ends on and its matching ``}``."""
    if not start:
        return None
    depth, idx = 1, start.end()
    while idx < len(text) and depth > 0:
        depth += {"{": 1, "}": -1}.get(text[idx], 0)
        idx += 1
    return text[start.end() : idx - 1]


def integrations_block(root: Path, env: str) -> dict[str, Any]:
    """The ``integrations = { enabled, scion = { runtime, hub = { vm, gke }, gke, reconcile, outcomes } }`` block.

    Returns ``{"enabled": [...], "scion_runtime": str, "scion_hub_vm": bool, "scion_hub_gke": bool,
    "scion_outcomes": bool, "scion_gke": bool, "scion_reconcile": bool}`` (what gates the layer-5
    ``factories/`` units); empty when absent.
    """
    text = re.sub(r"#.*", "", env_locals(root, env))
    body = _balanced_body(text, re.search(r"^\s*integrations\s*=\s*\{", text, re.MULTILINE))
    if body is None:
        return {}
    enabled = re.search(r"\benabled\s*=\s*\[([^\]]*)\]", body)
    scion = _balanced_body(body, re.search(r"\bscion\s*=\s*\{", body)) or ""
    runtime = re.search(r'\bruntime\s*=\s*"([^"]*)"', scion)
    hub_match = re.search(r"\bhub\s*=\s*\{", scion)
    hub_body = _balanced_body(scion, hub_match)
    hub = hub_body or ""
    # Strip the nested hub = { ... } block before matching direct children of scion
    # so integrations.scion.hub.gke never shadows integrations.scion.gke.
    if hub_match is not None and hub_body is not None:
        scion_top = scion[: hub_match.start()] + scion[hub_match.end() + len(hub_body) + 1 :]
    else:
        scion_top = scion
    vm = _balanced_body(hub, re.search(r"\bvm\s*=\s*\{", hub)) or ""
    vm_enabled = re.search(r"\benabled\s*=\s*(true|false)", vm)
    hub_gke = _balanced_body(hub, re.search(r"\bgke\s*=\s*\{", hub)) or ""
    hub_gke_enabled = re.search(r"\benabled\s*=\s*(true|false)", hub_gke)
    outcomes = _balanced_body(scion_top, re.search(r"\boutcomes\s*=\s*\{", scion_top)) or ""
    outcomes_enabled = re.search(r"\benabled\s*=\s*(true|false)", outcomes)
    gke = _balanced_body(scion_top, re.search(r"\bgke\s*=\s*\{", scion_top)) or ""
    gke_enabled = re.search(r"\benabled\s*=\s*(true|false)", gke)
    reconcile = _balanced_body(scion_top, re.search(r"\breconcile\s*=\s*\{", scion_top)) or ""
    reconcile_enabled = re.search(r"\benabled\s*=\s*(true|false)", reconcile)
    return {
        "enabled": re.findall(r'"([^"]+)"', enabled.group(1)) if enabled else [],
        "scion_runtime": runtime.group(1) if runtime else "vm",
        "scion_hub_vm": bool(vm_enabled and vm_enabled.group(1) == "true"),
        "scion_hub_gke": bool(hub_gke_enabled and hub_gke_enabled.group(1) == "true"),
        "scion_outcomes": bool(outcomes_enabled and outcomes_enabled.group(1) == "true"),
        "scion_gke": bool(gke_enabled and gke_enabled.group(1) == "true"),
        "scion_reconcile": bool(reconcile_enabled and reconcile_enabled.group(1) == "true"),
    }


# ------------------------------------------------------------------------------------------
# state and outputs
# ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class UnitState:
    unit: str
    deployed: bool | None  # None: unknown (remote backend and outputs unavailable)
    resources: int | None
    outputs: dict[str, Any]
    sensitive: list[str]


def state_path(root: Path, env: str, unit: str) -> Path:
    primary = root / LIVE / ".local_states" / env / unit / "terraform.tfstate"
    if not primary.is_file() and unit in _LEGACY_UNIT_PATHS:
        legacy = root / LIVE / ".local_states" / env / _LEGACY_UNIT_PATHS[unit] / "terraform.tfstate"
        if legacy.is_file():
            return legacy
    return primary


def parse_state(unit: str, data: dict[str, Any]) -> UnitState:
    """Outputs (sensitive ones dropped) and managed resource count of a Terraform state document."""
    outputs, sensitive = {}, []
    for name, output in (data.get("outputs") or {}).items():
        if output.get("sensitive"):
            sensitive.append(name)
        else:
            outputs[name] = output.get("value")
    managed = [r for r in data.get("resources") or [] if r.get("mode") == "managed"]
    return UnitState(unit, bool(managed), len(managed), outputs, sensitive)


def parse_output_json(unit: str, data: dict[str, Any]) -> UnitState:
    """``terragrunt output -json`` (no resource count in it)."""
    outputs = {k: v.get("value") for k, v in data.items() if not v.get("sensitive")}
    sensitive = [k for k, v in data.items() if v.get("sensitive")]
    return UnitState(unit, bool(data) or None, None, outputs, sensitive)


def unit_state(root: Path, env: str, unit: str, *, timeout: float = 120.0) -> UnitState:
    if backend(root, env) == "local":
        path = state_path(root, env, unit)
        if not path.is_file():
            return UnitState(unit, False, 0, {}, [])
        try:
            return parse_state(unit, json.loads(path.read_text()))
        except (OSError, json.JSONDecodeError) as exc:
            raise OpsError(f"Unreadable state {path}: {exc}") from exc
    result = run(
        terragrunt_cmd("output", "-json"), cwd=unit_dir(root, env, unit), timeout=timeout, what="terragrunt output"
    )
    if result.returncode != 0:
        return UnitState(unit, None, None, {}, [])
    try:
        stdout = result.stdout or "{}"
        start = stdout.find("{")
        return parse_output_json(unit, json.loads(stdout[start:] if start >= 0 else stdout))
    except json.JSONDecodeError:
        return UnitState(unit, None, None, {}, [])


def all_states(root: Path, env: str) -> list[UnitState]:
    names = units(root, env)
    if backend(root, env) == "local":
        return [unit_state(root, env, u) for u in names]
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(lambda u: unit_state(root, env, u), names))


def output(root: Path, env: str, unit: str, name: str) -> Any:
    return unit_state(root, env, unit).outputs.get(name)


# ------------------------------------------------------------------------------------------
# subprocesses and errors
# ------------------------------------------------------------------------------------------


def tool_env() -> dict[str, str]:
    """os.environ plus the per-user Terraform / Terragrunt bin directories (as the Makefile does).

    ``ESMERALDA_*`` variables missing from the environment are filled from the user-local env file
    (``$ESMERALDA_ENV_FILE`` or ``~/.config/esmeralda/env``, outside the repo); the environment wins.
    """
    environ = dict(os.environ)
    envfile.apply(environ)
    home = Path.home()
    extra = [str(home / ".terraform" / "bin"), str(home / ".terragrunt" / "bin")]
    environ["PATH"] = os.pathsep.join([*extra, environ.get("PATH", "")])
    environ.setdefault("TG_NON_INTERACTIVE", "true")
    return environ


def which(binary: str) -> str | None:
    return shutil.which(binary, path=tool_env()["PATH"])


def terragrunt_cmd(*args: str) -> list[str]:
    return ["terragrunt", "--non-interactive", *args]


def run(cmd: list[str], *, cwd: Path, timeout: float, what: str) -> subprocess.CompletedProcess[str]:
    """Runs ``cmd`` with captured output; raises OpsError with a hint on a missing binary or timeout."""
    if not which(cmd[0]):
        raise OpsError(f"{cmd[0]} not found on PATH: {INSTALL_HINTS.get(cmd[0], f'install {cmd[0]}')}")
    try:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=tool_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise OpsError(f"{what} timed out after {timeout:.0f}s in {cwd}") from exc


_PREREQS = "see Prerequisites, README.md#prerequisites"
INSTALL_HINTS = {
    "git": "install Git",
    "uv": "install uv (curl -LsSf https://astral.sh/uv/install.sh | sh)",
    "terragrunt": f"install Terragrunt ({_PREREQS})",
    "terraform": f"install Terraform >= 1.5 ({_PREREQS})",
    "gcloud": f"install the Google Cloud CLI ({_PREREQS})",
    "jq": f"install jq, used by the make targets and scripts ({_PREREQS})",
    "bash": "bash is required",
}

_DIGEST_RE = re.compile(r"^(?P<repo>[^@\s]+)@sha256:(?P<sha>[0-9a-f]{64})$")
_VERSION_RE = re.compile(r"(\d+\.\d+(?:\.\d+)?)")


def extract_image_digests(data: dict[str, Any]) -> list[str]:
    """Every ``image`` / ``image_uri`` attribute pinned by ``@sha256:...`` in a Terraform state dict."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in ("image", "image_uri") and isinstance(value, str) and _DIGEST_RE.match(value):
                    if value not in found:
                        found.append(value)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for resource in data.get("resources") or []:
        if resource.get("mode") == "managed":
            walk([inst.get("attributes") for inst in resource.get("instances") or []])
    return found


def git_info(root: Path) -> dict[str, Any]:
    """Git branch, HEAD SHA, dirty/clean status and active worktrees for ``root``."""
    branch = "unknown"
    head_sha = "unknown"
    dirty = False
    dirty_count = 0
    worktrees: list[dict[str, str]] = []

    try:
        res_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res_branch.returncode == 0 and res_branch.stdout.strip():
            branch = res_branch.stdout.strip()

        res_sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res_sha.returncode == 0 and res_sha.stdout.strip():
            head_sha = res_sha.stdout.strip()

        res_status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res_status.returncode == 0:
            lines = [ln for ln in res_status.stdout.splitlines() if ln.strip()]
            dirty_count = len(lines)
            dirty = dirty_count > 0

        res_wt = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if res_wt.returncode == 0:
            current: dict[str, str] = {}
            for line in res_wt.stdout.splitlines():
                if not line.strip():
                    if current:
                        worktrees.append(current)
                        current = {}
                    continue
                if line.startswith("worktree "):
                    current["path"] = line.split(" ", 1)[1].strip()
                elif line.startswith("HEAD "):
                    current["head"] = line.split(" ", 1)[1].strip()[:8]
                elif line.startswith("branch "):
                    ref = line.split(" ", 1)[1].strip()
                    current["branch"] = ref.removeprefix("refs/heads/")
                elif line.strip() == "detached":
                    current["branch"] = "(detached)"
            if current:
                worktrees.append(current)
    except (OSError, subprocess.SubprocessError):
        pass

    return {
        "branch": branch,
        "head_sha": head_sha,
        "dirty": dirty,
        "dirty_files": dirty_count,
        "worktrees": worktrees,
    }


def status(root: Path, env: str = "dev") -> dict[str, Any]:
    """Combined repository and environment status: git, worktrees, local states, image tags/digests, outputs."""
    from esmeralda.ops import infra

    env_dir(root, env)
    ginfo = git_info(root)
    text = env_locals(root, env)
    image_repo = _hcl_string(text, "image_repository") or "dev"
    container_tag = _hcl_string(text, "container_tag") or "dev-latest"
    head_sha = ginfo["head_sha"]
    expected_sha_tag = f"dev-{head_sha}" if head_sha != "unknown" else "unknown"

    local_state_units: list[str] = []
    image_digests: dict[str, list[str]] = {}
    for u in units(root, env):
        spath = state_path(root, env, u)
        if spath.is_file():
            local_state_units.append(u)
            try:
                raw_state = json.loads(spath.read_text())
                digests = extract_image_digests(raw_state)
                if digests:
                    image_digests[u] = digests
            except (OSError, json.JSONDecodeError):
                pass

    infra_summary = infra.status(root, env)
    bucket, _ = state_bucket(root, env)
    extra_backend = {"state_bucket": bucket} if bucket else {}
    return {
        **infra_summary,
        **extra_backend,
        "git": ginfo,
        "local_state_units": local_state_units,
        "images": {
            "image_repository": image_repo,
            "container_tag": container_tag,
            "expected_sha_tag": expected_sha_tag,
            "matches_head_sha_tag": container_tag == expected_sha_tag,
            "digests": image_digests,
        },
    }


def _tool_version(binary: str, args: list[str], cwd: Path) -> str:
    try:
        res = subprocess.run(
            [binary, *args],
            cwd=cwd,
            env=tool_env(),
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        out = f"{res.stdout}\n{res.stderr}".strip()
        match = _VERSION_RE.search(out)
        return match.group(1) if match else (out.splitlines()[0][:60] if out else "installed")
    except (OSError, subprocess.SubprocessError):
        return "installed"


# Oldest supported version per tool (what the scripts, Terraform modules and Makefile need).
MIN_VERSIONS: dict[str, tuple[int, ...]] = {"python3": (3, 10), "terraform": (1, 5)}


def _below_minimum(name: str, version: str) -> str:
    """``"needs >= X.Y"`` when ``version`` is parseable and older than ``MIN_VERSIONS[name]``, else ``""``."""
    minimum = MIN_VERSIONS.get(name)
    match = _VERSION_RE.fullmatch(version)
    if not minimum or not match:
        return ""
    found = tuple(int(part) for part in match.group(1).split("."))
    return f"needs >= {'.'.join(map(str, minimum))}" if found < minimum else ""


def _which_outside_venv(binary: str) -> str | None:
    """``which(binary)`` ignoring the active virtual environment (``uv run`` puts its ``bin`` first).

    The ``python3`` that make recipes and scripts run is the workstation's, not the workspace venv's.
    """
    venv_bins = {Path(p).resolve() / "bin" for p in (os.environ.get("VIRTUAL_ENV"), sys.prefix) if p}
    if sys.prefix == sys.base_prefix:
        venv_bins.discard(Path(sys.prefix).resolve() / "bin")
    path = os.pathsep.join(
        entry for entry in tool_env()["PATH"].split(os.pathsep) if entry and Path(entry).resolve() not in venv_bins
    )
    return shutil.which(binary, path=path)


def _check_adc(root: Path) -> tuple[bool, str]:
    adc_env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    adc_path = (
        Path(adc_env).expanduser()
        if adc_env
        else Path.home() / ".config" / "gcloud" / "application_default_credentials.json"
    )
    if which("gcloud"):
        try:
            res = subprocess.run(
                ["gcloud", "auth", "application-default", "print-access-token"],
                cwd=root,
                env=tool_env(),
                capture_output=True,
                text=True,
                timeout=15,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                return True, "ADC token available"
        except (OSError, subprocess.SubprocessError):
            pass
    if adc_path.is_file():
        return (
            False,
            f"ADC file exists ({adc_path.name}) but token refresh failed: run `gcloud auth application-default login`",
        )
    return False, "missing Application Default Credentials: run `gcloud auth application-default login`"


def _check_uv_lock(root: Path) -> tuple[bool, str]:
    """The same offline check as ``esmeralda lock --check`` (``esmeralda.ops.lock.check``)."""
    from esmeralda.ops import lock

    result = lock.check(root)
    return result["status"] in ("ok", "skipped"), result["detail"]


def _check_local_state_dir(root: Path, env: str) -> tuple[bool, str]:
    live_dir = root / LIVE
    env_path = live_dir / env
    if not (env_path / "env.yaml").is_file():
        return False, f"missing environment config {LIVE}/{env}/env.yaml"
    if backend(root, env) == "gcs":
        return True, "remote GCS backend active (local state directory optional)"
    state_root = live_dir / ".local_states" / env
    if not state_root.exists():
        if os.access(live_dir, os.R_OK | os.W_OK):
            return True, f"{LIVE}/.local_states/{env} not created yet (parent directory is readable/writable)"
        return False, f"{LIVE} is not readable/writable"
    if not os.access(state_root, os.R_OK):
        return False, f"{state_root.relative_to(root)} is not readable"
    unreadable: list[str] = []
    count = 0
    for tfstate in state_root.rglob("terraform.tfstate"):
        count += 1
        try:
            json.loads(tfstate.read_text())
        except (OSError, json.JSONDecodeError):
            unreadable.append(str(tfstate.relative_to(root)))
    if unreadable:
        return False, f"unreadable state file(s): {', '.join(unreadable)}"
    return True, f"readable ({count} state file(s) in {LIVE}/.local_states/{env})"


def _env_checks() -> list[dict[str, Any]]:
    """The user-local env file and where each Terragrunt variable comes from (values never shown)."""
    found = envfile.read()
    checks: list[dict[str, Any]] = []
    if found.error:
        checks.append({"name": "env_file", "status": "warn", "required": False, "detail": found.error})
    elif not found.exists:
        checks.append(
            {
                "name": "env_file",
                "status": "ok",
                "required": False,
                "detail": (
                    f"{found.path} not present (optional; to create it, copy {envfile.EXAMPLE_FILE} there and "
                    f"`chmod 600` it; ${envfile.ENV_FILE_VAR} overrides the path)"
                ),
            }
        )
    elif found.too_open:
        checks.append(
            {
                "name": "env_file",
                "status": "warn",
                "required": False,
                "detail": f"{found.path} is accessible by group/others: run `chmod 600 {found.path}`",
            }
        )
    elif found.quoted or found.ignored:
        problems = []
        if found.quoted:
            problems.append(f"quoted values for {', '.join(found.quoted)} (make keeps the quotes: remove them)")
        if found.ignored:
            problems.append(f"non-ESMERALDA_* keys {', '.join(found.ignored)} (make would read them: remove them)")
        checks.append(
            {
                "name": "env_file",
                "status": "warn",
                "required": False,
                "detail": f"{found.path}: use plain KEY=VALUE lines; " + "; ".join(problems),
            }
        )
    else:
        keys = ", ".join(found.keys()) or "no ESMERALDA_* keys"
        checks.append({"name": "env_file", "status": "ok", "required": False, "detail": f"{found.path} ({keys})"})

    where = {"env": "set (from the environment)", "env-file": f"set (from {found.path})"}
    origin = envfile.source("ESMERALDA_BILLING_ACCOUNT", env_file=found)
    checks.append(
        {
            "name": "env:ESMERALDA_BILLING_ACCOUNT",
            "status": "ok" if origin != "missing" else "warn",
            "required": False,
            "source": origin,
            "detail": where.get(
                origin,
                f"missing: add ESMERALDA_BILLING_ACCOUNT=... to {found.path} (outside the repo, never commit it; "
                f"template: {envfile.EXAMPLE_FILE}) or export it before terragrunt plan/apply",
            ),
        }
    )
    origin = envfile.source("ESMERALDA_ORG_ID", env_file=found)
    checks.append(
        {
            "name": "env:ESMERALDA_ORG_ID",
            "status": "ok",
            "required": False,
            "source": origin,
            "detail": where.get(
                origin,
                "unset (optional: for agent projects under a folder, the Agent Identity trust domain then "
                "looks up the folder's organization, which needs resourcemanager.folders.get on the folder chain)",
            ),
        }
    )
    origin = envfile.source("ESMERALDA_ALERT_EMAIL", env_file=found)
    checks.append(
        {
            "name": "env:ESMERALDA_ALERT_EMAIL",
            "status": "ok",
            "required": False,
            "source": origin,
            "detail": where.get(origin, "unset (optional: layer-4-governance creates no alert email channel)"),
        }
    )
    origin = envfile.source(STATE_BUCKET_VAR, env_file=found)
    checks.append(
        {
            "name": f"env:{STATE_BUCKET_VAR}",
            "status": "ok",
            "required": False,
            "source": origin,
            "detail": where.get(
                origin,
                f"unset (optional: local state under {LIVE}/.local_states; run `esmeralda state migrate` for GCS)",
            ),
        }
    )
    return checks


def doctor(root: Path, env: str = "dev") -> dict[str, Any]:
    """Workstation preflight checks for ``root`` and ``env``."""
    checks: list[dict[str, Any]] = []

    required_tools = [
        ("git", ["--version"]),
        ("python3", ["--version"]),
        ("uv", ["--version"]),
        ("terraform", ["version"]),
        ("terragrunt", ["--version"]),
        ("gcloud", ["--version"]),
        ("jq", ["--version"]),
    ]
    for name, ver_args in required_tools:
        resolved = _which_outside_venv(name) if name == "python3" else which(name)
        if resolved:
            ver = _tool_version(resolved, ver_args, root)
            too_old = _below_minimum(name, ver)
            checks.append(
                {
                    "name": f"tool:{name}",
                    "status": "fail" if too_old else "ok",
                    "required": True,
                    "detail": f"{ver} ({resolved})" + (f": {too_old}" if too_old else ""),
                }
            )
        else:
            checks.append(
                {
                    "name": f"tool:{name}",
                    "status": "fail",
                    "required": True,
                    "detail": f"not found on PATH ({INSTALL_HINTS.get(name, f'install {name}')})",
                }
            )

    checks.extend(_env_checks())

    adc_ok, adc_detail = _check_adc(root)
    checks.append(
        {
            "name": "adc_token",
            "status": "ok" if adc_ok else "fail",
            "required": True,
            "detail": adc_detail,
        }
    )

    lock_ok, lock_detail = _check_uv_lock(root)
    checks.append(
        {
            "name": "uv_lock_frozen",
            "status": "ok" if lock_ok else "fail",
            "required": True,
            "detail": lock_detail,
        }
    )

    state_ok, state_detail = _check_local_state_dir(root, env)
    checks.append(
        {
            "name": "local_state_dir",
            "status": "ok" if state_ok else "fail",
            "required": True,
            "detail": state_detail,
        }
    )

    from esmeralda.ops import state

    checks.append(state.doctor_check(root, env))

    from esmeralda.ops import guard

    terms = guard.terms_status(root)
    checks.append(
        {
            "name": "guard_local_markers",
            "status": "warn" if terms.get("error") else "ok",
            "required": False,
            "detail": terms.get("error")
            or (
                f"{terms['terms']} local marker term(s) in {terms['path']}"
                if terms["configured"]
                else f"no local marker terms file ({terms['path']}); esmeralda guard runs the built-in rules only"
            ),
        }
    )

    envoy_warnings = _check_envoy_agent_hosts(root, env)
    checks.append(
        {
            "name": "envoy_agent_hosts",
            "status": "warn" if envoy_warnings else "ok",
            "required": False,
            "detail": envoy_warnings[0] if envoy_warnings else "no agent hosts routed through Envoy",
        }
    )

    ok = all(c["status"] == "ok" for c in checks if c["required"])
    return {
        "env": env,
        "ok": ok,
        "failed": sum(1 for c in checks if c["status"] == "fail" and c["required"]),
        "warnings": sum(1 for c in checks if c["status"] == "warn"),
        "checks": checks,
    }


def _check_envoy_agent_hosts(root: Path, env: str) -> list[str]:
    from esmeralda.catalog.resolver import CatalogError, envoy_agent_host_warnings, resolved_path

    try:
        gw = gateways_block(root, env)
        path = resolved_path(root, env)
        if not path.is_file():
            return []
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (CatalogError, OpsError, OSError, json.JSONDecodeError):
        return []
    return envoy_agent_host_warnings(doc.get("catalog") or {}, gw)


# (pattern, hint): the first match wins. Patterns are matched case-insensitively against stderr.
_HINTS = [
    (
        r"reauthentication|gcloud auth login|refresh token.*(expired|revoked)|invalid_grant|token has been expired",
        "gcloud auth expired: run `gcloud auth login` and `gcloud auth application-default login`",
    ),
    (
        r"could not find default credentials|default credentials were not found|application default credentials",
        "no Application Default Credentials: run `gcloud auth application-default login`",
    ),
    (
        r"ESMERALDA_BILLING_ACCOUNT",
        "ESMERALDA_BILLING_ACCOUNT is not set: add it to the user-local env file "
        "~/.config/esmeralda/env (or the file named by $ESMERALDA_ENV_FILE; outside the repo, chmod 600, "
        f"never commit it; template: {envfile.EXAMPLE_FILE}), export it, or set it in the MCP client's env",
    ),
    (
        r"is a dependency of .* but detected no outputs",
        "a dependency of this unit has not been applied yet (Terragrunt found no outputs): apply the "
        "dependency first (`esmeralda apply <unit>`). On a fresh environment `deploy --dry-run` can only "
        "plan layers 0-1; deploy layer by layer",
    ),
    (
        # A bare "403" also matches the milliseconds of a Terragrunt timestamp ("19:45:29.403 STDOUT ..."):
        # only a status code named as one ("googleapi: Error 403", "HTTP 403", "403 Forbidden") counts.
        r"permission[_ ]denied|\b(?:error|http|status|code|forbidden)[\s:=]+403\b|\b403 forbidden\b"
        r"|does not have .*permission",
        "permission denied: check the active account (`gcloud auth list`) and its IAM roles on the project",
    ),
    (r"error acquiring the state lock", "state is locked by another run: wait for it, or check for a stuck lock"),
    (
        r"no such host|connection refused|i/o timeout|network is unreachable",
        "network error reaching Google APIs: check connectivity / proxy settings",
    ),
    (
        r"does not match any of the checksums",
        "provider plugin cache conflict (TF_PLUGIN_CACHE_DIR is not safe for Terragrunt's parallel dependency inits): "
        "unset TF_PLUGIN_CACHE_DIR and set TG_PROVIDER_CACHE=1 in the MCP server's environment",
    ),
    (
        r"terraform init|module not installed|provider.*not.*installed|inconsistent dependency lock",
        "Terraform needs init: run `terragrunt init` in the unit (or let plan re-run init)",
    ),
]


def hint(text: str) -> str | None:
    for pattern, message in _HINTS:
        if re.search(pattern, text, re.IGNORECASE):
            return message
    return None


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# Terragrunt log prefix: "03:12:25.595 ERROR  " / "INFO   [unit] "
_TG_PREFIX = re.compile(r"^\s*\d\d:\d\d:\d\d(\.\d+)?\s+(ERROR|WARN|INFO|DEBUG|STDERR|STDOUT)\s+(\[[^\]]*\]\s+)?")
# Terragrunt v1: "error occurred:" then "* <cause>" bullets; "TIP (debugging-docs): ..." is generic advice
_TG_ERROR_OCCURRED = re.compile(r"^errors? occurred:?$", re.IGNORECASE)
_TG_TIP = re.compile(r"^TIP \([^)]*\):")
# Absolute checkout paths in Terragrunt messages ("/home/.../infrastructure/live/dev/layer-1-projects")
_LIVE_PATH = re.compile(r"(?:/[^\s/\"']+)*/infrastructure/live/")


def error_lines(text: str, limit: int = 6) -> list[str]:
    """The informative lines of a failing command's output: ``Error:`` lines first, else the tail.

    Terragrunt v1 prints ``error occurred:`` followed by the causes as ``* ...`` bullets that carry
    no ``Error:`` marker: those bullets are kept, the generic ``TIP (...)`` lines are dropped, and
    absolute paths up to ``infrastructure/live/`` are shortened to the unit path. Lines are kept whole:
    provider errors put their cause at the end of a long line ("... both failed. Final error: ...").
    """
    lines = []
    for raw in text.splitlines():
        line = _TG_PREFIX.sub("", _ANSI.sub("", raw)).strip().strip("│╷╵").strip()
        line = _LIVE_PATH.sub("", line)
        if line and not _TG_TIP.match(line) and line not in lines:
            lines.append(line)
    after_tg_error = False
    errors = []
    for line in lines:
        if _TG_ERROR_OCCURRED.match(line):
            after_tg_error = True
            continue
        if re.search(r"\bError:|\bERROR:|failed", line) or (after_tg_error and line.startswith("* ")):
            errors.append(line)
    picked = errors or [line for line in lines if re.search(r"error", line, re.I)] or lines
    return picked[-limit:]


def failure(what: str, result: subprocess.CompletedProcess[str]) -> OpsError:
    """An OpsError for a failed command, with the matched hint and the key error lines."""
    text = f"{result.stderr}\n{result.stdout}"
    found = hint(text)
    details = " | ".join(error_lines(text))
    prefix = f"{what} failed (exit {result.returncode})"
    return OpsError(f"{prefix}: {found}. Details: {details}" if found else f"{prefix}: {details}")


def short(value: Any, limit: int = 300) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"
