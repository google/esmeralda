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

"""Offline security and infrastructure contract guards for the governed GitHub MCP server."""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
APP_DIR = REPO_ROOT / "apps/mcps/github-mcp"
MOD_DIR = REPO_ROOT / "infrastructure/modules/5-workloads/mcps/github-mcp"
LIVE_DIR = REPO_ROOT / "infrastructure/live"
CLOUDBUILD = REPO_ROOT / ".cloudbuild/github-mcp.yaml"
CANONICAL_CALLER_GUARD = REPO_ROOT / "packages/esmeralda/src/esmeralda/attribution.py"

EXPECTED_TOOLS = {
    "github_get_issue",
    "github_list_issues",
    "github_get_pr",
    "github_list_prs",
    "github_get_pr_diff",
    "github_get_pr_checks",
    "github_comment_issue",
    "github_create_pr_review",
    "github_create_pr",
}
FORBIDDEN_TOOLS = {
    "merge_pr",
    "github_merge_pr",
    "delete_branch",
    "github_delete_branch",
    "push_files",
    "github_push_files",
    "create_release",
    "github_create_release",
    "update_branch_protection",
    "github_update_branch_protection",
}


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _load_env_locals(env: str) -> dict:
    spec = importlib.util.spec_from_file_location(
        "_repo_guards", REPO_ROOT / "tests/guards/test_repo_guards.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.load_env_locals(LIVE_DIR / env / "env.yaml")


def test_github_mcp_dockerfile_and_cloudbuild_are_pinned_non_root_and_secret_free():
    dockerfile = (APP_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM python:3.12-slim" in dockerfile
    assert "ghcr.io/astral-sh/uv:0.9.30" in dockerfile
    assert "--require-hashes" in dockerfile
    assert "USER 65532:65532" in dockerfile
    for secret_key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_APP_PRIVATE_KEY", "PASSWORD", "SECRET"):
        assert not re.search(rf"^(ENV|ARG)\b.*{secret_key}", dockerfile, re.M), secret_key

    pipeline = CLOUDBUILD.read_text(encoding="utf-8")
    assert "_IMAGE: 'github-mcp'" in pipeline
    assert "IMAGE_DIGEST=" in pipeline


def test_github_mcp_tools_spec_and_vendored_caller_guard():
    spec = json.loads((APP_DIR / "tools.json").read_text(encoding="utf-8"))
    names = {tool["name"] for tool in spec["tools"]}
    assert names == EXPECTED_TOOLS
    assert names.isdisjoint(FORBIDDEN_TOOLS)

    assert (APP_DIR / "caller_guard.py").read_bytes() == CANONICAL_CALLER_GUARD.read_bytes()
    main_py = (APP_DIR / "main.py").read_text(encoding="utf-8")
    assert "from caller_guard import CallerGuard" in main_py
    assert re.search(r"^app = CallerGuard\(", main_py, re.MULTILINE)


def test_github_mcp_terraform_module_enforces_least_privilege_and_secret_manager():
    main_tf = _strip_comments((MOD_DIR / "main.tf").read_text(encoding="utf-8"))
    vars_tf = _strip_comments((MOD_DIR / "variables.tf").read_text(encoding="utf-8"))

    # Wraps the canonical mcp-service module (internal ingress, digest pinning, Agent Registry).
    assert 'source = "../../services/mcp-service"' in main_tf
    assert "secret_env_vars" in main_tf
    assert "GITHUB_APP_PRIVATE_KEY" in main_tf
    assert "terraform_data" in main_tf

    # Never exposes plaintext private key or token Terraform variables.
    assert 'variable "github_app_private_key"' not in vars_tf
    assert 'variable "github_token"' not in vars_tf
    assert 'variable "github_app_private_key_secret_id"' in vars_tf
    assert 'variable "github_token_secret_id"' in vars_tf

    # Safe defaults: APPROVE disabled, upstream writes denied, read/write allowlists empty by default.
    assert re.search(r'variable "allow_pr_approve"\s*\{[^}]*default\s*=\s*false', vars_tf, re.S)
    assert re.search(r'variable "allowed_write_repos"\s*\{[^}]*default\s*=\s*\[\s*\]', vars_tf, re.S)
    assert re.search(r'variable "denied_write_repos"\s*\{[^}]*google/esmeralda', vars_tf, re.S)


def test_github_mcp_live_units_and_env_yaml_have_dev_prd_parity_and_prd_disabled():
    dev_hcl = (LIVE_DIR / "dev/layer-5-workloads/mcps/github-mcp/terragrunt.hcl").read_text(encoding="utf-8")
    prd_hcl = (LIVE_DIR / "prd/layer-5-workloads/mcps/github-mcp/terragrunt.hcl").read_text(encoding="utf-8")
    assert dev_hcl.splitlines()[1:] == prd_hcl.splitlines()[1:]

    for env_name, hcl in (("dev", dev_hcl), ("prd", prd_hcl)):
        clean = _strip_comments(hcl)
        assert "exclude {" in clean and "!local.enabled" in clean, env_name
        assert 'source = "../../../../../modules//5-workloads/mcps/github-mcp"' in clean, env_name
        assert "otlp_endpoint" in clean and "telemetry.otlp_endpoint" in clean, env_name
        assert 'get_env("ESMERALDA_GITHUB_MCP_APP_ID", "")' in clean, env_name
        assert 'get_env("ESMERALDA_GITHUB_MCP_INSTALLATION_ID", "")' in clean, env_name
        assert 'get_env("ESMERALDA_GITHUB_MCP_WRITE_REPOS", "")' in clean, env_name

    dev_cfg = _load_env_locals("dev")["integrations"]["scion"]["github_mcp"]
    prd_cfg = _load_env_locals("prd")["integrations"]["scion"]["github_mcp"]
    assert set(dev_cfg) == set(prd_cfg)
    assert dev_cfg["enabled"] is True
    assert prd_cfg["enabled"] is False
    assert dev_cfg["allow_pr_approve"] is False
    assert prd_cfg["allow_pr_approve"] is False
    assert dev_cfg["allowed_write_repos"] == []
    assert prd_cfg["allowed_write_repos"] == []
    assert "google/esmeralda" in dev_cfg["denied_write_repos"]
    assert "google/esmeralda" in prd_cfg["denied_write_repos"]
