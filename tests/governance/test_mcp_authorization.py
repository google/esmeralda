# Copyright 2026 Google LLC
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at https://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed under the
# License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND.

"""Evaluate the service's actual authorization env expressions without cloud resources."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULES = ROOT / "infrastructure/modules/5-workloads/services"
SERVICES = ("knowledge-base", "orders", "customers", "refunds", "notifications")
GCLOUD_AUDIENCE = "32555940559.apps.googleusercontent.com"


def _block(text: str, start: str) -> str:
    """Copy a balanced block from the source, rather than reproducing its policy in the test."""
    begin = text.index(start)
    opening = text.index("{", begin)
    depth = 1
    end = opening + 1
    while depth:
        depth += (text[end] == "{") - (text[end] == "}")
        end += 1
    return text[begin:end]


def _tf() -> str:
    for candidate in (os.environ.get("TF_BIN", ""), str(Path.home() / ".terraform/bin/terraform"), "terraform", "tofu"):
        if candidate and (found := shutil.which(candidate)):
            return found
    pytest.exit("MCP authorization contract tests require terraform or tofu (or TF_BIN)", returncode=2)


def _evaluate(tmp_path, *, caller_guard, environment="prd", credential=None, service="orders"):
    source = (MODULES / "mcp-service/main.tf").read_text()
    variables = (MODULES / "mcp-service/variables.tf").read_text()
    names = (
        "caller_allowlist", "tool_authorization", "user_credential", "environment", "extra_env_vars", "otlp_endpoint",
    )
    declarations = "\n".join(_block(variables, f'variable "{name}"') for name in names)
    tool_env = _block(source, "tool_authorization_env =")
    # This conditional has an empty object before the nonempty branch.
    caller_env = source[source.index("  caller_guard_env ="):].split("\n  }", 1)[0] + "\n  }"
    otlp_env = re.search(r"^  otlp_env = .+$", source, re.M).group(0).strip()
    expression = re.search(r"for_each = (merge\([^\n]+local.tool_authorization_env\))", source).group(1)
    precondition = _block(source, "precondition {")
    assert "gcloud CLI" in precondition
    (tmp_path / "main.tf").write_text(declarations + f"""
locals {{
  caller_guard_callers = var.caller_allowlist == null ? [] : var.caller_allowlist.callers
  caller_guard_aliases = []
  {otlp_env}
  {tool_env}
  {caller_env}
}}
output "container_env" {{
  value = {expression}
  {precondition}
}}
""")
    entry = json.loads((ROOT / f"catalog/.resolved/{environment}.json").read_text())["catalog"][service]
    inputs = {
        "environment": environment,
        "otlp_endpoint": "http://collector.example.internal:4317",
        "tool_authorization": entry["tool_authorization"],
        "user_credential": credential if credential is not None else entry.get("user_credential", {}),
        "caller_allowlist": {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "callers": [{"principal": "synthetic-caller", "caller": "agent"}],
        } if caller_guard else None,
        # Neither arbitrary extra env vars nor disabling attribution may override these settings.
        "extra_env_vars": {"ESMERALDA_TOOL_AUTHORIZATION": "{}", "MCP_ALLOWED_USER_DOMAINS": "ignored.example"},
    }
    (tmp_path / "terraform.tfvars.json").write_text(json.dumps(inputs))
    command = [_tf(), f"-chdir={tmp_path}"]
    init = subprocess.run([*command, "init", "-backend=false", "-input=false", "-no-color"],
                          capture_output=True, text=True, timeout=60)
    assert init.returncode == 0, init.stdout + init.stderr
    applied = subprocess.run([*command, "apply", "-auto-approve", "-input=false", "-no-color"],
                             capture_output=True, text=True, timeout=60)
    if applied.returncode:
        return applied, None
    output = subprocess.run([*command, "output", "-json", "container_env"], capture_output=True, text=True, timeout=30)
    assert output.returncode == 0, output.stderr
    return applied, json.loads(output.stdout)


@pytest.mark.parametrize("caller_guard", [False, True])
@pytest.mark.parametrize("configured", [False, True])
def test_tool_policy_and_verifier_survive_attribution_toggle(tmp_path, caller_guard, configured):
    credential = {"allowed_domains": ["example.org", "example.net"],
                  "allowed_audiences": ["frontend.apps.googleusercontent.com"],
                  "certs_file": "/operator/google-keys.json"} if configured else None
    result, env = _evaluate(tmp_path, caller_guard=caller_guard, credential=credential)
    assert result.returncode == 0, result.stdout + result.stderr
    policy = json.loads(env["ESMERALDA_TOOL_AUTHORIZATION"])
    assert policy["get_order"]["mode"] == "user_required"
    assert ("ESMERALDA_CALLER_ALLOWLIST" in env) == caller_guard
    assert env["MCP_ALLOWED_USER_DOMAINS"] == ("example.org,example.net" if configured else "")
    assert env["MCP_ALLOWED_USER_AUDIENCES"] == ("frontend.apps.googleusercontent.com" if configured else "")
    assert env["MCP_USER_TOKEN_CERTS_FILE"] == ("/operator/google-keys.json" if configured else "")
    assert env["MCP_ALLOW_ACCESS_TOKENS"] == "false"
    assert env["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://collector.example.internal:4317"


@pytest.mark.parametrize("environment", ["dev", "prd"])
def test_gcloud_audience_operator_override_is_dev_only(tmp_path, environment):
    result, _ = _evaluate(tmp_path, caller_guard=False, environment=environment,
                          credential={"allowed_audiences": [GCLOUD_AUDIENCE], "allowed_domains": ["example.org"]})
    assert (result.returncode == 0) == (environment == "dev"), result.stdout + result.stderr
    if environment == "prd":
        assert "gcloud CLI user-token audience is allowed only in dev" in result.stderr


@pytest.mark.parametrize("environment", ["dev", "prd"])
@pytest.mark.parametrize("service", SERVICES)
def test_units_pass_catalog_policy_independently_of_attribution(environment, service):
    path = ROOT / f"infrastructure/live/{environment}/layer-5-workloads/services/{service}/terragrunt.hcl"
    source = path.read_text()
    caller = _block(source, "caller_allowlist =")
    assert "tool_authorization" not in caller and "user_credential" not in caller
    policy = r"^  tool_authorization = try\(local.env_vars.locals.catalog\[local.name\].tool_authorization"
    assert re.search(policy, source, re.M)
    assert "user_credential = merge(local.user_credential, {" in source
    for setting in ("DOMAINS", "AUDIENCES"):
        assert f'"ESMERALDA_MCP_ALLOWED_USER_{setting}"' in source
