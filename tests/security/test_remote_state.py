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

"""Security and backend contract tests for remote GCS Terraform state (Layer 0 + root.hcl)."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
CICD_DIR = REPO_ROOT / "infrastructure/modules/0-cicd"
LIVE_DIR = REPO_ROOT / "infrastructure/live"
ROOT_HCL = LIVE_DIR / "root.hcl"


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _extract_resource_block(text: str, resource_type: str, name: str) -> str:
    pattern = re.compile(rf'^resource\s+"{re.escape(resource_type)}"\s+"{re.escape(name)}"\s*\{{', re.MULTILINE)
    match = pattern.search(text)
    assert match, f'resource "{resource_type}" "{name}" not found'
    depth, idx = 1, match.end()
    while depth and idx < len(text):
        depth += {"{": 1, "}": -1}.get(text[idx], 0)
        idx += 1
    return text[match.end() : idx - 1]


def test_layer0_tfstate_bucket_is_hardened() -> None:
    """Layer 0 tfstate GCS bucket enforces UBLA, PAP, versioning, soft delete, lifecycle, and force_destroy=false."""
    main_tf = _strip_comments((CICD_DIR / "main.tf").read_text(encoding="utf-8"))
    body = _extract_resource_block(main_tf, "google_storage_bucket", "tfstate")

    assert re.search(r"uniform_bucket_level_access\s*=\s*true\b", body), "tfstate bucket must enable UBLA"
    assert re.search(r'public_access_prevention\s*=\s*"enforced"', body), "tfstate bucket must enforce PAP"
    assert re.search(r"force_destroy\s*=\s*false\b", body), "tfstate bucket must set force_destroy = false"
    assert re.search(r"versioning\s*\{[^}]*enabled\s*=\s*true", body, re.S), "tfstate bucket must enable versioning"
    assert re.search(
        r"soft_delete_policy\s*\{[^}]*retention_duration_seconds\s*=\s*604800", body, re.S
    ), "tfstate bucket must configure 7-day soft_delete_policy"
    assert re.search(
        r"lifecycle_rule\s*\{[^}]*num_newer_versions\s*=\s*30[^}]*with_state\s*=\s*\"ARCHIVED\"",
        body,
        re.S,
    ), "tfstate bucket must prune archived versions beyond 30 newer versions"
    assert re.search(r"location\s*=\s*var\.region\b", body), "tfstate bucket must live in var.region"
    assert 'name                        = "${google_project.cicd.project_id}-tfstate"' in body or re.search(
        r'name\s*=\s*"\$\{google_project\.cicd\.project_id\}-tfstate"', body
    ), "tfstate bucket name must be deterministic from the CI/CD project ID"


def test_layer0_exports_tfstate_bucket_outputs() -> None:
    outputs_tf = _strip_comments((CICD_DIR / "outputs.tf").read_text(encoding="utf-8"))
    assert re.search(r'output\s+"tfstate_bucket_name"\s*\{[^}]*google_storage_bucket\.tfstate\.name', outputs_tf, re.S)
    assert re.search(
        r'output\s+"tfstate_bucket_url"\s*\{[^}]*gs://\$\{google_storage_bucket\.tfstate\.name\}', outputs_tf, re.S
    )


def test_root_hcl_supports_dual_local_and_gcs_backends_without_hardcoded_bucket() -> None:
    """root.hcl defaults to local .local_states and switches to GCS when ESMERALDA_STATE_BUCKET is set."""
    root_hcl = _strip_comments(ROOT_HCL.read_text(encoding="utf-8"))

    assert 'get_env("ESMERALDA_STATE_BUCKET", "")' in root_hcl
    assert 'backend_type = local.state_bucket != "" ? "gcs" : "local"' in root_hcl
    assert "skip_bucket_creation = true" in root_hcl
    assert "prefix               = path_relative_to_include()" in root_hcl or re.search(
        r"prefix\s*=\s*path_relative_to_include\(\)", root_hcl
    )
    assert ".local_states/${path_relative_to_include()}/terraform.tfstate" in root_hcl

    # Public repo env.yaml files must keep state_bucket empty so no real bucket ID is ever committed.
    for env_name in ("shared", "dev", "prd"):
        text = _strip_comments((LIVE_DIR / env_name / "env.yaml").read_text(encoding="utf-8"))
        match = re.search(r'state_bucket\s*=\s*"([^"]*)"', text)
        assert match and match.group(1) == "", f"{env_name}/env.yaml must keep state_bucket empty in the public repo"


def _find_terragrunt() -> str | None:
    home_tg = pathlib.Path.home() / ".terragrunt" / "bin" / "terragrunt"
    if home_tg.is_file():
        return str(home_tg)
    return shutil.which("terragrunt")


@pytest.mark.skipif(_find_terragrunt() is None, reason="terragrunt not installed")
def test_root_hcl_renders_both_local_and_gcs_backends_offline() -> None:
    """Offline `terragrunt render` verifies local default and GCS opt-in on a real unit."""
    tg = _find_terragrunt()
    assert tg is not None
    unit_dir = LIVE_DIR / "shared" / "layer-0-cicd"
    base_env = {**os.environ, "ESMERALDA_BILLING_ACCOUNT": "SYNTHETIC-BILLING"}
    base_env.pop("ESMERALDA_STATE_BUCKET", None)

    local_res = subprocess.run(
        [tg, "render", "--format=json"], cwd=unit_dir, env=base_env, capture_output=True, text=True
    )
    assert local_res.returncode == 0, local_res.stderr
    local_rs = json.loads(local_res.stdout)["remote_state"]
    assert local_rs["backend"] == "local"
    assert local_rs["config"]["path"].endswith("/.local_states/shared/layer-0-cicd/terraform.tfstate")

    gcs_env = {**base_env, "ESMERALDA_STATE_BUCKET": "synthetic-tfstate-bucket"}
    gcs_res = subprocess.run([tg, "render", "--format=json"], cwd=unit_dir, env=gcs_env, capture_output=True, text=True)
    assert gcs_res.returncode == 0, gcs_res.stderr
    gcs_rs = json.loads(gcs_res.stdout)["remote_state"]
    assert gcs_rs["backend"] == "gcs"
    assert gcs_rs["config"]["bucket"] == "synthetic-tfstate-bucket"
    assert gcs_rs["config"]["prefix"] == "shared/layer-0-cicd"
    assert str(gcs_rs["config"]["skip_bucket_creation"]).lower() == "true"
