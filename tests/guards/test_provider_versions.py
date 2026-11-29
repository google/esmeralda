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

"""Provider versions are decided in one place: ``infrastructure/versions.yaml``.

``infrastructure/live/root.hcl`` pins every provider of every unit to the exact version in that file
and writes the single committed lock file, ``infrastructure/.terraform.lock.hcl``, into each unit
before init. Without the pin each checkout or worktree resolved the newest version the modules allow,
and a state written by a newer provider could no longer be planned by an older one ("Resource
instance managed by newer provider version").

These tests check that every provider is exactly pinned (one version for all units), that the lock
file matches the pin with checksums for every platform and is the only tracked lock, that every
module's own ``required_providers`` constraints accept the pin (local child modules included; remote
modules are covered by ``terraform init``), and that ``root.hcl`` really generates the pin and the lock.
"""

from __future__ import annotations

import pathlib
import re
import subprocess

import pytest
import yaml

from esmeralda.ops import provider_lock

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
VERSIONS = REPO_ROOT / "infrastructure/versions.yaml"
LIVE = REPO_ROOT / "infrastructure/live"
MODULES = REPO_ROOT / "infrastructure/modules"
ROOT_HCL = LIVE / "root.hcl"
ENVS = ("dev", "prd", "shared")

EXACT_RE = re.compile(r"^\d+\.\d+\.\d+$")
UNIT_SOURCE_RE = re.compile(r'^\s*source\s*=\s*"[^"]*modules//([^"?]+)"', re.MULTILINE)
LOCAL_MODULE_RE = re.compile(r'\bsource\s*=\s*"(\.\.?/[^"]+)"')
REQUIRED_PROVIDERS_RE = re.compile(r"\brequired_providers\s*\{")
ENTRY_RE = re.compile(r"([\w-]+)\s*=\s*\{([^{}]*)\}")
ATTR_RE = {k: re.compile(rf'\b{k}\s*=\s*"([^"]*)"') for k in ("source", "version")}


def _versions() -> dict:
    return yaml.safe_load(VERSIONS.read_text())


def _units() -> dict[str, list[pathlib.Path]]:
    """``{unit path below the env dir: [unit dirs in each env]}``."""
    units: dict[str, list[pathlib.Path]] = {}
    for env in ENVS:
        for hcl in (LIVE / env).rglob("terragrunt.hcl"):
            if ".terragrunt-cache" in hcl.parts:
                continue
            units.setdefault(str(hcl.parent.relative_to(LIVE / env)), []).append(hcl.parent)
    return units


def _module_of(unit_dir: pathlib.Path) -> pathlib.Path:
    match = UNIT_SOURCE_RE.search((unit_dir / "terragrunt.hcl").read_text())
    assert match, f"{unit_dir}: terraform.source must point to infrastructure/modules//<path>"
    return MODULES / match.group(1).strip("/")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"\s(?:#|//)", " " + line, maxsplit=1)[0][1:] for line in text.splitlines())


def _block(text: str, start: int) -> str:
    depth, i = 1, start
    while depth and i < len(text):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        i += 1
    return text[start : i - 1]


def _constraints(module: pathlib.Path, seen: set[pathlib.Path] | None = None) -> list[tuple[str, str, str]]:
    """``(source, constraint, where)`` for every versioned provider requirement of ``module`` and
    its local child modules."""
    seen = set() if seen is None else seen
    module = module.resolve()
    if module in seen:
        return []
    seen.add(module)
    found = []
    for tf in sorted(module.glob("*.tf")):
        text = _strip_comments(tf.read_text())
        for match in REQUIRED_PROVIDERS_RE.finditer(text):
            for name, body in ENTRY_RE.findall(_block(text, match.end())):
                source = ATTR_RE["source"].search(body)
                version = ATTR_RE["version"].search(body)
                if version:
                    src = source.group(1) if source else f"hashicorp/{name}"
                    found.append((src, version.group(1), str(tf.relative_to(REPO_ROOT))))
        for child in LOCAL_MODULE_RE.findall(text):
            found += _constraints(module / child, seen)
    return found


