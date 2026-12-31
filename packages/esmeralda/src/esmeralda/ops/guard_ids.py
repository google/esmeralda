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

"""Identifier allowlist for ``esmeralda guard``: flag every identifier-shaped value not known to be safe.

A denylist only catches what someone thought of. This check inverts the logic: it extracts every
value shaped like an environment identifier (emails, hostnames and URL hosts, GCP project ids in
identifier contexts, 12-digit project numbers, billing account ids, organization/folder ids) and
flags any value that does not match the reviewed allowlist in ``contracts/guard-allowlist.yaml``
(synthetic naming patterns, RFC 2606 example names, ``*.esmeralda.internal``, public API and
package hosts, the fictional sample data).

A line may carry a reviewed inline escape comment (see ``ESCAPE_RE``) with a reason: its identifiers
are not flagged, but every escape is reported so a reviewer sees it.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ALLOWLIST_FILE = Path("contracts/guard-allowlist.yaml")
# Only in a comment (``# ...``, ``// ...``, ``<!-- ...``, ``-- ...``, ``; ...``, ``/* ...``), so prose that
# mentions the syntax is not an escape.
ESCAPE_RE = re.compile(r"(?:#|//|<!--|--|;|/\*)\s*guard:\s*allow\b[ \t]*(?P<reason>[^\n]*?)\s*(?:-->|\*/)?\s*$", re.I)

# Top-level domains treated as hostnames. Strong TLDs count with two labels (``example.com``); weak
# TLDs that collide with code (``self.app``, ``env.dev``) need three or more labels.
_STRONG_TLDS = "com|net|org|io|goog|google|internal|corp|intranet|lan|edu|gov|test|example|invalid|localhost"
_WEAK_TLDS = "app|dev|run|cloud|local|ai"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOST_END = r"(?![A-Za-z0-9_-])(?!\.[A-Za-z0-9])(?!\s*\()"
_URL_SCHEMES = "https?|wss?|grpcs?|ftp|ssh|git"

DETECTORS: list[tuple[str, re.Pattern[str]]] = [
    ("email", re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@(?:" + _LABEL + r"\.)+[A-Za-z]{2,}\b")),
    (
        "hostname",
        re.compile(
            r"(?<![A-Za-z0-9_@./-])(?:\*\.)?(?:"
            + r"(?:" + _LABEL + r"\.)+(?:" + _STRONG_TLDS + r")"
            + r"|(?:" + _LABEL + r"\.){2,}(?:" + _WEAK_TLDS + r")"
            + r"|\*\.(?:" + _LABEL + r"\.)*(?:" + _WEAK_TLDS + r")"
            + r")"
            + _HOST_END,
            re.IGNORECASE,
        ),
    ),
    (
        "url host",
        re.compile(r"\b(?:" + _URL_SCHEMES + r")://(?:[^/\s@'\"]+@)?(?P<v>[A-Za-z0-9.-]+\.[A-Za-z]{2,})", re.I),
    ),
    (
        "project id",
        re.compile(
            r"(?:\bprojects/|\bproject(?:_id)?\s*[:=]\s*[\"']?|--project[= ]|\bgcr\.io/|-docker\.pkg\.dev/)"
            r"(?P<v>[a-z][a-z0-9-]{4,28}[a-z0-9])(?![A-Za-z0-9_.\[(-])"
        ),
    ),
    (
        "project number",
        re.compile(
            r"(?:\bprojects/|\bproject_number\s*[:=]\s*[\"']?|\bservice-|\bproject-number[:=])(?P<v>[0-9]{12})\b"
        ),
    ),
    ("billing account id", re.compile(r"\b[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}\b")),
    ("organization or folder id", re.compile(r"\b(?:organizations|folders)/(?P<v>[0-9]{6,})\b")),
    # Monorepo-style paths and build labels (``//depot/<path>``, ``//<package>:<target>``).
    (
        "monorepo path",
        re.compile(r"(?<![:\w/])(?P<v>//(?:depot/[\w./-]+|[a-z0-9_]+(?:/[a-z0-9_.-]+)*:[A-Za-z0-9_.+-]+))"),
    ),
]

# Hostname labels or TLDs that mark a corporate / internal network name.
_INTERNAL_HOST_RE = re.compile(r"(?:^|\.)(?:corp|intranet|internal|lan)(?:\.|$)", re.IGNORECASE)
_CORPORATE_EMAIL_RE = re.compile(r"@google\.com$", re.IGNORECASE)


def label(kind: str, value: str) -> str:
    """A sharper label for a few high-risk formats (the allowlist still applies by base kind)."""
    if kind == "email" and _CORPORATE_EMAIL_RE.search(value):
        return "corporate email"
    if kind == "hostname" and _INTERNAL_HOST_RE.search(value.lstrip("*.")):
        return "internal hostname"
    return kind


@dataclass
class Allowlist:
    """``kind -> [glob or re:regex, ...]``; ``any`` applies to every kind."""

    entries: dict[str, list[str]] = field(default_factory=dict)
    paths: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, root: Path) -> Allowlist:
        path = root / ALLOWLIST_FILE
        if not path.is_file():
            return cls()
        data = yaml.safe_load(path.read_text()) or {}
        entries: dict[str, list[str]] = {}
        for kind, values in (data.get("allow") or {}).items():
            entries[str(kind)] = [str(v) for v in values or []]
        return cls(entries, [str(p) for p in data.get("skip_paths") or []])

    def skips(self, rel_path: str) -> bool:
        return any(fnmatch.fnmatch(rel_path, glob) for glob in self.paths)

    def allows(self, kind: str, value: str) -> bool:
        low = value.lower()
        for pattern in self.entries.get(kind, []) + self.entries.get("any", []):
            if pattern.startswith("re:"):
                if re.fullmatch(pattern[3:], value, re.IGNORECASE):
                    return True
            elif fnmatch.fnmatch(low, pattern.lower()):
                return True
        return False


@dataclass(frozen=True)
class IdHit:
    where: str
    kind: str
    value: str
    escape: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = {"where": self.where, "kind": self.kind, "value": self.value}
        if self.escape is not None:
            data["escape"] = self.escape
        return data


def _normalize(kind: str, value: str) -> str:
    value = value.strip().rstrip(".")
    if kind == "email":
        return value.lower()
    if kind in ("hostname", "url host"):
        return value.lower()
    return value


def _host_kind(kind: str) -> str:
    return "hostname" if kind == "url host" else kind


def extract(line: str) -> list[tuple[str, str]]:
    """``(kind, value)`` for every identifier-shaped value on a line."""
    out: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    emails: list[str] = []
    for kind, rx in DETECTORS:
        for match in rx.finditer(line):
            raw = match.group("v") if "v" in rx.groupindex else match.group(0)
            value = _normalize(kind, raw)
            kind_out = _host_kind(kind)
            if kind == "email":
                emails.append(value)
            if kind_out == "hostname" and any(e.endswith("@" + value) for e in emails):
                continue  # the domain of an email already reported
            key = (kind_out, value)
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


def scan_line(where: str, line: str, allow: Allowlist) -> list[IdHit]:
    escape = ESCAPE_RE.search(line)
    hits: list[IdHit] = []
    for kind, value in extract(line):
        if allow.allows(kind, value):
            continue
        hits.append(IdHit(where, label(kind, value), value, escape.group("reason").strip() if escape else None))
    if escape and not hits:
        hits.append(IdHit(where, "inline escape", "", escape.group("reason").strip()))
    return hits


def scan_lines(path: str, numbered: list[tuple[int, str]], allow: Allowlist) -> list[IdHit]:
    if allow.skips(path):
        return []
    hits: list[IdHit] = []
    for lineno, text in numbered:
        hits.extend(scan_line(f"{path}:{lineno}", text, allow))
    return hits


def split(hits: list[IdHit]) -> tuple[list[IdHit], list[IdHit]]:
    """``(violations, escapes)``: escaped hits are reported, not failed."""
    return [h for h in hits if h.escape is None], [h for h in hits if h.escape is not None]
