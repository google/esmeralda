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

"""Public-repository sensitive-content scanner (``esmeralda guard``).

Scans staged changes (``--staged``), a git diff range (``--diff <range>``), all tracked files
(``--all``), or a commit message file (``--message-file``) for:

* built-in content rules: PEM private keys, service-account key fields, API keys and OAuth/PAT
  tokens, billing account IDs and shortlinks. They are generic on purpose;
* optional deployment-specific markers from a **local terms file outside the repository**
  (``$ESMERALDA_GUARD_TERMS_FILE``, else ``~/.config/esmeralda/guard-terms.txt``): one term or
  regex per line, ``#`` comments, matched case-insensitively as whole words. Python string
  literals concatenated with ``+``, implicit adjacency, ``str.join`` or f-strings are joined
  before matching, so a term split into fragments is still caught. Deployment-specific markers
  never belong in the repository, not even split or encoded;
* built-in path rules: ``*.tfvars``, ``*.tfstate*``, ``*.tfplan``, ``.env*`` (except
  ``.env.example``), key files, local agent state directories, and ``.local_states``;
* optional user-supplied regex patterns from ``$ESMERALDA_SENSITIVE_PATTERNS_FILE`` or
  ``<git-common-dir>/info/sensitive-patterns`` (one case-insensitive regex per line);
* committed catalog snapshots (``*/snapshots/*.json`` or any JSON file with the
  ``esmeralda.catalog.snapshot`` header) are also checked for environment literals and secrets:
  raw 12-digit project numbers, organization or folder ids, emails and IAM members / LDAP-like
  users, and token-like strings (:data:`esmeralda.catalog.snapshot.SNAPSHOT_RULES`). Snapshots must
  use placeholders (``{org}``, ``{project:<alias>}``, ``{project_number:<alias>}``, ...) instead;
* the **identifier allowlist** (:mod:`esmeralda.ops.guard_ids`): every identifier-shaped value
  (emails, hostnames, project ids and numbers, billing/org/folder ids, monorepo paths) that is not
  on ``contracts/guard-allowlist.yaml`` fails; reviewed inline escapes are reported;
* ``gitleaks`` (entropy and provider secret rules, config ``.gitleaks.toml``) when it is on
  ``PATH``; ``--require-gitleaks`` makes a missing binary an error (CI).
"""

from __future__ import annotations

import ast
import fnmatch
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from esmeralda.catalog.snapshot import SNAPSHOT_RULES, is_snapshot_text
from esmeralda.ops import guard_ids, repo
from esmeralda.ops.repo import OpsError

log = logging.getLogger(__name__)

SNAPSHOT_GUARD_RULES: list[tuple[str, re.Pattern[str]]] = [
    (f"catalog snapshot: {rule}", pattern) for rule, pattern in SNAPSHOT_RULES
]

TERMS_ENV_VAR = "ESMERALDA_GUARD_TERMS_FILE"
DEFAULT_TERMS_FILE = Path("~/.config/esmeralda/guard-terms.txt")
LOCAL_MARKER_RULE = "local marker"

# Constructed from fragments so this source file never matches its own rules or grep hooks.
_SHORTLINK_RE = re.compile(
    r"(?<![A-Za-z0-9_/.:-])(?:" + "g" + r"o/[a-z][a-z0-9_/-]{2,}|(?:" + "b|c" + r"l)/[0-9]{4,})\b"
)

