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

"""The guard sources hold generic rules only: no hardcoded list of deployment-specific markers.

Deployment-specific markers belong in a local terms file outside the repository
(``$ESMERALDA_GUARD_TERMS_FILE`` or ``~/.config/esmeralda/guard-terms.txt``), never in the source,
not even split into fragments or encoded. This test rejects word lists in the guard sources: a
regex alternation of three or more bare words, or a literal collection of three or more bare words,
after joining string fragments (``+``, implicit adjacency, ``str.join``, f-string literal parts).
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]

GUARD_SOURCES = (
    "packages/esmeralda/src/esmeralda/ops/guard.py",
    "packages/esmeralda/src/esmeralda/ops/guard_ids.py",
    "packages/esmeralda/tests/test_cli_ops.py",
    "packages/esmeralda/tests/test_guard_local_markers.py",
    "tests/guards/test_repo_guards.py",
    ".githooks/pre-commit",
    ".githooks/commit-msg",
)

# Generic words the guard sources may list (environment names, placeholder suffixes, synthetic test
# terms). Nothing deployment-specific goes here: such words belong in the local terms file.
GENERIC_WORDS = {
    "dev",
    "prd",
    "cicd",
    "host",
    "mcps",
    "mock",
    "acme-internal",
    "example-corp",
    "widget",
    "test",
    # Generic DNS top-level domains, URL schemes and network-zone labels used by the identifier
    # detectors (esmeralda.ops.guard_ids): formats, not names.
    "com", "net", "org", "io", "goog", "google", "internal", "corp", "intranet", "lan", "edu", "gov",
    "example", "invalid", "localhost", "app", "run", "cloud", "local", "ai",
    "https?", "wss?", "grpcs?", "ftp", "ssh", "git",
}

_BARE_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_-]*(?:\\?\.[A-Za-z0-9_-]+)*")
_GROUP = re.compile(r"\((?:\?:)?([^()]*\|[^()]*)\)")


def _const(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _flatten(node: ast.AST) -> str | None:
    """Literal text of a ``+`` chain / f-string, non-literal operands dropped; ``None`` if no literal."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [_flatten(node.left), _flatten(node.right)]
        return "".join(p for p in parts if p is not None) if any(p is not None for p in parts) else None
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant))
    return _const(node)


def _strings(tree: ast.AST) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.BinOp, ast.JoinedStr, ast.Constant)):
            text = _flatten(node)
            if text:
                out.append((node.lineno, text))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "join"
            and _const(node.func.value) is not None
            and node.args
            and isinstance(node.args[0], (ast.List, ast.Tuple, ast.Set))
        ):
            items = [_flatten(e) for e in node.args[0].elts]
            if all(i is not None for i in items):
                out.append((node.lineno, str(_const(node.func.value)).join(i for i in items if i is not None)))
    return out


def _word_alternations(text: str) -> list[list[str]]:
    """Alternations in a regex-like string whose branches are bare words or dotted host names."""
    found: list[list[str]] = []
    candidates = [m.group(1) for m in _GROUP.finditer(text)]
    if "|" in text and "(" not in text:
        candidates.append(text)
    for body in candidates:
        branches = [b.strip() for b in body.split("|")]
        words = [b for b in branches if _BARE_WORD.fullmatch(b.replace(r"\b", ""))]
        found.append([w.replace(r"\b", "").replace("\\", "").lower() for w in words])
    return found


