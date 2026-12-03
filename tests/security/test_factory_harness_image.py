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

import os
import pathlib
import re
import shutil
import subprocess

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
    # setting either in Dockerfile ENV would fail agent start with a native telemetry policy conflict
    # during sciontool init's ValidateNativeTelemetryEnv check. entrypoint-wrapper.sh runs after
    # sciontool init spawns the supervised child and may only export OTEL_RESOURCE_ATTRIBUTES (for
    # RunContext parity) and OTEL_METRICS_EXPORTER=none on GCP — never GEMINI_TELEMETRY_* or OTLP
    # endpoint/transport/log/trace/service-name overrides.
    for reserved in ("GEMINI_TELEMETRY_", "OTEL_"):
        assert reserved not in _dockerfile()
    wrapper_text = (HARNESS / "entrypoint-wrapper.sh").read_text()
    for forbidden in (
        "GEMINI_TELEMETRY_",
        "OTEL_EXPORTER_OTLP_",
        "OTEL_SDK_DISABLED",
        "OTEL_LOGS_EXPORTER",
        "OTEL_TRACES_EXPORTER",
        "OTEL_SERVICE_NAME",
    ):
        assert forbidden not in wrapper_text, f"entrypoint-wrapper.sh must not set {forbidden}"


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


# --- git push auth ---------------------------------------------------------------------------------
# gemini-cli runs each shell command with GIT_CONFIG_NOSYSTEM=1 and appends these overrides to
# GIT_CONFIG_COUNT (gemini-cli 0.72, shellExecutionService). The empty credential.helper clears every
# helper read before it, so a helper in /etc/gitconfig or ~/.gitconfig never runs.
GEMINI_SHELL_GIT_OVERRIDES = (
    ("credential.helper", ""),
    ("core.fsmonitor", ""),
    ("core.hooksPath", ""),
    ("core.sshCommand", ""),
    ("core.pager", "cat"),
    ("core.editor", ""),
    ("sequence.editor", ""),
)
HELPER = "!sciontool credential-helper"


def _gemini_shell_env(tmp_path: pathlib.Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """The env a gemini-cli shell command sees, with a fake `sciontool` first on PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "sciontool"
    # Stands in for `sciontool credential-helper`: answers with whatever token the (refreshed) file holds.
    fake.write_text(
        '#!/bin/sh\n[ "$1" = credential-helper ] || exit 2\n'
        'echo username=oauth2\necho "password=$(cat "$FAKE_TOKEN_FILE")"\n'
    )
    fake.chmod(0o755)
    (tmp_path / "token").write_text("probe-token-1\n")
    # Run 2's ~/.gitconfig after `gh auth setup-git`: helpers that the reset wipes anyway.
    (tmp_path / "gitconfig").write_text(
        '[credential "https://github.com"]\n\thelper =\n\thelper = !/usr/bin/gh.real auth git-credential\n'
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        PATH=f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        HOME=str(tmp_path),
        FAKE_TOKEN_FILE=str(tmp_path / "token"),
        ESMERALDA_DISABLE_LLM_PROXY="1",
        ESMERALDA_CA_CERT_PATH=str(tmp_path / "no-ca.pem"),
        GIT_CONFIG_GLOBAL=str(tmp_path / "gitconfig"),
        GIT_TERMINAL_PROMPT="0",
    )
    env.update(extra or {})
    return env


def _with_gemini_overrides(env: dict[str, str]) -> dict[str, str]:
    """Apply gemini-cli's shell-command git overrides the way it does: appended to GIT_CONFIG_COUNT."""
    env = dict(env)
    base = int(env.get("GIT_CONFIG_COUNT", "0"))
    for i, (key, value) in enumerate(GEMINI_SHELL_GIT_OVERRIDES):
        env[f"GIT_CONFIG_KEY_{base + i}"] = key
        env[f"GIT_CONFIG_VALUE_{base + i}"] = value
    env["GIT_CONFIG_COUNT"] = str(base + len(GEMINI_SHELL_GIT_OVERRIDES))
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def _wrapper_env(env: dict[str, str]) -> dict[str, str]:
    """The env entrypoint-wrapper.sh hands to the harness (gemini)."""
    out = subprocess.run(
        ["bash", str(HARNESS / "entrypoint-wrapper.sh"), "env", "-0"],
        env=env, capture_output=True, check=True,
    ).stdout.decode()
    return dict(item.split("=", 1) for item in out.split("\0") if "=" in item)


def _credential_fill(env: dict[str, str], host: str = "github.com") -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "credential", "fill"], input=f"protocol=https\nhost={host}\npath=owner/repo.git\n\n",
        env=env, capture_output=True, text=True, cwd=env["HOME"],
    )


