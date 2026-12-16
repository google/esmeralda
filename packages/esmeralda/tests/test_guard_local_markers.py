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

"""Local marker terms file and string-fragment reconstruction in ``esmeralda guard`` (synthetic terms only)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from esmeralda import cli
from esmeralda.ops import guard, repo
from esmeralda.ops.repo import OpsError

TERMS = "# synthetic markers\n\nacme-internal\nexample-corp\nwidget\\.test\n"


@pytest.fixture
def terms(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "config" / "guard-terms.txt"
    path.parent.mkdir()
    path.write_text(TERMS)
    monkeypatch.setenv(guard.TERMS_ENV_VAR, str(path))
    return path


def _rules(path: Path) -> list:
    return guard.BUILTIN_CONTENT_RULES + guard.load_terms(path)


def test_builtin_rules_are_generic():
    labels = [label for label, _ in guard.BUILTIN_CONTENT_RULES]
    assert not any("customer" in label or "marker" in label for label in labels)
    assert not guard.scan_text("x.py:1", "deployed for acme-internal")


def test_terms_file_default_and_env(monkeypatch, tmp_path):
    monkeypatch.delenv(guard.TERMS_ENV_VAR, raising=False)
    assert guard.terms_file() == guard.DEFAULT_TERMS_FILE.expanduser()
    monkeypatch.setenv(guard.TERMS_ENV_VAR, str(tmp_path / "t.txt"))
    assert guard.terms_file() == tmp_path / "t.txt"


def test_missing_terms_file_means_no_extra_rules(tmp_path):
    assert guard.load_terms(tmp_path / "absent.txt") == []
    assert guard.load_terms(None) == []


def test_terms_match_case_insensitively_as_whole_words(terms):
    rules = guard.load_terms(terms)
    assert [label for label, _ in rules] == ["local marker #3", "local marker #4", "local marker #5"]
    assert guard.scan_text("a.md:1", "Deployed for ACME-Internal today", rules)
    assert guard.scan_text("a.md:1", "host api.widget.test", rules)
    assert not guard.scan_text("a.md:1", "xacme-internalx and example-corporate", rules)
    assert not guard.scan_text("a.md:1", "widgetxtest", rules)


def test_invalid_term_regex_is_reported(tmp_path):
    bad = tmp_path / "terms.txt"
    bad.write_text("ok\n(unclosed\n")
    with pytest.raises(OpsError, match=r"terms.txt:2"):
        guard.load_terms(bad)


def test_terms_file_inside_repository_is_refused(tmp_path):
    root = tmp_path / "checkout"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    inside = root / "guard-terms.txt"
    inside.write_text("acme-internal\n")
    with pytest.raises(OpsError, match="outside the repository"):
        guard.load_terms(inside, root)
    outside = tmp_path / "guard-terms.txt"
    outside.write_text("acme-internal\n")
    assert guard.load_terms(outside, root)


@pytest.mark.parametrize(
    "source",
    [
        'X = "acme" + "-internal"\n',
        'X = r"\\b(?:" + "acme-" + r"internal|" + "other)"\n',
        'X = ("acme-"\n     "internal")\n',
        'X = "".join(["exam", "ple-", "corp"])\n',
        'name = "y"\nX = f"acme-{name} " + "example" + "-corp"\n',
        'X = "widget" + r"\\.test"\n',
    ],
)
def test_concatenated_fragments_are_reconstructed(terms, source):
    findings = guard.scan_concatenations("mod.py", source, _rules(terms))
    assert findings, source
    assert all("joined from string fragments" in f.rule for f in findings)


def test_concatenation_check_ignores_unrelated_or_partial_strings(terms):
    source = 'a = "acme" + x + "-internal"\nb = "example" + "-docs"\nc = f"{x}corp"\n'
    assert guard.scan_concatenations("mod.py", source, _rules(terms)) == []


def test_concatenation_check_needs_local_terms():
    assert guard.scan_concatenations("mod.py", 'X = "acme" + "-internal"\n', guard.BUILTIN_CONTENT_RULES) == []


def test_concatenation_check_limited_to_added_lines(terms):
    source = 'A = "acme" + "-internal"\nB = 1\n'
    assert guard.scan_concatenations("mod.py", source, _rules(terms), lines={2}) == []
    assert guard.scan_concatenations("mod.py", source, _rules(terms), lines={1})


def test_scan_files_flags_fragments_with_terms(tmp_path, terms):
    (tmp_path / "mod.py").write_text('X = "exam" + "ple-corp"\n')
    findings = guard.scan_files(tmp_path, ["mod.py"], _rules(terms))
    assert [f.where for f in findings] == ["mod.py:1"]
    assert guard.scan_files(tmp_path, ["mod.py"]) == []


def test_guard_staged_with_and_without_terms(tmp_path, monkeypatch, terms):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / "mod.py").write_text('X = "acme" + "-internal"\n')
    diff_text = (
        "diff --git a/mod.py b/mod.py\n--- /dev/null\n+++ b/mod.py\n@@ -0,0 +1,1 @@\n"
        '+X = "acme" + "-internal"\n'
    )

    def fake_run(cmd, **_):
        if "--name-only" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "mod.py\n", "")
        return subprocess.CompletedProcess(cmd, 0, diff_text, "")

    monkeypatch.setattr(repo, "run", fake_run)
    monkeypatch.setattr(guard, "_repo_trees", lambda _root: [root.resolve()])

    data = guard.run_guard(root, mode="staged")
    assert data["ok"] is False and data["local_markers"] == str(terms)
    assert data["findings"][0]["where"] == "mod.py:1"

    monkeypatch.setenv(guard.TERMS_ENV_VAR, str(tmp_path / "absent.txt"))
    data = guard.run_guard(root, mode="staged")
    assert data["ok"] is True and data["local_markers"] is None
    assert "No local marker terms file configured" in cli._format_guard(data)


def test_terms_status_never_returns_terms(terms):
    status = guard.terms_status()
    assert status == {"path": str(terms), "configured": True, "terms": 3}