BUILTIN_CONTENT_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("PEM block / private key", re.compile(r"-{5}BEGIN (?!CERTIFICATE)[A-Z0-9 ]*-{5}")),
    ("private key field", re.compile(r"\"private_key\"\s*:\s*\"-")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("Google OAuth access token", re.compile(r"\bya29\.[0-9A-Za-z_\-]{20,}")),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("AWS access key id", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Bearer token literal", re.compile(r"[Bb]earer\s+[A-Za-z0-9_\-\.=]{40,}")),
    (
        "GCP billing account ID",
        re.compile(
            r"\b(?!"
            + "012345"
            + r"-6789AB-CDEF01|"
            + "000000"
            + r"-000000-000000)[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}\b"
        ),
    ),
    ("internal shortlink", _SHORTLINK_RE),
]

_DOT_AGENT_DIR = "." + "gem" + "ini/*"

BUILTIN_PATH_RULES: list[tuple[str, str]] = [
    ("Terraform variables file", "*.tfvars"),
    ("Terraform variables file", "*.tfvars.json"),
    ("Terraform state", "*.tfstate"),
    ("Terraform state", "*.tfstate.*"),
    ("Terraform plan", "*.tfplan"),
    ("environment file", ".env"),
    ("environment file", ".env.*"),
    ("key material", "*.pem"),
    ("key material", "*.key"),
    ("key material", "*.p12"),
    ("key material", "id_rsa*"),
    ("local agent state", ".adk/*"),
    ("local agent state", _DOT_AGENT_DIR),
    ("local session database", "*.sqlite3"),
    ("local session database", "*.db"),
    ("local Terraform state directory", ".local_states*"),
    ("saved plan / verify log", ".plans/*"),
    ("saved plan directory", ".esmeralda/*"),
]
PATH_ALLOW = {".env.example"}


@dataclass(frozen=True)
class Finding:
    where: str
    rule: str
    snippet: str = ""

    def to_dict(self) -> dict[str, str]:
        data = {"where": self.where, "rule": self.rule}
        if self.snippet:
            data["snippet"] = self.snippet
        return data

    def __str__(self) -> str:
        return f"  {self.where}: {self.rule}" + (f"  [{self.snippet}]" if self.snippet else "")


def mask(text: str) -> str:
    text = text.strip()
    return text if len(text) <= 8 else f"{text[:6]}…({len(text)} chars)"


def load_patterns(path: Path | None) -> list[tuple[str, re.Pattern[str]]]:
    """Local patterns: one regex per line, case-insensitive; blank lines and ``#`` comments ignored."""
    if path is None or not path.is_file():
        return []
    rules: list[tuple[str, re.Pattern[str]]] = []
    for n, raw in enumerate(path.read_text(errors="replace").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            rules.append((f"local pattern #{n}", re.compile(line, re.IGNORECASE)))
        except re.error as exc:
            raise OpsError(f"{path}:{n}: invalid regex ({exc})") from exc
    return rules


def _git_common_dir(root: Path | None) -> Path | None:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    common_path = Path(proc.stdout.strip())
    if not common_path.is_absolute():
        common_path = ((root or Path.cwd()) / common_path).resolve()
    return common_path


def patterns_file(root: Path | None = None) -> Path | None:
    env = os.environ.get("ESMERALDA_SENSITIVE_PATTERNS_FILE")
    if env:
        return Path(env).expanduser()
    common_path = _git_common_dir(root)
    if common_path is None:
        return None
    return common_path / "info" / "sensitive-patterns"


# ── Local deployment-specific markers ─────────────────────────────────────────────────────────

_no_terms_logged = False


def terms_file() -> Path:
    """``$ESMERALDA_GUARD_TERMS_FILE`` if set, else ``~/.config/esmeralda/guard-terms.txt``."""
    env = os.environ.get(TERMS_ENV_VAR)
    return Path(env).expanduser() if env else DEFAULT_TERMS_FILE.expanduser()


def _repo_trees(root: Path | None) -> list[Path]:
    """The checkout at ``root`` and, for a worktree, the main checkout that owns the git dir."""
    trees: list[Path] = []
    if root is not None:
        trees.append(root.resolve())
    common = _git_common_dir(root)
    if common is not None and common.name == ".git":
        trees.append(common.parent.resolve())
    return trees


def _inside(path: Path, tree: Path) -> bool:
    try:
        path.relative_to(tree)
    except ValueError:
        return False
    return True


def term_pattern(term: str) -> re.Pattern[str]:
    """A whole-word, case-insensitive pattern for one term (a plain word or a regex)."""
    return re.compile(r"(?<![A-Za-z0-9_])(?:" + term + r")(?![A-Za-z0-9_])", re.IGNORECASE)


def load_terms(path: Path | None, root: Path | None = None) -> list[tuple[str, re.Pattern[str]]]:
    """Local deployment-specific markers: one term or regex per line; blank lines and ``#`` comments ignored.

    A missing file means no extra rules. A file inside the repository (or the main checkout of a
    worktree) is refused: those markers must never be committed.
    """
    global _no_terms_logged
    if path is None or not path.is_file():
        if not _no_terms_logged:
            log.info("esmeralda guard: no local marker terms file configured (%s)", path or TERMS_ENV_VAR)
            _no_terms_logged = True
        return []
    resolved = path.resolve()
    for tree in _repo_trees(root):
        if _inside(resolved, tree):
            raise OpsError(
                f"{path}: the guard terms file must live outside the repository "
                f"(default {DEFAULT_TERMS_FILE}, or set ${TERMS_ENV_VAR})"
            )
    rules: list[tuple[str, re.Pattern[str]]] = []
    for n, raw in enumerate(path.read_text(errors="replace").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            rules.append((f"{LOCAL_MARKER_RULE} #{n}", term_pattern(line)))
        except re.error as exc:
            raise OpsError(f"{path}:{n}: invalid term regex ({exc})") from exc
    return rules


def terms_status(root: Path | None = None) -> dict[str, Any]:
    """For ``doctor``: where the local terms file is and how many terms it holds (never the terms)."""
    path = terms_file()
    try:
        count = len(load_terms(path, root))
    except OpsError as exc:
        return {"path": str(path), "configured": False, "terms": 0, "error": str(exc)}
    return {"path": str(path), "configured": path.is_file(), "terms": count}


# ── String-literal concatenation (fragments joined before matching) ───────────────────────────


def _const_str(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _concat_pieces(node: ast.AST) -> list[str | None] | None:
    """Flattened pieces of a ``+`` chain / f-string (``None`` marks a non-literal operand)."""
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _concat_pieces(node.left)
        right = _concat_pieces(node.right)
        if left is None and right is None:
            return None
        return (left if left is not None else [None]) + (right if right is not None else [None])
    if isinstance(node, ast.JoinedStr):
        return [_const_str(v) for v in node.values]
    value = _const_str(node)
    return [value] if value is not None else None


def _joined_strings(node: ast.AST) -> list[str]:
    """Strings a node reconstructs from several literal fragments, or ``[]``."""
    out: list[str] = []
    # "sep".join([... literals ...])
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "join"
        and _const_str(node.func.value) is not None
        and len(node.args) == 1
        and isinstance(node.args[0], (ast.List, ast.Tuple, ast.Set))
    ):
        items = [_const_str(e) for e in node.args[0].elts]
        if len(items) > 1 and all(i is not None for i in items):
            out.append(str(_const_str(node.func.value)).join(i for i in items if i is not None))
        return out
    # A single literal spanning several lines: implicit adjacent concatenation.
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        if (getattr(node, "end_lineno", None) or node.lineno) > node.lineno:
            out.append(node.value)
        return out
    pieces = _concat_pieces(node)
    if pieces is None or len(pieces) < 2:
        return out
    run: list[str] = []
    for piece in [*pieces, None]:
        if piece is None:
            if len(run) > 1:
                out.append("".join(run))
            run = []
        else:
            run.append(piece)
    # f-strings: literal parts joined around the formatted values, too.
    if isinstance(node, ast.JoinedStr):
        literal = [p for p in pieces if p is not None]
        if len(literal) > 1:
            out.append("".join(literal))
    return out


def _unescape(text: str) -> str:
    """Regex-source form to plain text (``corp\\.example`` -> ``corp.example``)."""
    return re.sub(r"\\(.)", r"\1", text)


def scan_concatenations(
    where: str,
    source: str,
    rules: list[tuple[str, re.Pattern[str]]],
    lines: set[int] | None = None,
) -> list[Finding]:
    """Flags Python string literals that, once joined, match a local marker rule.

    ``lines`` restricts the check to expressions that touch those (added) line numbers.
    """
    marker_rules = [r for r in rules if r[0].startswith(LOCAL_MARKER_RULE)]
    if not marker_rules:
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    findings: list[Finding] = []
    seen: set[tuple[int, str]] = set()

    def visit(node: ast.AST) -> None:
        joined = _joined_strings(node)
        if joined:
            start = getattr(node, "lineno", 0)
            end = getattr(node, "end_lineno", None) or start
            if lines is None or any(n in lines for n in range(start, end + 1)):
                for text in joined:
                    for rule, rx in marker_rules:
                        match = rx.search(text) or rx.search(_unescape(text))
                        if match and (start, rule) not in seen:
                            seen.add((start, rule))
                            label = f"{rule} (joined from string fragments)"
                            findings.append(Finding(f"{where}:{start}", label, mask(match.group(0))))
            if not isinstance(node, ast.Call):
                return
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return findings


def check_path(path: str) -> list[Finding]:
    base = path.rsplit("/", 1)[-1]
    if base in PATH_ALLOW:
        return []
    for rule, glob in BUILTIN_PATH_RULES:
        if fnmatch.fnmatch(base, glob) or fnmatch.fnmatch(path, glob) or fnmatch.fnmatch(path, f"*/{glob}"):
            return [Finding(path, f"{rule} must not be committed")]
    return []


def scan_text(
    where: str,
    line: str,
    rules: list[tuple[str, re.Pattern[str]]] | None = None,
) -> list[Finding]:
    active_rules = BUILTIN_CONTENT_RULES if rules is None else rules
    findings: list[Finding] = []
    for rule, rx in active_rules:
        match = rx.search(line)
        if match:
            findings.append(Finding(where, rule, mask(match.group(0))))
    return findings


def parse_added_lines(diff: str) -> list[tuple[str, int, str]]:
    """``(path, new line number, text)`` for every ``+`` line of a unified diff."""
    out: list[tuple[str, int, str]] = []
    path, lineno = "", 0
    hunk = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for line in diff.splitlines():
        if line.startswith("+++ "):
            target = line[4:]
            path = target[2:] if target.startswith("b/") else ("" if target == "/dev/null" else target)
            continue
        if line.startswith("--- "):
            continue
        match = hunk.match(line)
        if match:
            lineno = int(match.group(1))
            continue
        if line.startswith("+") and path:
            out.append((path, lineno, line[1:]))
            lineno += 1
        elif line.startswith(" "):
            lineno += 1
    return out


def is_snapshot(path: str, text: str = "") -> bool:
    """A committed catalog snapshot: ``*/snapshots/*.json``, or any JSON file with the snapshot header."""
    if not path.endswith(".json"):
        return False
    return fnmatch.fnmatch(path, "snapshots/*") or fnmatch.fnmatch(path, "*/snapshots/*") or is_snapshot_text(text)


def scan_diff(
    diff: str,
    paths: list[str],
    rules: list[tuple[str, re.Pattern[str]]] | None = None,
    root: Path | None = None,
) -> list[Finding]:
    active_rules = BUILTIN_CONTENT_RULES if rules is None else rules
    findings: list[Finding] = []
    path_text_rules = [r for r in active_rules if r[0].startswith("local") or "marker" in r[0]]
    for path in paths:
        findings.extend(check_path(path))
        findings.extend(scan_text(path, path, path_text_rules))
    added = parse_added_lines(diff)
    snapshots = set()
    for path in {p for p, _, _ in added}:
        text = "\n".join(t for p, _, t in added if p == path)
        if root is not None and (root / path).is_file():
            text = (root / path).read_text(errors="replace")
        if is_snapshot(path, text):
            snapshots.add(path)
    for path, lineno, text in added:
        line_rules = active_rules + SNAPSHOT_GUARD_RULES if path in snapshots else active_rules
        findings.extend(scan_text(f"{path}:{lineno}", text, line_rules))
    if root is not None and any(r[0].startswith(LOCAL_MARKER_RULE) for r in active_rules):
        for path in sorted({p for p, _, _ in added if p.endswith(".py")}):
            full = root / path
            if not full.is_file():
                continue
            added_lines = {n for p, n, _ in added if p == path}
            source = full.read_text(errors="replace")
            findings.extend(scan_concatenations(path, source, active_rules, added_lines))
    return findings


def scan_files(
    root: Path,
    paths: list[str],
    rules: list[tuple[str, re.Pattern[str]]] | None = None,
) -> list[Finding]:
    active_rules = BUILTIN_CONTENT_RULES if rules is None else rules
    findings: list[Finding] = []
    path_text_rules = [r for r in active_rules if r[0].startswith("local") or "marker" in r[0]]
    for rel_path in paths:
        findings.extend(check_path(rel_path))
        findings.extend(scan_text(rel_path, rel_path, path_text_rules))
        full = root / rel_path
        if not full.is_file():
            continue
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        text = raw.decode("utf-8", errors="replace")
        if rel_path.endswith(".py"):
            findings.extend(scan_concatenations(rel_path, text, active_rules))
        file_rules = active_rules + SNAPSHOT_GUARD_RULES if is_snapshot(rel_path, text) else active_rules
        matched_rules = [r for r in file_rules if r[1].search(text)]
        if not matched_rules:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            findings.extend(scan_text(f"{rel_path}:{lineno}", line, matched_rules))
    return findings


GITLEAKS_CONFIG = ".gitleaks.toml"


def _id_findings(hits: list[guard_ids.IdHit]) -> tuple[list[Finding], list[dict[str, Any]]]:
    violations, escapes = guard_ids.split(hits)
    findings = [Finding(h.where, f"identifier not on the allowlist: {h.kind}", mask(h.value)) for h in violations]
    return findings, [h.to_dict() for h in escapes]


def scan_identifiers_files(root: Path, paths: list[str], allow: guard_ids.Allowlist) -> list[guard_ids.IdHit]:
    hits: list[guard_ids.IdHit] = []
    for rel_path in paths:
        full = root / rel_path
        if allow.skips(rel_path) or not full.is_file():
            continue
        try:
            raw = full.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        lines = list(enumerate(raw.decode("utf-8", errors="replace").splitlines(), 1))
        hits.extend(guard_ids.scan_lines(rel_path, lines, allow))
    return hits


def scan_identifiers_diff(diff: str, allow: guard_ids.Allowlist) -> list[guard_ids.IdHit]:
    by_path: dict[str, list[tuple[int, str]]] = {}
    for path, lineno, text in parse_added_lines(diff):
        by_path.setdefault(path, []).append((lineno, text))
    hits: list[guard_ids.IdHit] = []
    for path, lines in by_path.items():
        hits.extend(guard_ids.scan_lines(path, lines, allow))
    return hits


def run_gitleaks(
    root: Path, mode: str, diff_range: str | None = None, *, required: bool = False
) -> tuple[str, list[Finding]]:
    """Runs ``gitleaks`` (if on PATH) with the repository config; returns ``(status, findings)``."""
    exe = shutil.which("gitleaks")
    if exe is None:
        if required:
            raise OpsError("gitleaks is required (--require-gitleaks) but not on PATH")
        return "not installed", []
    if mode == "all":
        target = [exe, "dir", str(root)]
    elif mode == "diff" and diff_range:
        target = [exe, "git", str(root), "--log-opts", diff_range]
    else:
        target = [exe, "git", str(root), "--pre-commit", "--staged"]
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "gitleaks.json"
        cmd = [
            *target,
            "--config", str(root / GITLEAKS_CONFIG),
            "--redact", "--no-banner", "--ignore-gitleaks-allow", "--log-level", "error",
            "--report-format", "json", "--report-path", str(report), "--exit-code", "0",
        ]  # fmt: skip
        res = repo.run(cmd, cwd=root, timeout=600.0, what="gitleaks")
        if res.returncode != 0:
            raise repo.failure("gitleaks", res)
        data = json.loads(report.read_text() or "[]") if report.is_file() else []
    findings: list[Finding] = []
    for item in data:
        path = str(item.get("File", ""))
        try:
            path = Path(path).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
        commit = str(item.get("Commit") or "")[:10]
        where = f"{path}:{item.get('StartLine', 0)}" + (f" ({commit})" if commit else "")
        findings.append(Finding(where, f"gitleaks: {item.get('RuleID', 'secret')}"))
    return "ran", findings


def run_guard(
    root: Path,
    *,
    mode: str = "staged",
    diff_range: str | None = None,
    message_file: str | Path | None = None,
    require_gitleaks: bool = False,
    identifiers_report: bool = False,
) -> dict[str, Any]:
    """Runs the sensitive-content scan in ``staged``, ``diff``, ``all`` or ``message`` mode."""
    if os.environ.get("SKIP_SENSITIVE_SCAN") == "1":
        return {"ok": True, "skipped": True, "mode": mode, "scanned_files": 0, "findings": []}

    pfile = patterns_file(root)
    tfile = terms_file()
    term_rules = load_terms(tfile, root)
    rules = BUILTIN_CONTENT_RULES + load_patterns(pfile) + term_rules
    allow = guard_ids.Allowlist.load(root)

    if message_file is not None:
        msg_path = Path(message_file)
        if not msg_path.is_file():
            raise OpsError(f"Commit message file not found: {message_file}")
        lines = msg_path.read_text(errors="replace").splitlines()
        kept = [(n, line) for n, line in enumerate(lines, 1) if not line.startswith("#")]
        findings = [f for n, line in kept for f in scan_text(f"commit message:{n}", line, rules)]
        id_findings, escapes = _id_findings(guard_ids.scan_lines("commit message", kept, allow))
        findings += id_findings
        return {
            "ok": not findings,
            "mode": "message",
            "scanned_files": 1,
            "local_markers": str(tfile) if term_rules else None,
            "escapes": escapes,
            "findings": [f.to_dict() for f in findings],
        }

    if diff_range:
        mode = "diff"

    if mode == "all":
        res = repo.run(["git", "ls-files"], cwd=root, timeout=30.0, what="git ls-files")
        if res.returncode != 0:
            raise repo.failure("git ls-files", res)
        paths = [p for p in res.stdout.splitlines() if p.strip()]
        findings = scan_files(root, paths, rules)
        id_hits = scan_identifiers_files(root, paths, allow)
    elif mode == "diff":
        if not diff_range:
            raise OpsError("--diff requires a commit range (e.g. origin/main...HEAD)")
        base_cmd = ["git", "diff", diff_range, "--no-color", "--no-ext-diff", "--diff-filter=ACMR"]
        diff_res = repo.run([*base_cmd, "-U0"], cwd=root, timeout=30.0, what=f"git diff {diff_range}")
        if diff_res.returncode != 0:
            raise repo.failure(f"git diff {diff_range}", diff_res)
        names_res = repo.run([*base_cmd, "--name-only"], cwd=root, timeout=30.0, what=f"git diff {diff_range}")
        paths = [p for p in names_res.stdout.splitlines() if p.strip()]
        findings = scan_diff(diff_res.stdout, paths, rules, root)
        id_hits = scan_identifiers_diff(diff_res.stdout, allow)
    else:
        base_cmd = ["git", "diff", "--cached", "--no-color", "--no-ext-diff", "--diff-filter=ACMR"]
        diff_res = repo.run([*base_cmd, "-U0"], cwd=root, timeout=30.0, what="git diff --cached")
        if diff_res.returncode != 0:
            raise repo.failure("git diff --cached", diff_res)
        names_res = repo.run([*base_cmd, "--name-only"], cwd=root, timeout=30.0, what="git diff --cached")
        paths = [p for p in names_res.stdout.splitlines() if p.strip()]
        findings = scan_diff(diff_res.stdout, paths, rules, root)
        id_hits = scan_identifiers_diff(diff_res.stdout, allow)

    id_findings, escapes = _id_findings(id_hits)
    findings += id_findings
    gitleaks_status, leak_findings = run_gitleaks(root, mode, diff_range, required=require_gitleaks)
    findings += leak_findings

    data: dict[str, Any] = {
        "ok": not findings,
        "mode": mode,
        "diff_range": diff_range,
        "scanned_files": len(paths),
        "local_patterns": str(pfile) if pfile and pfile.is_file() else None,
        "local_markers": str(tfile) if term_rules else None,
        "gitleaks": gitleaks_status,
        "escapes": escapes,
        "findings": [f.to_dict() for f in findings],
    }
    if identifiers_report:
        counts: dict[tuple[str, str], int] = {}
        for hit in guard_ids.split(id_hits)[0]:
            counts[(hit.kind, hit.value)] = counts.get((hit.kind, hit.value), 0) + 1
        data["identifiers"] = [
            {"kind": k, "value": v, "count": n} for (k, v), n in sorted(counts.items(), key=lambda kv: -kv[1])
        ]
    return data
