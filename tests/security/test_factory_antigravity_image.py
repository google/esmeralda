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

"""Offline guards for the agent factory's Antigravity CLI harness (apps/harnesses/scion-antigravity).

agy must only ever reach models through the localhost llm-gateway proxy, in its Enterprise LLM Gateway
mode: the image pins the binary by checksum, pins the gateway in a root-owned admin policy file, and
wraps the binary so no other auth route (ADC, OAuth token, API key) can win.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import stat
import subprocess

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "apps/harnesses/scion-antigravity"
DOCKERFILE = HARNESS / "Dockerfile"
WRAPPER = HARNESS / "agy-gateway.sh"
ADMIN = HARNESS / "admin_settings.json"
PIPELINE = REPO_ROOT / ".cloudbuild/scion-antigravity.yaml"
PROXY_PORT = "8787"


def _env_block(dockerfile: str) -> dict[str, str]:
    """The key=value pairs of the Dockerfile's ENV instructions."""
    env: dict[str, str] = {}
    for block in re.findall(r"^ENV ((?:.*\\\n)*.*)$", dockerfile, flags=re.M):
        for key, value in re.findall(r"([A-Z0-9_]+)=(\S+)", block.replace("\\\n", " ")):
            env[key] = value
    return env


def test_agy_binary_is_pinned_by_version_and_sha256():
    text = DOCKERFILE.read_text()
    assert re.search(r"^ARG AGY_VERSION=\d+\.\d+\.\d+$", text, flags=re.M)
    assert re.search(r"^ARG AGY_SHA256=[0-9a-f]{64}$", text, flags=re.M)
    assert 'sha256sum -c -' in text
    # the upstream installer tracks the latest release and pipes a script: not used
    assert "install.sh" not in text
    assert "--version" in text and "AGY_VERSION" in text


