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

"""Offline contract tests for Scion telemetry and OTel attribute parity.

Verifies:
  - ``apps/harnesses/scion-gemini-cli/entrypoint-wrapper.sh`` exports validated,
    URL-encoded ``esmeralda.*`` RunContext attributes into ``OTEL_RESOURCE_ATTRIBUTES``
    (root runs, child runs via ``ESMERALDA_ROOT_CONTEXT``, merging with existing
    attributes, skipping empty/malformed values), omits forbidden/high-cardinality
    Cloud Monitoring resource dimensions, and sets ``OTEL_METRICS_EXPORTER=none`` on
    GCP-native telemetry export.
  - ``infrastructure/modules/5-workloads/factories/scion-gke-k8s`` and
    ``infrastructure/modules/5-workloads/factories/scion-hub-vm`` configure matching
    GCP telemetry blocks (Cloud Logging/Monitoring/Trace in the factory project,
    prompt exclusion, ``SCION_GCP_PROJECT_ID``) with dev/prd parity.
"""

from __future__ import annotations

import base64
import json
import os
import pathlib
import re
import shutil
import subprocess
import urllib.parse

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
ENTRYPOINT = REPO_ROOT / "apps/harnesses/scion-gemini-cli/entrypoint-wrapper.sh"
HUB_VM_MOD = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-hub-vm"
GKE_K8S_MOD = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-gke-k8s"
LIVE = REPO_ROOT / "infrastructure/live"

# Substrings rejected by Scion's Cloud Monitoring metric dimension privacy guard.
FORBIDDEN_CLOUD_METRIC_SUBSTRINGS = (
    "prompt",
    "conversation",
    "session_id",
    "tool_input",
    "tool_output",
    "payload",
    "message",
    "content",
)

# Authoritative Scion identity resource attributes owned exclusively by sciontool.
RESERVED_SCION_RESOURCE_PREFIXES = ("scion.", "service.")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _tf_blocks(text: str, header_re: str) -> list[tuple[tuple[str, ...], str]]:
    clean = _strip_comments(text)
    found: list[tuple[tuple[str, ...], str]] = []
    for match in re.finditer(header_re + r"\s*\{", clean):
        depth, i = 1, match.end()
        while depth and i < len(clean):
            depth += {"{": 1, "}": -1}.get(clean[i], 0)
            i += 1
        found.append((match.groups(), clean[match.end() : i - 1]))
    return found


