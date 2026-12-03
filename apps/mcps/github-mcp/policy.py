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

"""Server-side least-privilege policy engine for the governed GitHub MCP server.

All repository allowlists, PR review restrictions, draft constraints, input validation, and
optional per-caller tool policies are enforced here server-side (fail-closed), independent of
agent prompts or client behavior.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

# Strict GitHub owner/repo slug: alphanumeric start/end, dots/underscores/hyphens allowed inside,
# no path traversal (`..`), no wildcards, no query/fragment characters.
_SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")
_BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x20\x7f\\~^:?*\[]|\.\.|@\{")

ALLOWED_STATES = frozenset({"open", "closed", "all"})
SAFE_REVIEW_EVENTS = frozenset({"COMMENT", "REQUEST_CHANGES"})
ALL_REVIEW_EVENTS = frozenset({"COMMENT", "REQUEST_CHANGES", "APPROVE"})

READ_TOOLS = frozenset(
    {
        "github_get_issue",
        "github_list_issues",
        "github_get_pr",
        "github_list_prs",
        "github_get_pr_diff",
        "github_get_pr_checks",
    }
)
WRITE_TOOLS = frozenset(
    {
        "github_comment_issue",
        "github_create_pr_review",
        "github_create_pr",
    }
)
ALL_TOOLS = READ_TOOLS | WRITE_TOOLS

# Explicitly forbidden mutating capabilities that must never be registered on this server.
FORBIDDEN_TOOL_NAMES = frozenset(
    {
        "merge_pr",
        "github_merge_pr",
        "delete_branch",
        "github_delete_branch",
        "push_files",
        "github_push_files",
        "create_release",
        "github_create_release",
        "update_branch_protection",
        "github_update_branch_protection",
    }
)

DEFAULT_MAX_DIFF_BYTES = 65536
MIN_DIFF_BYTES = 1024
MAX_DIFF_BYTES_CAP = 524288
DEFAULT_MAX_BODY_BYTES = 65536
MAX_LIST_LIMIT = 100


class PolicyViolationError(PermissionError):
    """Raised when a tool invocation violates server-side GitHub governance policy."""

    def __init__(self, message: str, *, reason: str = "policy_denied") -> None:
        super().__init__(message)
        self.reason = reason


def validate_slug(value: str, label: str) -> str:
    """Validate a GitHub owner or repository name against strict path-safe rules."""
    if not isinstance(value, str):
        raise PolicyViolationError(f"Invalid {label}: expected string.", reason="invalid_input")
    cleaned = value.strip()
    if not cleaned or ".." in cleaned or not _SLUG_RE.fullmatch(cleaned):
        raise PolicyViolationError(
            f"Invalid {label} {value!r}: must match GitHub slug rules without path traversal.",
            reason="invalid_input",
        )
    return cleaned


def normalize_repo(owner: str, repo: str) -> str:
    """Validate and return canonical lowercase ``owner/repo``."""
    clean_owner = validate_slug(owner, "owner")
    clean_repo = validate_slug(repo, "repo")
    return f"{clean_owner.lower()}/{clean_repo.lower()}"


def parse_repo_list(raw: str | None, *, env_name: str = "ALLOWED_REPOS") -> frozenset[str]:
    """Parse a comma-separated list of ``owner/repo`` entries, rejecting wildcards."""
    if not raw or not raw.strip():
        return frozenset()
    repos: set[str] = set()
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        if "*" in entry:
            raise ValueError(f"{env_name}: wildcards are not permitted in repository allowlists ({entry!r}).")
        parts = entry.split("/")
        if len(parts) != 2:
            raise ValueError(f"{env_name}: invalid repository {entry!r}; expected 'owner/repo'.")
        repos.add(normalize_repo(parts[0], parts[1]))
    return frozenset(repos)


def _parse_bool(value: str | None, *, default: bool = False) -> bool:
    if value is None or not value.strip():
        return default
    lowered = value.strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean value {value!r}; expected true or false.")


def _parse_int(value: str | None, *, default: int, minimum: int, maximum: int, env_name: str) -> int:
    if value is None or not value.strip():
        return default
    try:
        parsed = int(value.strip())
    except ValueError as exc:
        raise ValueError(f"{env_name}: expected integer, got {value!r}.") from exc
    if parsed < minimum or parsed > maximum:
        raise ValueError(f"{env_name}: value {parsed} out of bounds [{minimum}, {maximum}].")
    return parsed


@dataclass(frozen=True)
class CallerRule:
    """Optional per-caller narrowing rule (can only restrict, never widen server policy)."""

    allowed_tools: frozenset[str] | None = None
    allowed_read_repos: frozenset[str] | None = None
    allowed_write_repos: frozenset[str] | None = None


def parse_caller_tool_policy(raw: str | None) -> Mapping[str, CallerRule]:
    """Parse ``CALLER_TOOL_POLICY`` JSON into immutable per-caller narrowing rules."""
    if not raw or not raw.strip():
        return {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("CALLER_TOOL_POLICY must be a JSON object mapping caller names to rule objects.")
    rules: dict[str, CallerRule] = {}
    for caller_key, cfg in data.items():
        if not isinstance(caller_key, str) or not caller_key.strip() or not isinstance(cfg, dict):
            raise ValueError(f"CALLER_TOOL_POLICY: invalid entry for {caller_key!r}.")
        tools_raw = cfg.get("allowed_tools")
        allowed_tools: frozenset[str] | None = None
        if tools_raw is not None:
            if not isinstance(tools_raw, list) or not all(isinstance(t, str) for t in tools_raw):
                raise ValueError(f"CALLER_TOOL_POLICY[{caller_key!r}].allowed_tools must be a list of tool names.")
            unknown = set(tools_raw) - ALL_TOOLS
            if unknown:
                raise ValueError(f"CALLER_TOOL_POLICY[{caller_key!r}] references unknown tools: {sorted(unknown)}")
            allowed_tools = frozenset(tools_raw)

        read_repos: frozenset[str] | None = None
        if "allowed_read_repos" in cfg and cfg["allowed_read_repos"] is not None:
            if not isinstance(cfg["allowed_read_repos"], list):
                raise ValueError(f"CALLER_TOOL_POLICY[{caller_key!r}].allowed_read_repos must be a list.")
            read_repos = parse_repo_list(
                ",".join(cfg["allowed_read_repos"]), env_name=f"CALLER_TOOL_POLICY[{caller_key}]"
            )

        write_repos: frozenset[str] | None = None
        if "allowed_write_repos" in cfg and cfg["allowed_write_repos"] is not None:
            if not isinstance(cfg["allowed_write_repos"], list):
                raise ValueError(f"CALLER_TOOL_POLICY[{caller_key!r}].allowed_write_repos must be a list.")
            write_repos = parse_repo_list(
                ",".join(cfg["allowed_write_repos"]), env_name=f"CALLER_TOOL_POLICY[{caller_key}]"
            )

        rules[caller_key.strip().lower()] = CallerRule(
            allowed_tools=allowed_tools,
            allowed_read_repos=read_repos,
            allowed_write_repos=write_repos,
        )
    return rules


@dataclass(frozen=True)
class GitHubPolicy:
    """Immutable server-side governance policy for GitHub MCP operations."""

    allowed_read_repos: frozenset[str] = field(default_factory=frozenset)
    allowed_write_repos: frozenset[str] = field(default_factory=frozenset)
    denied_write_repos: frozenset[str] = field(default_factory=frozenset)
    allow_pr_approve: bool = False
    force_draft_pr: bool = False
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    caller_rules: Mapping[str, CallerRule] = field(default_factory=dict)

    @property
    def effective_read_repos(self) -> frozenset[str]:
        """Repositories readable by this server (explicit read allowlist plus write repos)."""
        return self.allowed_read_repos | self.allowed_write_repos

    @property
    def effective_write_repos(self) -> frozenset[str]:
        """Repositories writable by this server after applying explicit write denylists."""
        return self.allowed_write_repos - self.denied_write_repos

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> GitHubPolicy:
        """Load policy from environment variables. Fails closed when allowlists are unset."""
        env = environ if environ is not None else os.environ
        read_raw = env.get("ALLOWED_READ_REPOS") or env.get("GITHUB_ALLOWED_READ_REPOS") or env.get("ALLOWED_REPOS")
        write_raw = env.get("ALLOWED_WRITE_REPOS") or env.get("GITHUB_ALLOWED_WRITE_REPOS")
        denied_raw = env.get("DENIED_WRITE_REPOS") or env.get("GITHUB_DENIED_WRITE_REPOS")
        approve_raw = env.get("ALLOW_PR_APPROVE") or env.get("GITHUB_ALLOW_PR_APPROVE")
        draft_raw = env.get("FORCE_DRAFT_PR") or env.get("GITHUB_FORCE_DRAFT_PR")
        diff_raw = env.get("GITHUB_MAX_DIFF_BYTES") or env.get("MAX_DIFF_BYTES")
        body_raw = env.get("GITHUB_MAX_BODY_BYTES") or env.get("MAX_BODY_BYTES")
        caller_policy_raw = env.get("CALLER_TOOL_POLICY") or env.get("GITHUB_CALLER_TOOL_POLICY")

        return cls(
            allowed_read_repos=parse_repo_list(read_raw, env_name="ALLOWED_READ_REPOS"),
            allowed_write_repos=parse_repo_list(write_raw, env_name="ALLOWED_WRITE_REPOS"),
            denied_write_repos=parse_repo_list(denied_raw, env_name="DENIED_WRITE_REPOS"),
            allow_pr_approve=_parse_bool(approve_raw, default=False),
            force_draft_pr=_parse_bool(draft_raw, default=False),
            max_diff_bytes=_parse_int(
                diff_raw,
                default=DEFAULT_MAX_DIFF_BYTES,
                minimum=MIN_DIFF_BYTES,
                maximum=MAX_DIFF_BYTES_CAP,
                env_name="GITHUB_MAX_DIFF_BYTES",
            ),
            max_body_bytes=_parse_int(
                body_raw,
                default=DEFAULT_MAX_BODY_BYTES,
                minimum=256,
                maximum=262144,
                env_name="GITHUB_MAX_BODY_BYTES",
            ),
            caller_rules=parse_caller_tool_policy(caller_policy_raw),
        )

    def _caller_rule(self, caller: str | None, principal: str | None) -> CallerRule | None:
        if not self.caller_rules:
            return None
        for key in (caller, principal):
            if key and key.strip().lower() in self.caller_rules:
                return self.caller_rules[key.strip().lower()]
        return self.caller_rules.get("*")

    def check_caller_tool(self, tool_name: str, *, caller: str | None = None, principal: str | None = None) -> None:
        """Enforce optional per-caller tool allowlists when ``CALLER_TOOL_POLICY`` is configured."""
        if not self.caller_rules:
            return
        rule = self._caller_rule(caller, principal)
        if rule is None:
            raise PolicyViolationError(
                f"Caller {caller or principal or 'unknown'!r} has no rule in CALLER_TOOL_POLICY.",
                reason="caller_tool_denied",
            )
        if rule.allowed_tools is not None and tool_name not in rule.allowed_tools:
            raise PolicyViolationError(
                f"Caller {caller or principal or 'unknown'!r} is not permitted to invoke tool '{tool_name}'.",
                reason="caller_tool_denied",
            )

    def authorize_read(
        self,
        tool_name: str,
        owner: str,
        repo: str,
        *,
        caller: str | None = None,
        principal: str | None = None,
    ) -> tuple[str, str, str]:
        """Validate owner/repo and enforce read allowlists (server-wide + optional per-caller)."""
        self.check_caller_tool(tool_name, caller=caller, principal=principal)
        clean_owner = validate_slug(owner, "owner")
        clean_repo = validate_slug(repo, "repo")
        full = f"{clean_owner.lower()}/{clean_repo.lower()}"

        if not self.effective_read_repos:
            raise PolicyViolationError(
                "Repository read access denied: ALLOWED_READ_REPOS is empty (fail-closed).",
                reason="read_repo_not_allowed",
            )
        if full not in self.effective_read_repos:
            raise PolicyViolationError(
                f"Repository '{full}' is not in ALLOWED_READ_REPOS.",
                reason="read_repo_not_allowed",
            )

        rule = self._caller_rule(caller, principal)
        if rule is not None and rule.allowed_read_repos is not None and full not in rule.allowed_read_repos:
            raise PolicyViolationError(
                f"Caller {caller or principal or 'unknown'!r} is not allowed to read repository '{full}'.",
                reason="caller_repo_denied",
            )
        return clean_owner, clean_repo, full

    def authorize_write(
        self,
        tool_name: str,
        owner: str,
        repo: str,
        *,
        caller: str | None = None,
        principal: str | None = None,
    ) -> tuple[str, str, str]:
        """Validate owner/repo and enforce strict fail-closed write allowlists."""
        self.check_caller_tool(tool_name, caller=caller, principal=principal)
        clean_owner = validate_slug(owner, "owner")
        clean_repo = validate_slug(repo, "repo")
        full = f"{clean_owner.lower()}/{clean_repo.lower()}"

        if full in self.denied_write_repos:
            raise PolicyViolationError(
                f"Write access to repository '{full}' is explicitly denied by DENIED_WRITE_REPOS.",
                reason="write_repo_denied",
            )
        if not self.effective_write_repos:
            raise PolicyViolationError(
                "Repository write access denied: ALLOWED_WRITE_REPOS is empty (fail-closed).",
                reason="write_repo_not_allowed",
            )
        if full not in self.effective_write_repos:
            raise PolicyViolationError(
                f"Repository '{full}' is not in ALLOWED_WRITE_REPOS (read-only or unapproved target).",
                reason="write_repo_not_allowed",
            )

        rule = self._caller_rule(caller, principal)
        if rule is not None and rule.allowed_write_repos is not None and full not in rule.allowed_write_repos:
            raise PolicyViolationError(
                f"Caller {caller or principal or 'unknown'!r} is not allowed to write to repository '{full}'.",
                reason="caller_repo_denied",
            )
        return clean_owner, clean_repo, full

    def validate_review_event(self, event: str) -> str:
        """Validate a pull request review event, refusing APPROVE unless explicitly enabled."""
        if not isinstance(event, str) or not event.strip():
            raise PolicyViolationError("Review event must be a non-empty string.", reason="invalid_input")
        normalized = event.strip().upper()
        if normalized == "APPROVE" and not self.allow_pr_approve:
            raise PolicyViolationError(
                "Pull request approval (event='APPROVE') is forbidden by server policy (ALLOW_PR_APPROVE=false). "
                "Use 'COMMENT' or 'REQUEST_CHANGES'.",
                reason="pr_approve_forbidden",
            )
        allowed = ALL_REVIEW_EVENTS if self.allow_pr_approve else SAFE_REVIEW_EVENTS
        if normalized not in allowed:
            raise PolicyViolationError(
                f"Unsupported review event {event!r}; allowed events: {sorted(allowed)}.",
                reason="invalid_review_event",
            )
        return normalized

    def validate_pr_draft(self, draft: bool) -> bool:
        """Enforce draft-only pull requests when ``FORCE_DRAFT_PR=true``."""
        if not isinstance(draft, bool):
            raise PolicyViolationError("Parameter 'draft' must be a boolean.", reason="invalid_input")
        if self.force_draft_pr and not draft:
            raise PolicyViolationError(
                "Non-draft pull requests are forbidden by server policy (FORCE_DRAFT_PR=true).",
                reason="draft_pr_required",
            )
        return draft

    def validate_positive_int(self, value: int, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise PolicyViolationError(f"Parameter '{label}' must be a positive integer.", reason="invalid_input")
        return value

    def validate_state(self, state: str) -> str:
        if not isinstance(state, str):
            raise PolicyViolationError("Parameter 'state' must be a string.", reason="invalid_input")
        normalized = state.strip().lower()
        if normalized not in ALLOWED_STATES:
            raise PolicyViolationError(
                f"Invalid state {state!r}; expected one of {sorted(ALLOWED_STATES)}.",
                reason="invalid_input",
            )
        return normalized

    def validate_limit(self, limit: int) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise PolicyViolationError("Parameter 'limit' must be a positive integer.", reason="invalid_input")
        return min(limit, MAX_LIST_LIMIT)

    def validate_text(self, value: str, label: str, *, allow_empty: bool = False) -> str:
        if not isinstance(value, str):
            raise PolicyViolationError(f"Parameter '{label}' must be a string.", reason="invalid_input")
        if not allow_empty and not value.strip():
            raise PolicyViolationError(f"Parameter '{label}' must not be empty.", reason="invalid_input")
        if len(value.encode("utf-8")) > self.max_body_bytes:
            raise PolicyViolationError(
                f"Parameter '{label}' exceeds maximum allowed size ({self.max_body_bytes} bytes).",
                reason="payload_too_large",
            )
        return value

    def validate_branch_ref(self, ref: str, label: str) -> str:
        if not isinstance(ref, str) or not ref.strip():
            raise PolicyViolationError(f"Parameter '{label}' must be a non-empty branch ref.", reason="invalid_input")
        cleaned = ref.strip()
        if len(cleaned) > 255 or _BRANCH_FORBIDDEN_RE.search(cleaned):
            raise PolicyViolationError(f"Invalid branch ref for '{label}': {ref!r}.", reason="invalid_input")
        return cleaned

    def summary(self) -> dict[str, Any]:
        """Non-sensitive policy summary safe for startup logs or diagnostics."""
        return {
            "allowed_read_repos": sorted(self.effective_read_repos),
            "allowed_write_repos": sorted(self.effective_write_repos),
            "denied_write_repos": sorted(self.denied_write_repos),
            "allow_pr_approve": self.allow_pr_approve,
            "force_draft_pr": self.force_draft_pr,
            "max_diff_bytes": self.max_diff_bytes,
            "caller_policy_enabled": bool(self.caller_rules),
        }