def test_image_runs_gateway_mode_through_the_local_proxy_only():
    env = _env_block(DOCKERFILE.read_text())
    assert env["AGY_LLM_GATEWAY_URL"] == f"http://127.0.0.1:{PROXY_PORT}"
    assert env["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "genai"
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert env["AGY_LLM_GATEWAY_MODELS"] == "gemini-4-neon,gemini-4-hydrogen"
    assert env["AGY_LLM_GATEWAY_TIER_PRO"] == "gemini-4-neon"
    assert env["AGY_LLM_GATEWAY_TIER_FLASH"] == env["AGY_LLM_GATEWAY_TIER_FLASH_LITE"] == "gemini-4-hydrogen"
    for forbidden in ("AGY_ADC_AUTH", "AGY_TOKEN", "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
        assert forbidden not in env, f"{forbidden} must never be set in the image"


def test_admin_policy_pins_the_gateway_and_models():
    policy = json.loads(ADMIN.read_text())
    gateway = policy["gateway"]
    assert gateway["enabled"] is True
    assert gateway["url"] == f"http://127.0.0.1:{PROXY_PORT}"
    assert gateway["wireProtocol"] == "genai"
    assert gateway["routeWebFetch"] is True
    # a placeholder: the proxy drops it and sends the agent's ID token
    assert gateway["apiKey"] == "esmeralda-local-proxy"
    assert [m["modelId"] for m in policy["models"]["list"]] == ["gemini-4-neon", "gemini-4-hydrogen"]
    for model in policy["models"]["list"]:
        assert "thinkingBudget" not in model, "Gemini 4 models take thinkingLevel, never a budget"


def test_dockerfile_installs_the_policy_and_wrapper_root_owned():
    text = DOCKERFILE.read_text()
    assert "COPY scion-antigravity/admin_settings.json /etc/antigravity/admin_settings.json" in text
    assert "COPY scion-antigravity/agy-gateway.sh /usr/local/bin/agy" in text
    assert "/usr/local/lib/antigravity/agy" in text
    assert "chmod 0644 /etc/antigravity/admin_settings.json" in text
    assert re.search(r"chown root:root /usr/local/bin/agy /etc/antigravity", text)
    # one copy of the proxy and the entrypoint wrapper, shared with scion-gemini-cli
    assert "COPY scion-gemini-cli/llm_gateway_proxy.py /usr/local/bin/llm_gateway_proxy.py" in text
    assert "COPY scion-gemini-cli/entrypoint-wrapper.sh /usr/local/bin/entrypoint-wrapper.sh" in text
    assert 'ENTRYPOINT ["sciontool", "init", "--", "/usr/local/bin/entrypoint-wrapper.sh"]' in text
    assert not (HARNESS / "llm_gateway_proxy.py").exists()


def test_pipeline_builds_from_apps_harnesses_on_the_esmeralda_shell_image():
    text = PIPELINE.read_text()
    assert "'scion-antigravity/Dockerfile'" in text
    assert "_BASE_IMAGE: 'scion-base'" in text
    assert "_IMAGE: 'scion-antigravity'" in text
    from esmeralda.ops import build

    img = build.select("scion-antigravity")[0][0]
    assert img.context == "apps/harnesses" and img.config == ".cloudbuild/scion-antigravity.yaml"
    assert img not in build.FACTORY, "`build scion` stays the gemini-cli harness, shell and hub images"


def _run_wrapper(tmp_path: pathlib.Path, extra_env: dict[str, str]) -> dict[str, str]:
    fake = tmp_path / "agy-real"
    fake.write_text('#!/usr/bin/env bash\nenv\necho "ARGS=$*"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "ESMERALDA_AGY_BINARY": str(fake), **extra_env}
    out = subprocess.run(["bash", str(WRAPPER), "--print", "hi"], env=env, capture_output=True, text=True, check=True)
    lines = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    return lines


def test_wrapper_drops_every_other_auth_route(tmp_path):
    got = _run_wrapper(
        tmp_path,
        {
            # what Scion's antigravity provisioner exports when it picks its vertex-ai auth
            "AGY_ADC_AUTH": "true",
            "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/adc.json",
            "AGY_TOKEN": '{"refresh_token":"x"}',
            "GEMINI_API_KEY": "k",
            "GOOGLE_GEMINI_BASE_URL": "https://elsewhere.example",
            "AGY_LLM_GATEWAY_URL": "https://elsewhere.example",
            "AGY_LLM_GATEWAY_API_KEY": "stolen",
            "AGY_LLM_GATEWAY_HEADERS": "X-A: b",
            # kept: the proxy reads them
            "GOOGLE_CLOUD_PROJECT": "esm-dev-cx-agents-x",
        },
    )
    for gone in ("AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS", "AGY_TOKEN", "GEMINI_API_KEY",
                 "GOOGLE_GEMINI_BASE_URL", "AGY_LLM_GATEWAY_HEADERS"):
        assert gone not in got, gone
    assert got["AGY_LLM_GATEWAY_URL"] == f"http://127.0.0.1:{PROXY_PORT}"
    assert got["AGY_LLM_GATEWAY_API_KEY"] == "esmeralda-local-proxy"
    assert got["AGY_LLM_GATEWAY_WIRE_PROTOCOL"] == "genai"
    assert got["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert got["GOOGLE_CLOUD_PROJECT"] == "esm-dev-cx-agents-x"
    assert got["ARGS"] == "--print hi"


def test_wrapper_follows_the_proxy_port(tmp_path):
    assert _run_wrapper(tmp_path, {"ESMERALDA_PROXY_PORT": "9999"})["AGY_LLM_GATEWAY_URL"] == "http://127.0.0.1:9999"


def test_broker_overrides_the_builtin_antigravity_harness_only_when_configured():
    broker = (REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-gke-k8s/broker.tf").read_text()
    assert re.search(r'local\.agent_antigravity_image_by_digest != "" \? \{\s*"antigravity" = \{', broker)
    dev = (REPO_ROOT / "infrastructure/live/dev/env.yaml").read_text()
    prd = (REPO_ROOT / "infrastructure/live/prd/env.yaml").read_text()
    assert re.search(r'^\s*antigravity_image\s*=\s*"scion-antigravity"', dev, flags=re.M)
    assert re.search(r'^\s*antigravity_image\s*=\s*""', prd, flags=re.M), "prd runs no antigravity harness"
    for env in ("dev", "prd"):
        unit = (REPO_ROOT / f"infrastructure/live/{env}/layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl").read_text()
        assert 'try(local.gke.antigravity_image, "")' in unit
        assert "agent_antigravity_image" in unit