def _encode_root_context(payload: dict[str, str]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _run_entrypoint(extra_env: dict[str, str]) -> dict[str, str]:
    """Run entrypoint-wrapper.sh with proxy disabled and return the child environment."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ESMERALDA_DISABLE_LLM_PROXY": "1",
    }
    env.update(extra_env)
    proc = subprocess.run(
        ["bash", str(ENTRYPOINT), "python3", "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def _parse_otel_resource_attrs(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in raw.split(","):
        if not item:
            continue
        assert "=" in item, f"malformed OTEL_RESOURCE_ATTRIBUTES entry: {item!r}"
        key, val = item.split("=", 1)
        pairs.append((key, val))
    return pairs


def _assert_cloud_monitoring_safe(keys: list[str]) -> None:
    for key in keys:
        normalized = key.lower().replace(".", "_").replace("-", "_")
        for forbidden in FORBIDDEN_CLOUD_METRIC_SUBSTRINGS:
            assert forbidden not in normalized, f"attribute {key!r} matches forbidden Cloud Monitoring dim {forbidden!r}"
        for prefix in RESERVED_SCION_RESOURCE_PREFIXES:
            assert not key.startswith(prefix), f"attribute {key!r} collides with Scion-owned prefix {prefix!r}"
        assert "initiated_by" not in normalized, f"high-cardinality PII attribute {key!r} must not be exported"


# ── entrypoint-wrapper.sh OTel attribute parity ───────────────────────────────


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_entrypoint_wrapper_parses_cleanly():
    subprocess.run(["bash", "-n", str(ENTRYPOINT)], check=True)


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_entrypoint_exports_root_run_otel_attributes():
    child_env = _run_entrypoint(
        {
            "ESMERALDA_AGENT": "esmeralda-lead",
            "ESMERALDA_BILLED_TEAM": "esmeralda-contributors",
            "SCION_AGENT_ID": "agent-root-001",
            "SCION_LAUNCH_ID": "launch-root-001",
            "ESMERALDA_ORIGIN": "cli",
            "ESMERALDA_ISSUE": "org/repo#150",
            "SCION_CREATOR": "alice@example.com",
        }
    )
    raw = child_env["OTEL_RESOURCE_ATTRIBUTES"]
    pairs = _parse_otel_resource_attrs(raw)
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys)), f"duplicate keys in {raw!r}"
    _assert_cloud_monitoring_safe(keys)

    attrs = dict(pairs)
    assert attrs == {
        "esmeralda.agent": "esmeralda-lead",
        "esmeralda.billed_team": "esmeralda-contributors",
        "esmeralda.run_id": "launch-root-001",
        "esmeralda.root_run_id": "agent-root-001",
        "esmeralda.origin": "cli",
        "esmeralda.issue": "org%2Frepo%23150",
    }
    assert urllib.parse.unquote(attrs["esmeralda.issue"]) == "org/repo#150"
    assert "esmeralda.parent_run_id" not in attrs
    assert "esmeralda.conversation_id" not in attrs
    assert "alice@example.com" not in raw


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_entrypoint_exports_child_run_inherited_otel_attributes():
    root_ctx = _encode_root_context(
        {
            "billed_team": "esmeralda-contributors",
            "origin": "trigger:github",
            "initiated_by": "trigger:gh-123",
            "root_run": "agent-root-001",
            "parent_run": "agent-lead-002",
            "issue": "150",
        }
    )
    child_env = _run_entrypoint(
        {
            "ESMERALDA_AGENT": "esmeralda-builder",
            "SCION_AGENT_ID": "agent-builder-003",
            "SCION_LAUNCH_ID": "launch-builder-003",
            "ESMERALDA_ROOT_CONTEXT": root_ctx,
        }
    )
    attrs = dict(_parse_otel_resource_attrs(child_env["OTEL_RESOURCE_ATTRIBUTES"]))
    _assert_cloud_monitoring_safe(list(attrs))
    assert attrs == {
        "esmeralda.agent": "esmeralda-builder",
        "esmeralda.billed_team": "esmeralda-contributors",
        "esmeralda.run_id": "launch-builder-003",
        "esmeralda.root_run_id": "agent-root-001",
        "esmeralda.parent_run_id": "agent-lead-002",
        "esmeralda.origin": "trigger:github",
        "esmeralda.issue": "150",
    }


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_entrypoint_skips_empty_and_malformed_values_and_leaves_unset_outside_run():
    # Completely outside a run: OTEL_RESOURCE_ATTRIBUTES must remain unset.
    empty_env = _run_entrypoint({})
    assert "OTEL_RESOURCE_ATTRIBUTES" not in empty_env

    # Malformed values (commas, equals, spaces, control chars) must be dropped, never injected.
    bad_env = _run_entrypoint(
        {
            "ESMERALDA_AGENT": "esmeralda-builder,injected=true",
            "ESMERALDA_BILLED_TEAM": "   ",
            "SCION_AGENT_ID": "bad run id with spaces",
            "ESMERALDA_ISSUE": "150\nfoo=bar",
            "ESMERALDA_ROOT_CONTEXT": "not-valid-base64!!!",
        }
    )
    assert "OTEL_RESOURCE_ATTRIBUTES" not in bad_env


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_entrypoint_merges_and_deduplicates_existing_otel_resource_attributes():
    child_env = _run_entrypoint(
        {
            "OTEL_RESOURCE_ATTRIBUTES": "gen_ai.system=vertex_ai,esmeralda.agent=stale-agent,deployment.env=dev",
            "ESMERALDA_AGENT": "esmeralda-reviewer",
            "ESMERALDA_BILLED_TEAM": "esmeralda-contributors",
            "SCION_AGENT_ID": "agent-rev-009",
        }
    )
    pairs = _parse_otel_resource_attrs(child_env["OTEL_RESOURCE_ATTRIBUTES"])
    keys = [k for k, _ in pairs]
    assert len(keys) == len(set(keys))
    attrs = dict(pairs)
    assert attrs["gen_ai.system"] == "vertex_ai"
    assert attrs["deployment.env"] == "dev"
    assert attrs["esmeralda.agent"] == "esmeralda-reviewer"
    assert attrs["esmeralda.billed_team"] == "esmeralda-contributors"
    assert attrs["esmeralda.run_id"] == "agent-rev-009"
    assert attrs["esmeralda.root_run_id"] == "agent-rev-009"
    assert attrs["esmeralda.origin"] == "ui"


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_entrypoint_suppresses_native_otel_metrics_on_gcp_only_when_unset():
    gcp_env = _run_entrypoint({"SCION_TELEMETRY_CLOUD_PROVIDER": "gcp"})
    assert gcp_env.get("OTEL_METRICS_EXPORTER") == "none"

    gcp_explicit = _run_entrypoint(
        {
            "SCION_TELEMETRY_CLOUD_PROVIDER": "gcp",
            "OTEL_METRICS_EXPORTER": "otlp",
        }
    )
    assert gcp_explicit.get("OTEL_METRICS_EXPORTER") == "otlp"

    otlp_env = _run_entrypoint({"SCION_TELEMETRY_CLOUD_PROVIDER": "otlp"})
    assert "OTEL_METRICS_EXPORTER" not in otlp_env

    unset_env = _run_entrypoint({})
    assert "OTEL_METRICS_EXPORTER" not in unset_env


# ── Hub VM & GKE broker telemetry configuration parity ────────────────────────


def test_scion_gke_k8s_broker_configures_gcp_telemetry_matching_hub_vm():
    variables = {g[0]: b for g, b in _tf_blocks((GKE_K8S_MOD / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}
    assert "agent_telemetry" in variables
    assert re.search(r"\bdefault\s*=\s*true\b", variables["agent_telemetry"])

    broker_tf = _strip_comments((GKE_K8S_MOD / "broker.tf").read_text())
    for required in (
        "broker_telemetry = {",
        "enabled = true",
        'provider       = "gcp"',
        "gcp_project_id = var.project_id",
        "cloud_logging  = var.broker_cloud_logging",
        'exclude = ["agent.user.prompt"]',
        "var.agent_telemetry ? { telemetry = local.broker_telemetry } : {}",
        'var.broker_cloud_logging || var.agent_telemetry ? [{ name = "SCION_GCP_PROJECT_ID", value = var.project_id }] : []',
    ):
        assert required in broker_tf, f"scion-gke-k8s/broker.tf missing {required!r}"

    # Prompts must never be exported and dead/unrecognized keys must not be introduced.
    assert "logPrompts" not in broker_tf and "log_prompts" not in broker_tf
    assert "hub_analytics" not in broker_tf

    # Live units wire agent_telemetry in both dev and prd identically.
    dev_hcl = (LIVE / "dev/layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl").read_text()
    prd_hcl = (LIVE / "prd/layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl").read_text()
    assert dev_hcl.splitlines()[1:] == prd_hcl.splitlines()[1:]
    assert "agent_telemetry" in dev_hcl
    assert "local.scion.hub.vm.agent_telemetry" in dev_hcl


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_hub_vm_and_gke_broker_telemetry_blocks_match(tmp_path: pathlib.Path):
    """Render scion-hub-vm/converge.sh telemetry YAML and confirm parity with scion-gke-k8s."""
    script = (HUB_VM_MOD / "converge.sh").read_text()
    start = script.index('admins_yaml=""')
    end = script.index('settings_file="$SCION_HOME/.scion/settings.yaml"')
    snippet = tmp_path / "render.sh"
    snippet.write_text(
        "set -euo pipefail\n"
        "ADMINS=(alice@example.com)\nDEFAULT_HARNESS=gemini-cli\nIDENTITY_MODE=block\n"
        "HUB_NAME=factory\nUPDATE_POLICY=disabled\nINSTALL_ROOT=/opt/scion\nSCION_HOME=/home/scion\n"
        "IAP_AUDIENCE=/projects/1/locations/r/services/s\nFACTORY_PROJECT=example-factory-project\n"
        "AGENT_TELEMETRY=cloud\n" + script[start:end] + '\nprintf "%s" "$settings"\n'
    )
    rendered = yaml.safe_load(subprocess.run(["bash", str(snippet)], check=True, capture_output=True, text=True).stdout)
    assert rendered["telemetry"] == {
        "enabled": True,
        "cloud": {
            "enabled": True,
            "provider": "gcp",
            "gcp_project_id": "example-factory-project",
            "cloud_logging": True,
        },
        "filter": {"events": {"exclude": ["agent.user.prompt"]}},
    }
