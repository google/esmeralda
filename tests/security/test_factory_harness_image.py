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

"""Offline guards for the agent factory's images (apps/harnesses/scion-gemini-cli).

One Dockerfile, two images built by .cloudbuild/scion-gemini-cli.yaml: the agents' Gemini CLI
harness (target harness) and the image of Scion's built-in `shell` harness (target shell, pushed as
scion-base). Both carry the same pinned, checksum-verified toolchain and no credential: `gh`
authenticates at runtime with the GitHub App token Scion injects.
"""

from __future__ import annotations

import pathlib
import re

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
HARNESS = REPO_ROOT / "apps/harnesses/scion-gemini-cli"
DOCKERFILE = HARNESS / "Dockerfile"
PIPELINE = REPO_ROOT / ".cloudbuild/scion-gemini-cli.yaml"
TOOLS = ("UV", "TERRAFORM", "TERRAGRUNT", "GH")


def _dockerfile() -> str:
    return DOCKERFILE.read_text()


def _args() -> dict[str, str]:
    return dict(re.findall(r"^ARG ([A-Z0-9_]+)=(\S+)$", _dockerfile(), re.M))


def _stages() -> dict[str, str]:
    """Stage name -> its instructions (FROM line included)."""
    text = _dockerfile()
    starts = [(m.start(), m.group(1)) for m in re.finditer(r"^FROM \S+ AS (\w+)$", text, re.M)]
    return {name: text[pos : (starts[i + 1][0] if i + 1 < len(starts) else len(text))] for i, (pos, name) in enumerate(starts)}


@pytest.mark.parametrize("tool", TOOLS)
def test_every_tool_is_pinned_to_an_exact_version_and_a_sha256(tool: str):
    args = _args()
    assert re.fullmatch(r"\d+\.\d+\.\d+", args[f"{tool}_VERSION"]), f"{tool}_VERSION must be an exact x.y.z"
    assert re.fullmatch(r"[0-9a-f]{64}", args[f"{tool}_SHA256"]), f"{tool}_SHA256 must be a SHA-256"


def test_terraform_meets_the_repository_floor():
    """cloud-foundation-fabric net-swp (layer 2) needs Terraform >= 1.12.2."""
    major, minor, patch = (int(x) for x in _args()["TERRAFORM_VERSION"].split("."))
    assert (major, minor, patch) >= (1, 12, 2)


def test_every_download_is_checksum_verified():
    text = _dockerfile()
    assert 'fetch() { curl -fsSL --retry 5 -o "$1" "$2"; echo "$3  $1" | sha256sum -c -; }' in text
    downloads = re.findall(r"^\s*fetch \S+ \"(https://[^\"]+)\" \"\$\{([A-Z0-9_]+)\}\"", text, re.M)
    assert {sha for _, sha in downloads} == {f"{tool}_SHA256" for tool in TOOLS}
    for url, _ in downloads:
        assert url.startswith(("https://github.com/", "https://releases.hashicorp.com/")), url
    # No other network fetch: no curl|sh installers, no unpinned apt/npm/pip installs.
    assert text.count("curl ") == 1, "only fetch() may download"
    for unpinned in ("install.sh", "apt-get install", "npm install", "pip install", "@latest"):
        assert unpinned not in text, unpinned
    assert not re.search(r"\|\s*(sh|bash)\b", text), "no piped installer scripts"


def test_no_credential_is_baked_into_the_images():
    text = _dockerfile()
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    # Never a token, key or credential file in ENV/ARG/COPY.
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "_KEY=", "SECRET", "PASSWORD"):
        assert not re.search(rf"^(ENV|ARG)\b.*{name}", code, re.M), name
    copies = re.findall(r"^COPY (?:--\S+ )*(\S+) ", code, re.M)
    assert set(copies) == {"llm_gateway_proxy.py", "entrypoint-wrapper.sh"}, copies
    assert not re.search(r"\.(pem|crt|key|json)\b", " ".join(copies))
    # The build fails if a gh hosts file or ADC file ever lands in the image.
    assert "/root/.config/gh/hosts.yml" in code and "application_default_credentials.json" in code
    assert "gh auth login" not in code and "gh auth" not in code


def test_gh_keeps_scions_github_app_token_wrapper():
    """Only the real binary (<gh>.real) is replaced, so sciontool gh-wrapper keeps injecting the token."""
    code = _dockerfile()
    assert 'gh_real="$(command -v gh).real"' in code
    assert "grep -q 'sciontool gh-wrapper'" in code
    assert 'install -o root -g root -m 0755 "gh_${GH_VERSION}_linux_amd64/bin/gh" "$gh_real"' in code
    # GH_TOKEN would make the wrapper skip the refreshed App token: never set it anywhere we control.
    wrapper = (HARNESS / "entrypoint-wrapper.sh").read_text()
    assert "GH_TOKEN" not in wrapper and "GITHUB_TOKEN" not in wrapper


def test_stages_and_targets():
    stages = _stages()
    assert list(stages) == ["toolchain", "shell", "harness"], "harness must stay the default (last) target"
    assert stages["toolchain"].startswith("FROM ${BASE_IMAGE} AS toolchain")
    assert stages["shell"].startswith("FROM toolchain AS shell")
    assert stages["harness"].startswith("FROM toolchain AS harness")
    # The shell image is a plain Scion shell: no llm-gateway proxy, no Vertex AI redirect.
    assert "llm_gateway_proxy" not in stages["shell"] and "GOOGLE_VERTEX_BASE_URL" not in stages["shell"]
    assert 'ENTRYPOINT ["sciontool", "init", "--"]' in stages["shell"]
    assert 'ENTRYPOINT ["sciontool", "init", "--", "/usr/local/bin/entrypoint-wrapper.sh"]' in stages["harness"]
    # gemini-cli native telemetry is reserved to Scion's provisioner (GEMINI_TELEMETRY_* / OTEL_*):
    # setting it here would fail agent start with a native telemetry policy conflict.
    for reserved in ("GEMINI_TELEMETRY_", "OTEL_"):
        assert reserved not in _dockerfile()
        assert reserved not in (HARNESS / "entrypoint-wrapper.sh").read_text()


def test_pipeline_builds_both_targets_from_the_pinned_scion_chain():
    text = PIPELINE.read_text()
    shell = text[text.index("id: 'esmeralda-shell'") : text.index("id: 'esmeralda-layer'")]
    harness = text[text.index("id: 'esmeralda-layer'") : text.index("id: 'push-base'")]
    assert "- 'shell'" in shell and "'BASE_IMAGE=scion-base:local'" in shell
    assert "${_REPOSITORY_URL}/${_SHELL_IMAGE}:${_SHA_TAG}" in shell and "${_REPOSITORY_URL}/${_SHELL_IMAGE}:${_TAG}" in shell
    assert "- 'harness'" in harness and "scion-gemini-cli-base:${_SCION_VERSION}" in harness
    assert "args: ['push', '--all-tags', '${_REPOSITORY_URL}/${_SHELL_IMAGE}']" in text
    images = text[text.index("\nimages:") : text.index("\nsubstitutions:")]
    for ref in ("${_IMAGE}:${_SHA_TAG}", "${_IMAGE}:${_TAG}", "${_SHELL_IMAGE}:${_SHA_TAG}", "${_SHELL_IMAGE}:${_TAG}"):
        assert f"'${{_REPOSITORY_URL}}/{ref}'" in images, ref
    assert "_SHELL_IMAGE: 'scion-base'" in text