def _parse(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def satisfies(version: str, constraint: str) -> bool:
    """Terraform version constraint semantics (``=``, ``!=``, ``>``, ``>=``, ``<``, ``<=``, ``~>``)."""
    v = _parse(version)
    for part in constraint.split(","):
        match = re.fullmatch(r"\s*(=|!=|>=|<=|>|<|~>)?\s*v?([\d.]+)\s*", part)
        assert match, f"unsupported version constraint {constraint!r}"
        op, raw = match.group(1) or "=", match.group(2)
        c = _parse(raw)
        pad = lambda t: t + (0,) * (3 - len(t))  # noqa: E731
        if op == "~>":
            upper = list(c[:-1]) if len(c) > 1 else [c[0]]
            upper[-1] += 1
            if not (pad(v) >= pad(c) and pad(v) < pad(tuple(upper))):
                return False
            continue
        ok = {
            "=": pad(v) == pad(c), "!=": pad(v) != pad(c), ">": pad(v) > pad(c),
            ">=": pad(v) >= pad(c), "<": pad(v) < pad(c), "<=": pad(v) <= pad(c),
        }[op]  # fmt: skip
        if not ok:
            return False
    return True


def test_satisfies() -> None:
    assert satisfies("8.12.0", ">= 5.0")
    assert not satisfies("8.12.0", "~> 5.0")
    assert satisfies("5.45.2", "~> 5.0")
    assert not satisfies("5.1.0", "~> 5.0.1")
    assert satisfies("8.12.0", ">= 8.4.0, < 9.0.0")
    assert not satisfies("7.46.2", ">= 8.4.0, < 9.0.0")
    assert satisfies("3.3.2", "3.3.2")


def test_constraints_follow_local_child_modules() -> None:
    found = _constraints(MODULES / "4-governance")
    wheres = {where for _, _, where in found}
    assert "infrastructure/modules/4-governance/main.tf" in wheres
    assert "infrastructure/modules/4-governance/modules/6_agent_gateway/main.tf" in wheres
    assert ("hashicorp/google-beta", ">= 8.4.0, < 9.0.0") in {(s, c) for s, c, _ in found}


def test_every_provider_is_exactly_pinned() -> None:
    providers = _versions()["providers"]
    assert {"google", "google-beta"} <= set(providers), "google and google-beta must be pinned"
    for name, entry in providers.items():
        assert entry.get("source") == f"hashicorp/{name}", f"{name}: source must be hashicorp/{name}"
        assert EXACT_RE.match(str(entry.get("version", ""))), f"{name}: version must be exact x.y.z"


def test_one_version_per_provider() -> None:
    """A single lock file means a single version per provider: no per-unit exceptions."""
    assert set(_versions()) == {"providers"}, "versions.yaml holds only `providers` (one version each)"


def test_lock_matches_the_pin() -> None:
    result = provider_lock.check(REPO_ROOT)
    assert result["status"] == "ok", "\n".join([result["detail"], *result["problems"]])


def test_the_central_lock_is_the_only_tracked_lock() -> None:
    tracked = subprocess.run(
        ["git", "ls-files", "--", "infrastructure"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    locks = sorted(p for p in tracked if p.endswith(".terraform.lock.hcl"))
    assert locks == [str(provider_lock.LOCK)], (
        f"tracked lock files under infrastructure/: {locks}; the only one must be {provider_lock.LOCK} "
        "(units get it from root.hcl; per-unit or per-module copies stay gitignored)"
    )


@pytest.mark.parametrize("unit", sorted(_units()))
def test_module_constraints_accept_the_pin(unit: str) -> None:
    pins = {e["source"]: str(e["version"]) for e in _versions()["providers"].values()}
    for unit_dir in _units()[unit]:
        for source, constraint, where in _constraints(_module_of(unit_dir)):
            assert source in pins, f"{where}: {source} is not pinned in infrastructure/versions.yaml"
            assert satisfies(pins[source], constraint), (
                f"{unit_dir.relative_to(REPO_ROOT)}: {where} requires {source} {constraint!r}, but every unit "
                f"runs {pins[source]} (infrastructure/versions.yaml). Modules declare minimums only: loosen the "
                "constraint, or change the pin for every unit"
            )


def test_root_hcl_generates_the_pin_and_the_lock() -> None:
    text = _strip_comments(ROOT_HCL.read_text())
    assert 'find_in_parent_folders("versions.yaml")' in text, "root.hcl must read infrastructure/versions.yaml"
    match = re.search(r'generate\s+"provider_versions"\s*\{', text)
    assert match, 'root.hcl must have a generate "provider_versions" block'
    block = _block(text, match.end())
    assert re.search(r'path\s*=\s*"[\w-]+_override\.tf"', block), "the pin must be an _override.tf file"
    assert 'version = "= ${p.version}"' in block, "the generated constraint must be exact (= x.y.z)"
    assert "for name, p in local.versions.providers" in block, "every pinned provider must be generated"
    match = re.search(r'generate\s+"provider_lock"\s*\{', text)
    assert match, 'root.hcl must have a generate "provider_lock" block'
    block = _block(text, match.end())
    assert re.search(r'path\s*=\s*"\.terraform\.lock\.hcl"', block), "the lock must be written as .terraform.lock.hcl"
    assert re.search(r'if_exists\s*=\s*"overwrite"', block), "the lock must overwrite any copy in the unit"
    assert re.search(r'file\("\$\{dirname\(local\.versions_file\)\}/\.terraform\.lock\.hcl"\)', text), (
        "the lock contents must be infrastructure/.terraform.lock.hcl"
    )
    assert re.search(r"copy_terraform_lock_file\s*=\s*false", text), (
        "root.hcl must set copy_terraform_lock_file = false, so units never keep their own lock file"
    )
