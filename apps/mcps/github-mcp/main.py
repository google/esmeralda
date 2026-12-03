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

"""Enterprise Governed GitHub MCP server for Esmeralda.

Sits behind Esmeralda's internal HTTPS entry point and Envoy MCP Gateway (``CallerGuard`` +
SPIFFE / Agent Identity + Model Armor). Mints and caches short-lived GitHub App installation
tokens server-side so agent sandboxes never hold raw GitHub API tokens.

Exposes only 9 governed tools (6 read, 3 bounded write) and enforces repository allowlists,
PR approval bans, diff size caps, and optional per-caller tool policies server-side.
Destructive GitHub operations (merge PR, delete branch, push files, create release, update
branch protection) are intentionally omitted from the tool surface.
"""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import time
from collections.abc import Callable
from typing import Any

from fastmcp import FastMCP
from github_client import GitHubAPIError, GitHubAuthError, GitHubClient, sanitize_secrets
from policy import GitHubPolicy, PolicyViolationError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from caller_guard import CallerGuard
from caller_guard import current as current_caller
from otel_setup import init_telemetry, trace_tool

tracer = init_telemetry()

audit_logger = logging.getLogger("esmeralda.github_mcp.audit")
if audit_logger.level == logging.NOTSET:
    audit_logger.setLevel(logging.INFO)
if not audit_logger.handlers and not logging.getLogger().handlers:
    _handler = logging.StreamHandler(sys.stdout)
    _handler.setFormatter(logging.Formatter("%(message)s"))
    audit_logger.addHandler(_handler)
    audit_logger.propagate = False

# Safe Esmeralda observability and W3C trace propagation headers captured into audit logs.
# Never forwarded to api.github.com; identity headers (Authorization) are never read here.
OBSERVABILITY_HEADERS: dict[str, str] = {
    "x-esmeralda-billed-team": "billed_team",
    "x-esmeralda-cost-center": "cost_center",
    "x-esmeralda-scion-project": "scion_project",
    "x-esmeralda-origin": "origin",
    "x-esmeralda-initiated-by": "initiated_by",
    "x-esmeralda-root-run": "root_run",
    "x-esmeralda-run": "run_id",
    "x-esmeralda-parent-run": "parent_run",
    "x-esmeralda-agent": "agent",
    "x-esmeralda-issue": "issue",
    "traceparent": "traceparent",
}
_MAX_HEADER_VALUE_LEN = 256

_request_context: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "esmeralda_github_mcp_request_context",
    default={},
)


def current_request_context() -> dict[str, str]:
    """Return the captured ``X-Esmeralda-*`` / ``traceparent`` headers for the active request."""
    return dict(_request_context.get())


class _ObservabilityContextMiddleware:
    """ASGI middleware capturing safe Esmeralda run/trace headers for structured audit logs."""

    def __init__(self, app: Callable[..., Any]) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        captured: dict[str, str] = {}
        for raw_key, raw_val in scope.get("headers", ()):
            key = raw_key.decode("latin-1").lower()
            field_name = OBSERVABILITY_HEADERS.get(key)
            if field_name:
                val = raw_val.decode("latin-1").strip()
                if val:
                    captured[field_name] = val[:_MAX_HEADER_VALUE_LEN]
        token = _request_context.set(captured)
        try:
            await self.app(scope, receive, send)
        finally:
            _request_context.reset(token)


# ---------------------------------------------------------------------------
# Runtime policy & GitHub client holders (reconfigurable for testing)
# ---------------------------------------------------------------------------

_policy: GitHubPolicy = GitHubPolicy.from_env()
_client: GitHubClient = GitHubClient.from_env()


def configure(*, policy: GitHubPolicy | None = None, client: GitHubClient | None = None) -> None:
    """Replace active policy and/or GitHub client (used by tests and custom embedding)."""
    global _policy, _client
    if policy is not None:
        _policy = policy
    if client is not None:
        _client = client


def get_policy() -> GitHubPolicy:
    return _policy


def get_client() -> GitHubClient:
    return _client


def _caller_identity() -> tuple[str | None, str | None, str | None]:
    decision = current_caller()
    if decision is None:
        return None, None, None
    return decision.caller, decision.principal, decision.team