def _word_collections(tree: ast.AST) -> list[tuple[int, list[str]]]:
    """Literal collections of bare words that feed a ``sep.join(...)`` (directly or through a name)."""
    joined_names: set[str] = set()
    joined_nodes: list[ast.AST] = []
    for node in ast.walk(tree):
        is_join = isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "join"
        if is_join and node.args:
            arg = node.args[0]
            if isinstance(arg, ast.Name):
                joined_names.add(arg.id)
            elif isinstance(arg, (ast.List, ast.Tuple, ast.Set)):
                joined_nodes.append(arg)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id in joined_names for t in targets):
                joined_nodes.append(node.value)
    out: list[tuple[int, list[str]]] = []
    for node in joined_nodes:
        assert isinstance(node, (ast.List, ast.Tuple, ast.Set))
        items = [_flatten(e) for e in node.elts]
        words = [_unescape(i).lower() for i in items if i is not None and _BARE_WORD.fullmatch(i)]
        if len(words) >= 3:
            out.append((node.lineno, words))
    return out


def _unescape(text: str) -> str:
    return text.replace("\\", "")


def find_marker_lists(source: str, python: bool = True) -> list[str]:
    problems: list[str] = []
    if not python:
        for lineno, line in enumerate(source.splitlines(), 1):
            for words in _word_alternations(line):
                if len(words) >= 3 and [w for w in words if w not in GENERIC_WORDS]:
                    problems.append(f"line {lineno}: alternation of {len(words)} bare words")
        return problems
    tree = ast.parse(source)
    for lineno, text in _strings(tree):
        for words in _word_alternations(text):
            specific = [w for w in words if w not in GENERIC_WORDS]
            if len(words) >= 3 and specific:
                problems.append(f"line {lineno}: regex alternation of {len(words)} bare words")
    for lineno, words in _word_collections(tree):
        if [w for w in words if w not in GENERIC_WORDS]:
            problems.append(f"line {lineno}: literal collection of {len(words)} bare words")
    return problems


@pytest.mark.parametrize("rel", GUARD_SOURCES)
def test_guard_sources_hold_no_marker_lists(rel):
    path = REPO_ROOT / rel
    assert path.is_file(), rel
    problems = find_marker_lists(path.read_text(), python=rel.endswith(".py"))
    assert not problems, (
        f"{rel}: hardcoded word list found. Deployment-specific markers belong in the local guard terms "
        "file (ESMERALDA_GUARD_TERMS_FILE or ~/.config/esmeralda/guard-terms.txt), never in the repository, "
        "not even split or encoded:\n" + "\n".join(problems)
    )


def test_guard_module_defines_no_marker_rule():
    source = (REPO_ROOT / GUARD_SOURCES[0]).read_text()
    tree = ast.parse(source)
    names = {t.id for n in ast.walk(tree) if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}
    assert not [n for n in names if re.search(r"(?i)marker_re|customer", n)]


@pytest.mark.parametrize(
    "source",
    [
        'X = re.compile(r"\\b(?:alpha|bravo|charlie)\\b")\n',
        'X = re.compile(r"\\b(?:" + "al" + r"pha|" + "bra" + r"vo|" + "char" + r"lie)\\b")\n',
        'X = re.compile("|".join(["alpha", "bravo", "charlie"]))\n',
        'X = re.compile("|".join(("al" + "pha", "bra" + "vo", "char" + "lie")))\n',
        'WORDS = ("alpha", "bra" "vo", r"charlie\\.example")\nX = re.compile("|".join(WORDS))\n',
        'X = re.compile(r"(?:alpha\\.example|bravo\\.example|charlie)")\n',
    ],
)
def test_detector_catches_planted_word_lists(source):
    assert find_marker_lists(source), source


@pytest.mark.parametrize(
    "source",
    [
        'X = re.compile(r"\\b(AKIA|ASIA)[0-9A-Z]{16}\\b")\n',
        'X = re.compile(r"\\besm-(?:dev|prd|cicd)-[a-z]+")\n',
        'X = re.compile(r"(?:go/[a-z]+|(?:b|c)l/[0-9]{4,})")\n',
        'X = ("Terraform state", "*.tfstate")\n',
        'ARGS = ["guard", "--staged", "--json", "deploy"]\n',
    ],
)
def test_detector_allows_generic_rules(source):
    assert not find_marker_lists(source), source