needs_git = pytest.mark.skipif(not (shutil.which("git") and shutil.which("bash")), reason="needs git and bash")


def test_wrapper_configures_scions_credential_helper_without_a_token():
    """git gets Scion's refreshing helper for github.com through GIT_CONFIG_PARAMETERS; no token anywhere."""
    wrapper = (HARNESS / "entrypoint-wrapper.sh").read_text()
    assert f"GIT_CREDENTIAL_HELPER_PARAM=\"'credential.https://github.com.helper'='{HELPER}'\"" in wrapper
    assert "export GIT_CONFIG_PARAMETERS=" in wrapper
    # Never a token, an unscoped helper or a config file write.
    for forbidden in ("password=", "x-access-token", "ghs_", "git config", "credential.helper=", "gh auth"):
        assert forbidden not in wrapper, forbidden
    # The image build fails if its git can't read the helper back under gemini-cli's overrides.
    code = _dockerfile()
    assert "GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0=" in code
    assert "git config --get-all credential.https://github.com.helper" in code
    assert f"[[ \"$helper\" == '{HELPER}' ]]" in code


@needs_git
def test_run2_push_failure_reproduces_without_the_wrapper(tmp_path):
    """Root cause of run 2's failed pushes: gemini-cli's empty credential.helper wipes ~/.gitconfig's helper."""
    res = _credential_fill(_with_gemini_overrides(_gemini_shell_env(tmp_path)))
    assert res.returncode != 0
    assert "could not read Username for 'https://github.com'" in res.stderr


@needs_git
def test_git_push_auth_survives_gemini_shell_overrides_and_follows_token_refresh(tmp_path):
    env = _with_gemini_overrides(_wrapper_env(_gemini_shell_env(tmp_path)))
    res = _credential_fill(env)
    assert res.returncode == 0, res.stderr
    assert "password=probe-token-1" in res.stdout.splitlines()
    # sciontool refreshes the App token into its file; the helper is asked again on every git call.
    (tmp_path / "token").write_text("probe-token-2\n")
    assert "password=probe-token-2" in _credential_fill(env).stdout.splitlines()
    # Scoped to github.com: other hosts get nothing.
    other = _credential_fill(env, host="gitlab.example")
    assert other.returncode != 0 and "password=" not in other.stdout


@needs_git
def test_wrapper_keeps_existing_git_config_parameters_and_is_idempotent(tmp_path):
    first = _wrapper_env(_gemini_shell_env(tmp_path, {"GIT_CONFIG_PARAMETERS": "'user.name'='Scion Agent'"}))
    assert first["GIT_CONFIG_PARAMETERS"] == f"'user.name'='Scion Agent' 'credential.https://github.com.helper'='{HELPER}'"
    second = _wrapper_env({**_gemini_shell_env(tmp_path), "GIT_CONFIG_PARAMETERS": first["GIT_CONFIG_PARAMETERS"]})
    assert second["GIT_CONFIG_PARAMETERS"] == first["GIT_CONFIG_PARAMETERS"]
    names = subprocess.run(
        ["git", "config", "--get", "user.name"], env=_with_gemini_overrides(second),
        capture_output=True, text=True, cwd=str(tmp_path), check=True,
    ).stdout.strip()
    assert names == "Scion Agent"