def _emit_audit(
    *,
    tool: str,
    repo: str,
    decision: str,
    reason: str,
    duration_ms: float,
    status_code: int | None = None,
) -> None:
    caller, principal, team = _caller_identity()
    ctx = current_request_context()
    record: dict[str, Any] = {
        "severity": "INFO" if decision == "allow" else "WARNING",
        "event": "esmeralda.github_mcp.audit",
        "tool": tool,
        "repo": repo,
        "decision": decision,
        "reason": reason,
        "caller": caller,
        "team": team,
        "principal": principal,
        "duration_ms": round(duration_ms, 2),
        "auth_mode": _client.token_provider.auth_mode,
    }
    if status_code is not None:
        record["status_code"] = status_code
    if ctx:
        record["context"] = ctx
    line = sanitize_secrets(json.dumps(record), _client.token_provider.known_secrets())
    if decision == "allow":
        audit_logger.info(line)
    else:
        audit_logger.warning(line)


def _execute_governed(
    tool_name: str,
    owner: str,
    repo: str,
    *,
    write: bool,
    fn: Callable[[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Run policy authorization, telemetry, structured audit logging, and secret scrubbing."""
    start = time.monotonic()
    caller, principal, _ = _caller_identity()
    repo_label = f"{str(owner).strip()}/{str(repo).strip()}"

    with trace_tool(tracer, tool_name):
        try:
            if write:
                clean_owner, clean_repo, canonical_repo = _policy.authorize_write(
                    tool_name, owner, repo, caller=caller, principal=principal
                )
            else:
                clean_owner, clean_repo, canonical_repo = _policy.authorize_read(
                    tool_name, owner, repo, caller=caller, principal=principal
                )
            repo_label = canonical_repo
            result = fn(clean_owner, clean_repo)
            _emit_audit(
                tool=tool_name,
                repo=canonical_repo,
                decision="allow",
                reason="ok",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            return {"status": "success", "repository": canonical_repo, **result}
        except PolicyViolationError as exc:
            safe_error = sanitize_secrets(str(exc), _client.token_provider.known_secrets())
            _emit_audit(
                tool=tool_name,
                repo=repo_label,
                decision="deny",
                reason=exc.reason,
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            return {"status": "denied", "reason": exc.reason, "error": safe_error}
        except GitHubAuthError as exc:
            safe_error = sanitize_secrets(str(exc), _client.token_provider.known_secrets())
            _emit_audit(
                tool=tool_name,
                repo=repo_label,
                decision="error",
                reason="auth_error",
                duration_ms=(time.monotonic() - start) * 1000.0,
            )
            return {"status": "error", "reason": "auth_error", "error": safe_error}
        except GitHubAPIError as exc:
            safe_error = sanitize_secrets(str(exc), _client.token_provider.known_secrets())
            _emit_audit(
                tool=tool_name,
                repo=repo_label,
                decision="error",
                reason="github_api_error",
                duration_ms=(time.monotonic() - start) * 1000.0,
                status_code=exc.status_code,
            )
            return {
                "status": "error",
                "reason": "github_api_error",
                "status_code": exc.status_code,
                "error": safe_error,
            }


# ---------------------------------------------------------------------------
# Internal tool implementation helpers
# ---------------------------------------------------------------------------


def _github_get_issue(owner: str, repo: str, issue_number: int) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        num = _policy.validate_positive_int(issue_number, "issue_number")
        return {"issue": _client.get_issue(clean_owner, clean_repo, num)}

    return _execute_governed("github_get_issue", owner, repo, write=False, fn=_run)


def _github_list_issues(
    owner: str,
    repo: str,
    state: str = "open",
    labels: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        clean_state = _policy.validate_state(state)
        clean_limit = _policy.validate_limit(limit)
        clean_labels: str | None = None
        if labels is not None:
            if not isinstance(labels, str):
                raise PolicyViolationError(
                    "Parameter 'labels' must be a comma-separated string.",
                    reason="invalid_input",
                )
            clean_labels = labels.strip() or None
        return _client.list_issues(
            clean_owner,
            clean_repo,
            state=clean_state,
            labels=clean_labels,
            limit=clean_limit,
        )

    return _execute_governed("github_list_issues", owner, repo, write=False, fn=_run)


def _github_get_pr(owner: str, repo: str, pr_number: int) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        num = _policy.validate_positive_int(pr_number, "pr_number")
        return {"pull_request": _client.get_pr(clean_owner, clean_repo, num)}

    return _execute_governed("github_get_pr", owner, repo, write=False, fn=_run)


def _github_list_prs(owner: str, repo: str, state: str = "open", limit: int = 30) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        clean_state = _policy.validate_state(state)
        clean_limit = _policy.validate_limit(limit)
        return _client.list_prs(clean_owner, clean_repo, state=clean_state, limit=clean_limit)

    return _execute_governed("github_list_prs", owner, repo, write=False, fn=_run)


def _github_get_pr_diff(owner: str, repo: str, pr_number: int) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        num = _policy.validate_positive_int(pr_number, "pr_number")
        return _client.get_pr_diff(clean_owner, clean_repo, num, max_bytes=_policy.max_diff_bytes)

    return _execute_governed("github_get_pr_diff", owner, repo, write=False, fn=_run)


def _github_get_pr_checks(owner: str, repo: str, pr_number: int) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        num = _policy.validate_positive_int(pr_number, "pr_number")
        return _client.get_pr_checks(clean_owner, clean_repo, num)

    return _execute_governed("github_get_pr_checks", owner, repo, write=False, fn=_run)


def _github_comment_issue(owner: str, repo: str, issue_number: int, body: str) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        num = _policy.validate_positive_int(issue_number, "issue_number")
        clean_body = _policy.validate_text(body, "body")
        return {"comment": _client.comment_issue(clean_owner, clean_repo, num, clean_body)}

    return _execute_governed("github_comment_issue", owner, repo, write=True, fn=_run)


def _github_create_pr_review(
    owner: str,
    repo: str,
    pr_number: int,
    body: str,
    event: str = "COMMENT",
) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        num = _policy.validate_positive_int(pr_number, "pr_number")
        clean_event = _policy.validate_review_event(event)
        clean_body = _policy.validate_text(body, "body")
        return {"review": _client.create_pr_review(clean_owner, clean_repo, num, clean_body, event=clean_event)}

    return _execute_governed("github_create_pr_review", owner, repo, write=True, fn=_run)


def _github_create_pr(
    owner: str,
    repo: str,
    title: str,
    body: str,
    head: str,
    base: str = "main",
    draft: bool = True,
) -> dict[str, Any]:
    def _run(clean_owner: str, clean_repo: str) -> dict[str, Any]:
        clean_title = _policy.validate_text(title, "title")
        clean_body = _policy.validate_text(body, "body", allow_empty=True)
        clean_head = _policy.validate_branch_ref(head, "head")
        clean_base = _policy.validate_branch_ref(base, "base")
        clean_draft = _policy.validate_pr_draft(draft)
        return {
            "pull_request": _client.create_pr(
                clean_owner,
                clean_repo,
                title=clean_title,
                body=clean_body,
                head=clean_head,
                base=clean_base,
                draft=clean_draft,
            )
        }

    return _execute_governed("github_create_pr", owner, repo, write=True, fn=_run)


# ---------------------------------------------------------------------------
# FastMCP server (9 governed tools only — destructive tools intentionally absent)
# ---------------------------------------------------------------------------

mcp = FastMCP(name="github-mcp")


@mcp.tool()
def github_get_issue(owner: str, repo: str, issue_number: int) -> dict[str, Any]:
    """Fetch details for a single GitHub issue in an allowlisted repository.

    Args:
        owner: Repository owner or organization (e.g. 'google').
        repo: Repository name (e.g. 'esmeralda').
        issue_number: Positive integer issue number.
    """
    return _github_get_issue(owner, repo, issue_number)


@mcp.tool()
def github_list_issues(
    owner: str,
    repo: str,
    state: str = "open",
    labels: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """List issues (excluding pull requests) in an allowlisted GitHub repository.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        state: Issue state filter: 'open', 'closed', or 'all'.
        labels: Optional comma-separated label names to filter by.
        limit: Maximum number of issues to return (1..100, default 30).
    """
    return _github_list_issues(owner, repo, state=state, labels=labels, limit=limit)


@mcp.tool()
def github_get_pr(owner: str, repo: str, pr_number: int) -> dict[str, Any]:
    """Fetch metadata for a single pull request in an allowlisted repository.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        pr_number: Positive integer pull request number.
    """
    return _github_get_pr(owner, repo, pr_number)


@mcp.tool()
def github_list_prs(owner: str, repo: str, state: str = "open", limit: int = 30) -> dict[str, Any]:
    """List pull requests in an allowlisted GitHub repository.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        state: Pull request state filter: 'open', 'closed', or 'all'.
        limit: Maximum number of pull requests to return (1..100, default 30).
    """
    return _github_list_prs(owner, repo, state=state, limit=limit)


@mcp.tool()
def github_get_pr_diff(owner: str, repo: str, pr_number: int) -> dict[str, Any]:
    """Fetch a size-bounded unified diff for a pull request in an allowlisted repository.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        pr_number: Positive integer pull request number.
    """
    return _github_get_pr_diff(owner, repo, pr_number)


@mcp.tool()
def github_get_pr_checks(owner: str, repo: str, pr_number: int) -> dict[str, Any]:
    """Fetch CI check runs and commit statuses for a pull request's head commit.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        pr_number: Positive integer pull request number.
    """
    return _github_get_pr_checks(owner, repo, pr_number)


@mcp.tool()
def github_comment_issue(owner: str, repo: str, issue_number: int, body: str) -> dict[str, Any]:
    """Post a comment on an issue or pull request in an allowlisted write repository.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        issue_number: Positive integer issue or pull request number.
        body: Non-empty Markdown comment body.
    """
    return _github_comment_issue(owner, repo, issue_number, body)


@mcp.tool()
def github_create_pr_review(
    owner: str,
    repo: str,
    pr_number: int,
    body: str,
    event: str = "COMMENT",
) -> dict[str, Any]:
    """Submit a pull request review in an allowlisted write repository.

    By default, 'APPROVE' is forbidden server-side (ALLOW_PR_APPROVE=false); only 'COMMENT'
    and 'REQUEST_CHANGES' are permitted.

    Args:
        owner: Repository owner or organization.
        repo: Repository name.
        pr_number: Positive integer pull request number.
        body: Non-empty Markdown review summary.
        event: Review action ('COMMENT' or 'REQUEST_CHANGES').
    """
    return _github_create_pr_review(owner, repo, pr_number, body, event=event)


@mcp.tool()
def github_create_pr(
    owner: str,
    repo: str,
    title: str,
    body: str,
    head: str,
    base: str = "main",
    draft: bool = True,
) -> dict[str, Any]:
    """Open a pull request in a strictly allowlisted write repository (e.g. a fork).

    Args:
        owner: Target repository owner or organization (must be in ALLOWED_WRITE_REPOS).
        repo: Target repository name.
        title: Pull request title.
        body: Pull request description (Markdown).
        head: Source branch name (or 'owner:branch').
        base: Target base branch (default 'main').
        draft: Open as a draft pull request (default True).
    """
    return _github_create_pr(owner, repo, title, body, head, base=base, draft=draft)


# ---------------------------------------------------------------------------
# Starlette app with health endpoint + FastMCP mount + Observability + CallerGuard
# ---------------------------------------------------------------------------


async def health(request):
    return JSONResponse(
        {
            "status": "ok",
            "service": "github-mcp",
            "auth_mode": _client.token_provider.auth_mode,
        }
    )


_mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True, host_origin_protection=False)

_starlette = Starlette(
    routes=[
        Route("/health", health),
        Mount("/", app=_mcp_app),
    ],
    lifespan=_mcp_app.lifespan,
)

# Outermost middleware is CallerGuard so unverified/unmapped callers are rejected before
# touching request context or MCP handlers; inner middleware captures X-Esmeralda-* / traceparent.
app = CallerGuard(_ObservabilityContextMiddleware(_starlette))
