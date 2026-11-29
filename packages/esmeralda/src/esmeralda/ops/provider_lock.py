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

"""The Terraform provider pin (``infrastructure/versions.yaml``) and its lock file.

``infrastructure/live/root.hcl`` pins every provider of every Terragrunt unit to the exact version
in ``versions.yaml`` and writes ``infrastructure/.terraform.lock.hcl`` (committed, the only lock
file in the repository) into the unit before ``terraform init``, so every checkout, worktree and CI
run installs the same providers and verifies their checksums.

* ``lock`` (``esmeralda lock --terraform``): regenerates the lock file from ``versions.yaml`` with
  ``terraform providers lock`` (registry access; no Terragrunt, no state), with checksums for every
  platform in ``PLATFORMS``.
* ``check`` (``esmeralda lock --terraform --check``, ``tests/guards/test_provider_versions.py``):
  offline. The lock has exactly the providers and versions of ``versions.yaml``, each with a
  checksum per platform.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path
from typing import Any

import yaml

from esmeralda.ops import repo
from esmeralda.ops.repo import OpsError

VERSIONS = Path("infrastructure/versions.yaml")
LOCK = Path("infrastructure/.terraform.lock.hcl")
PLATFORMS = ("linux_amd64", "darwin_arm64", "darwin_amd64")
REGISTRY = "registry.terraform.io"
FIX_HINT = "run `esmeralda lock --terraform` and commit infrastructure/.terraform.lock.hcl"

_EXACT_RE = re.compile(r"^\d+\.\d+\.\d+$")
_BLOCK_RE = re.compile(r'^provider\s+"([^"]+)"\s*\{(.*?)^\}', re.MULTILINE | re.DOTALL)
_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"', re.MULTILINE)
_HASH_RE = re.compile(r'"((?:h1|zh):[^"]+)"')


def pins(root: Path) -> dict[str, dict[str, str]]:
    """``{name: {"source": "hashicorp/x", "version": "x.y.z"}}`` from ``versions.yaml`` (validated)."""
    try:
        data = yaml.safe_load((root / VERSIONS).read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise OpsError(f"cannot read {VERSIONS}: {exc}") from exc
    providers = (data or {}).get("providers") or {}
    if not providers:
        raise OpsError(f"{VERSIONS}: no providers")
    result = {}
    for name, entry in providers.items():
        source, version = str((entry or {}).get("source", "")), str((entry or {}).get("version", ""))
        if not re.fullmatch(r"[\w-]+/[\w-]+", source) or not _EXACT_RE.match(version):
            raise OpsError(f"{VERSIONS}: {name} needs a source (namespace/name) and an exact x.y.z version")
        result[str(name)] = {"source": source, "version": version}
    return result


def parse(text: str) -> dict[str, dict[str, Any]]:
    """``{provider address: {"version": str, "hashes": [str]}}`` from a ``.terraform.lock.hcl``."""
    providers = {}
    for match in _BLOCK_RE.finditer(text):
        version = _VERSION_RE.search(match.group(2))
        providers[match.group(1)] = {
            "version": version.group(1) if version else "",
            "hashes": _HASH_RE.findall(match.group(2)),
        }
    return providers


def versions_tf(providers: dict[str, dict[str, str]]) -> str:
    """A root module that requires exactly the pinned providers (input of ``providers lock``)."""
    entries = "".join(
        f'    {name} = {{\n      source  = "{p["source"]}"\n      version = "= {p["version"]}"\n    }}\n'
        for name, p in providers.items()
    )
    return f"terraform {{\n  required_providers {{\n{entries}  }}\n}}\n"


def check(root: Path) -> dict[str, Any]:
    """``{"status": "ok" | "stale", "problems": [...], "detail": str}`` (offline)."""
    providers = pins(root)
    problems: list[str] = []
    path = root / LOCK
    if not path.is_file():
        return {"status": "stale", "problems": [f"{LOCK} not found"], "detail": f"{LOCK} not found: {FIX_HINT}"}
    locked = parse(path.read_text())
    expected = {f"{REGISTRY}/{p['source']}": p["version"] for p in providers.values()}
    for address, version in expected.items():
        entry = locked.get(address)
        if entry is None:
            problems.append(f"{LOCK}: {address} missing (pinned {version})")
            continue
        if entry["version"] != version:
            problems.append(f"{LOCK}: {address} {entry['version']}, {VERSIONS} pins {version}")
        h1 = [h for h in entry["hashes"] if h.startswith("h1:")]
        if len(h1) < len(PLATFORMS) or not any(h.startswith("zh:") for h in entry["hashes"]):
            problems.append(f"{LOCK}: {address} lacks checksums for {', '.join(PLATFORMS)} ({len(h1)} h1)")
    for address in sorted(set(locked) - set(expected)):
        problems.append(f"{LOCK}: {address} is not in {VERSIONS}")
    summary = ", ".join(f"{n} {p['version']}" for n, p in providers.items())
    detail = f"{LOCK} matches {VERSIONS} ({summary})"
    if problems:
        detail = f"{len(problems)} provider lock problem(s): {FIX_HINT}"
    return {
        "status": "stale" if problems else "ok",
        "problems": problems,
        "versions": {n: p["version"] for n, p in providers.items()},
        "detail": detail,
    }


def _terraform() -> str:
    for binary in ("terraform", "tofu"):
        if repo.which(binary):
            return binary
    raise OpsError(f"terraform not found on PATH: {repo.INSTALL_HINTS['terraform']}")


def lock(root: Path, *, timeout: float = 900.0) -> dict[str, Any]:
    """Rewrites ``infrastructure/.terraform.lock.hcl`` from ``versions.yaml`` (see the module docstring)."""
    providers = pins(root)
    tf = _terraform()
    before = (root / LOCK).read_text() if (root / LOCK).is_file() else None
    with tempfile.TemporaryDirectory(prefix="esmeralda-tflock-") as work:
        (Path(work) / "versions.tf").write_text(versions_tf(providers))
        cmd = [tf, "providers", "lock", "-no-color", *(f"-platform={p}" for p in PLATFORMS)]
        res = repo.run(cmd, cwd=Path(work), timeout=timeout, what="terraform providers lock")
        if res.returncode != 0:
            raise OpsError(f"`terraform providers lock` failed: {(res.stderr or res.stdout).strip()[-600:]}")
        text = (Path(work) / ".terraform.lock.hcl").read_text()
    (root / LOCK).write_text(text)
    result = check(root)
    return {
        "changed": text != before,
        "lock": str(LOCK),
        "check": result,
        "exit_code": 0 if result["status"] == "ok" else 1,
    }
