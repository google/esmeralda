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

"""Identifier allowlist and gitleaks integration in ``esmeralda guard`` (synthetic values only).

This file is in ``skip_paths`` of ``contracts/guard-allowlist.yaml``: it plants values that are not on
the allowlist on purpose.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from esmeralda import cli
from esmeralda.ops import guard, guard_ids, repo
from esmeralda.ops.repo import OpsError

REPO_ROOT = Path(__file__).resolve().parents[3]
# Built at runtime: the built-in billing-id content rule scans this file too.
SAMPLE_BILLING = "-".join(["0A1B2C", "3D4E5F", "6A7B8C"])


@pytest.fixture
def allow() -> guard_ids.Allowlist:
    return guard_ids.Allowlist.load(REPO_ROOT)


def _kinds(line: str) -> list[tuple[str, str]]:
    return guard_ids.extract(line)


@pytest.mark.parametrize(
    ("line", "kind", "value"),
    [
        ("contact jane.doe@acme-widgets.co", "email", "jane.doe@acme-widgets.co"),
        ("curl https://api.acme-widgets.net/v1", "hostname", "api.acme-widgets.net"),
        ("host: build01.acme-widgets.org", "hostname", "build01.acme-widgets.org"),
        ("url: https://svc-a1b2c3-uc.a.run.app", "hostname", "svc-a1b2c3-uc.a.run.app"),
        ("projects/acme-prod-4f2a/locations/us", "project id", "acme-prod-4f2a"),
        ('project_id = "acme-shared-9c1d"', "project id", "acme-shared-9c1d"),
        ("gcloud run deploy --project acme-dev-77aa", "project id", "acme-dev-77aa"),
        ("image: us-docker.pkg.dev/acme-ci-1f2e/repo/app", "project id", "acme-ci-1f2e"),
        ("projects/314159265358/secrets/x", "project number", "314159265358"),
        ("billing = " + SAMPLE_BILLING, "billing account id", SAMPLE_BILLING),
        ("parent: organizations/271828182845", "organization or folder id", "271828182845"),
        ("see //depot/acme/tools/build.py", "monorepo path", "//depot/acme/tools/build.py"),
        ("target //acme/svc/api:server", "monorepo path", "//acme/svc/api:server"),
    ],
)
def test_detectors_extract_identifier_shapes(line, kind, value):
    assert (kind, value) in _kinds(line)


@pytest.mark.parametrize(
    "line",
    [
        "result = subprocess.run(cmd)",
        "logger.info('x')",
        "self.app.state = 1",
        "open('README.md')",
        "env.dev and env.prd",
        "jsc://usage-context.js",
        "project = dependency.layer1.outputs.id",
        "x = foo.bar.baz",
    ],
)
def test_code_tokens_are_not_identifiers(line):
    assert _kinds(line) == []


def test_high_risk_formats_get_sharper_labels(allow):
    email_domain = "google" + ".com"  # assembled only so the leak scan of this test file stays clean
    hits = guard_ids.scan_line("x:1", f"owner someone@{email_domain}", allow)
    assert [h.kind for h in hits] == ["corporate email"]
    hits = guard_ids.scan_line("x:1", "db at pg01.corp.acme-widgets.net", allow)
    assert [h.kind for h in hits] == ["internal hostname"]
    hits = guard_ids.scan_line("x:1", "svc.intranet", allow)
    assert [h.kind for h in hits] == ["internal hostname"]


@pytest.mark.parametrize(
    "line",
    [
        "camila.rocha@example.com",
        "https://knowledge-base.esmeralda.internal/mcp",
        "sa-agent@esm-dev-cx-agents.iam.gserviceaccount.com",
        "projects/esm-dev-governance/locations/us-central1",
        "https://aiplatform.googleapis.com/v1",
        "image: us-central1-docker.pkg.dev/demo-cicd/esmeralda/app",
        "service-000000000000@serverless-robot-prod.iam.gserviceaccount.com",
        "projects/000000000000",
        "billing_account = " + "-".join(["012345", "6789AB", "CDEF01"]),
        "agents.global.org-1234567890.system.id.goog",
        "https://github.com/google/esmeralda",
        "files.pythonhosted.org",
    ],
)
def test_repository_allowlist_accepts_synthetic_and_public_values(allow, line):
    assert guard_ids.scan_line("x:1", line, allow) == []


def test_allowlist_globs_and_regexes(tmp_path):
    (tmp_path / "contracts").mkdir()
    (tmp_path / "contracts/guard-allowlist.yaml").write_text(
        "skip_paths: [vendor/*]\n"
        "allow:\n"
        "  any: ['*.example']\n"
        "  email: ['*@acme.example', 're:ops-[0-9]+@widgets\\.test']\n"
    )
    allow = guard_ids.Allowlist.load(tmp_path)
    assert allow.allows("hostname", "api.example")
    assert allow.allows("email", "a@acme.example")
    assert allow.allows("email", "OPS-12@widgets.test")
    assert not allow.allows("email", "ops-x@widgets.test")
    assert allow.skips("vendor/lib.py") and not allow.skips("src/lib.py")
    assert guard_ids.scan_lines("vendor/lib.py", [(1, "x@acme-widgets.net")], allow) == []


def test_missing_allowlist_flags_everything(tmp_path):
    allow = guard_ids.Allowlist.load(tmp_path)
    assert guard_ids.scan_line("x:1", "user@example.com", allow)


def test_inline_escape_is_reported_not_failed(allow):
    line = "fallback = 'mirror.acme-widgets.net'  # guard: allow vendor mirror documented in the runbook"
    hits = guard_ids.scan_line("a.py:3", line, allow)
    violations, escapes = guard_ids.split(hits)
    assert violations == []
    assert escapes[0].escape == "vendor mirror documented in the runbook"
    assert escapes[0].value == "mirror.acme-widgets.net"
    # An escape on a line with nothing to escape is still reported.
    unused = guard_ids.scan_line("a.py:4", "x = 1  # guard: allow nothing here", allow)
    assert [(h.kind, h.escape) for h in unused] == [("inline escape", "nothing here")]


def _fake_staged(diff_text: str, name: str):
    def fake_run(cmd, **_):
        if "--name-only" in cmd:
            return subprocess.CompletedProcess(cmd, 0, f"{name}\n", "")
        return subprocess.CompletedProcess(cmd, 0, diff_text, "")

    return fake_run


def _diff(name: str, line: str) -> str:
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n@@ -0,0 +1,1 @@\n+{line}\n"


@pytest.fixture
def no_gitleaks(monkeypatch, tmp_path):
    monkeypatch.setattr(guard.shutil, "which", lambda _name: None)
    monkeypatch.setenv(guard.TERMS_ENV_VAR, str(tmp_path / "absent-terms.txt"))


def test_run_guard_fails_on_unlisted_identifier_and_masks_it(monkeypatch, no_gitleaks):
    monkeypatch.setattr(repo, "run", _fake_staged(_diff("docs/a.md", "call https://api.acme-widgets.net"), "docs/a.md"))
    data = guard.run_guard(REPO_ROOT, mode="staged")
    assert data["ok"] is False and data["gitleaks"] == "not installed"
    finding = data["findings"][0]
    assert finding["where"] == "docs/a.md:1"
    assert finding["rule"] == "identifier not on the allowlist: hostname"
    assert "acme-widgets.net" not in finding["snippet"]  # masked
    text = cli._format_guard(data)
    assert "contracts/guard-allowlist.yaml" in text


def test_run_guard_passes_allowlisted_and_reports_escapes(monkeypatch, no_gitleaks):
    line = "see https://knowledge-base.esmeralda.internal and x.acme-widgets.net  # guard: allow sample"
    monkeypatch.setattr(repo, "run", _fake_staged(_diff("docs/a.md", line), "docs/a.md"))
    data = guard.run_guard(REPO_ROOT, mode="staged", identifiers_report=True)
    assert data["ok"] is True
    assert [e["escape"] for e in data["escapes"]] == ["sample"]
    assert "inline escape" in cli._format_guard(data)


def test_commit_message_identifiers_are_checked(tmp_path, no_gitleaks):
    msg = tmp_path / "msg"
    msg.write_text("fix: route to build01.acme-widgets.org\n\n# comment line with x@acme-widgets.org\n")
    data = guard.run_guard(REPO_ROOT, message_file=msg)
    assert data["ok"] is False and len(data["findings"]) == 1


def test_identifiers_report_lists_counts(monkeypatch, no_gitleaks):
    monkeypatch.setattr(repo, "run", _fake_staged(_diff("a.md", "a.acme-widgets.net a.acme-widgets.net"), "a.md"))
    data = guard.run_guard(REPO_ROOT, mode="staged", identifiers_report=True)
    assert data["identifiers"] == [{"kind": "hostname", "value": "a.acme-widgets.net", "count": 1}]


def test_require_gitleaks_errors_when_missing(no_gitleaks):
    with pytest.raises(OpsError, match="gitleaks is required"):
        guard.run_gitleaks(REPO_ROOT, "all", required=True)
    assert guard.run_gitleaks(REPO_ROOT, "all") == ("not installed", [])


def test_gitleaks_findings_are_parsed(monkeypatch, tmp_path):
    monkeypatch.setattr(guard.shutil, "which", lambda _name: "/usr/bin/gitleaks")
    seen: list[list[str]] = []

    def fake_run(cmd, **_):
        seen.append(cmd)
        report = Path(cmd[cmd.index("--report-path") + 1])
        report.write_text(json.dumps([
            {"RuleID": "generic-api-key", "File": str(tmp_path / "src/app.py"), "StartLine": 7, "Commit": ""},
            {"RuleID": "github-pat", "File": "docs/x.md", "StartLine": 2, "Commit": "abcdef1234567890"},
        ]))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(repo, "run", fake_run)
    status, findings = guard.run_gitleaks(tmp_path, "diff", "origin/main...HEAD")
    assert status == "ran"
    assert [(f.where, f.rule) for f in findings] == [
        ("src/app.py:7", "gitleaks: generic-api-key"),
        ("docs/x.md:2 (abcdef1234)", "gitleaks: github-pat"),
    ]
    cmd = seen[0]
    assert cmd[1:3] == ["git", str(tmp_path)] and "--log-opts" in cmd
    assert "--ignore-gitleaks-allow" in cmd and "--redact" in cmd
    assert cmd[cmd.index("--config") + 1] == str(tmp_path / ".gitleaks.toml")


def test_gitleaks_config_has_only_synthetic_allowlist():
    text = (REPO_ROOT / ".gitleaks.toml").read_text()
    assert "useDefault = true" in text
    assert "paths" not in text  # no path-wide exemptions, only narrow regexes
