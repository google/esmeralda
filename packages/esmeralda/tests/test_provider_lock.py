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

"""esmeralda.ops.provider_lock: the provider pin and its single lock file (terraform faked)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from esmeralda import cli
from esmeralda.ops import provider_lock, repo
from esmeralda.ops.repo import OpsError

VERSIONS = """providers:
  google: { source: hashicorp/google, version: "8.12.0" }
  random: { source: hashicorp/random, version: "3.9.1" }
"""


def _entry(name: str, version: str, n_h1: int = 3) -> str:
    hashes = "".join(f'    "h1:{name}-{version}-{i}=",\n' for i in range(n_h1)) + '    "zh:00",\n'
    return (
        f'provider "registry.terraform.io/hashicorp/{name}" {{\n  version     = "{version}"\n'
        f'  constraints = "= {version}"\n  hashes = [\n{hashes}  ]\n}}\n\n'
    )


@pytest.fixture
def tree(tmp_path):
    (tmp_path / "infrastructure/live").mkdir(parents=True)
    (tmp_path / "infrastructure/live/root.hcl").write_text("")
    (tmp_path / provider_lock.VERSIONS).write_text(VERSIONS)
    return tmp_path


@pytest.fixture
def fake_tf(monkeypatch):
    """Fakes ``terraform providers lock``: writes a lock with the versions of the generated versions.tf."""
    calls = []

    def run(cmd, *, cwd, timeout, what):
        calls.append(cmd)
        tf = (Path(cwd) / "versions.tf").read_text()
        assert 'version = "= 8.12.0"' in tf and 'source  = "hashicorp/random"' in tf
        (Path(cwd) / ".terraform.lock.hcl").write_text(_entry("google", "8.12.0") + _entry("random", "3.9.1"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(repo, "run", run)
    monkeypatch.setattr(repo, "which", lambda binary: f"/usr/bin/{binary}")
    return calls


def test_pins_validates_versions_yaml(tree):
    assert provider_lock.pins(tree)["google"] == {"source": "hashicorp/google", "version": "8.12.0"}
    (tree / provider_lock.VERSIONS).write_text('providers:\n  google: { source: hashicorp/google, version: ">= 8" }\n')
    with pytest.raises(OpsError, match="exact x.y.z"):
        provider_lock.pins(tree)


def test_lock_generates_the_single_lock_from_the_pin(tree, fake_tf):
    data = provider_lock.lock(tree)
    assert fake_tf == [[
        "terraform", "providers", "lock", "-no-color",
        "-platform=linux_amd64", "-platform=darwin_arm64", "-platform=darwin_amd64",
    ]]  # fmt: skip
    assert data["exit_code"] == 0 and data["changed"] is True, data
    assert provider_lock.lock(tree)["changed"] is False


def test_lock_reports_terraform_failures(tree, monkeypatch):
    monkeypatch.setattr(repo, "which", lambda binary: f"/usr/bin/{binary}")
    monkeypatch.setattr(repo, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "Error: no network"))
    with pytest.raises(OpsError, match="providers lock` failed: Error: no network"):
        provider_lock.lock(tree)


def test_check_flags_drift_missing_hashes_and_extras(tree):
    assert provider_lock.check(tree)["problems"] == [f"{provider_lock.LOCK} not found"]
    lock = tree / provider_lock.LOCK
    lock.write_text(_entry("google", "8.12.0") + _entry("random", "3.9.1"))
    assert provider_lock.check(tree)["status"] == "ok"
    lock.write_text(_entry("google", "8.11.0") + _entry("random", "3.9.1", n_h1=1) + _entry("tls", "4.4.2"))
    problems = "\n".join(provider_lock.check(tree)["problems"])
    assert "hashicorp/google 8.11.0, infrastructure/versions.yaml pins 8.12.0" in problems
    assert "hashicorp/random lacks checksums" in problems
    assert "hashicorp/tls is not in infrastructure/versions.yaml" in problems
    lock.write_text(_entry("google", "8.12.0"))
    assert "hashicorp/random missing" in "\n".join(provider_lock.check(tree)["problems"])


def test_cli_terraform_check(tree, capsys):
    assert cli.main(["lock", "--terraform", "--check", "--repo", str(tree)]) == 1
    (tree / provider_lock.LOCK).write_text(_entry("google", "8.12.0") + _entry("random", "3.9.1"))
    assert cli.main(["lock", "--terraform", "--check", "--repo", str(tree)]) == 0
    assert "matches infrastructure/versions.yaml (google 8.12.0, random 3.9.1)" in capsys.readouterr().out
    assert cli.main(["lock", "--terraform", "urllib3", "--repo", str(tree)]) != 0
