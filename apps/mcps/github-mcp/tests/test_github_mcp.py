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

"""Comprehensive offline unit tests for the governed GitHub MCP server."""

from __future__ import annotations

import base64
import inspect
import json
import logging
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from starlette.testclient import TestClient

_APP_DIR = Path(__file__).resolve().parents[1]
_REPO_ROOT = Path(__file__).resolve().parents[4]
if str(_APP_DIR) not in sys.path:
    sys.path.insert(0, str(_APP_DIR))

import github_client  # noqa: E402
import policy as policy_mod  # noqa: E402
from github_client import (  # noqa: E402
    GitHubClient,
    GitHubTokenProvider,
    HttpResponse,
    sanitize_secrets,
)
from policy import (  # noqa: E402
    ALL_TOOLS,
    FORBIDDEN_TOOL_NAMES,
    GitHubPolicy,
    PolicyViolationError,
    parse_caller_tool_policy,
)

import otel_setup  # noqa: E402
from caller_guard import Allowlist, CallerGuard  # noqa: E402

# Patch telemetry initialization before importing main to avoid GCP API calls during unit tests.
with patch("otel_setup.init_telemetry", return_value=MagicMock()):
    import main  # noqa: E402

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _stripped_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"Bearer {header}.{payload}.SIGNATURE_REMOVED_BY_GOOGLE"


def _ephemeral_rsa_keypair() -> tuple[str, Any]:
    """Generate an ephemeral RSA keypair in memory (never committed as a PEM literal)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return pem, key.public_key()


def _fake_installation_token(suffix: str = "1") -> str:
    return "gh" + "s_" + (f"install{suffix}" * 6)


def _fake_static_token() -> str:
    return "gh" + "p_" + ("staticsecret" * 4)


class RecordingTransport:
    """Deterministic in-memory HTTP transport for GitHub REST API tests."""

    def __init__(self, handler: Callable[[str, str, Mapping[str, str], bytes | None], HttpResponse]) -> None:
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout: float,
    ) -> HttpResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
            }
        )
        return self._handler(method, url, headers, body)


def _json_response(payload: Any, status_code: int = 200) -> HttpResponse:
    return HttpResponse(
        status_code=status_code,
        headers={"content-type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )


def _default_handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
    if method == "GET" and url.endswith("/repos/google/esmeralda/issues/42"):
        return _json_response(
            {
                "number": 42,
                "title": "Add governed GitHub MCP server",
                "state": "open",
                "body": "Eliminate raw GitHub tokens from agent sandboxes.",
                "user": {"login": "octocat"},
                "labels": [{"name": "security"}, {"name": "mcp"}],
                "assignees": [{"login": "builder-bot"}],
                "comments": 3,
                "html_url": "https://github.com/google/esmeralda/issues/42",
                "created_at": "2026-12-01T10:00:00Z",
                "updated_at": "2026-12-02T12:00:00Z",
            }
        )
    if method == "GET" and "/repos/google/esmeralda/issues?" in url:
        return _json_response(
            [
                {
                    "number": 42,
                    "title": "Real issue",
                    "state": "open",
                    "user": {"login": "octocat"},
                    "labels": [{"name": "security"}],
                    "comments": 1,
                    "html_url": "https://github.com/google/esmeralda/issues/42",
                    "updated_at": "2026-12-02T12:00:00Z",
                },
                {
                    "number": 43,
                    "title": "Pull request returned by issues endpoint",
                    "state": "open",
                    "pull_request": {"url": "https://api.github.com/repos/google/esmeralda/pulls/43"},
                    "user": {"login": "dev"},
                    "labels": [],
                    "comments": 0,
                    "html_url": "https://github.com/google/esmeralda/pull/43",
                    "updated_at": "2026-12-02T13:00:00Z",
                },
            ]
        )
    if method == "GET" and url.endswith("/repos/example-org/esmeralda-fork/pulls/7"):
        if headers.get("Accept") == "application/vnd.github.v3.diff":
            diff_text = "diff --git a/a.py b/a.py\n" + ("+line of code\n" * 400)
            return HttpResponse(status_code=200, headers={"content-type": "text/plain"}, body=diff_text.encode("utf-8"))
        return _json_response(
            {
                "number": 7,
                "title": "feat: add governed github mcp",
                "state": "open",
                "draft": True,
                "merged": False,
                "body": "Implements issue #42",
                "user": {"login": "esmeralda-builder"},
                "head": {
                    "ref": "scion/builder-42",
                    "sha": "deadbeef1234567890",
                    "repo": {"full_name": "example-org/esmeralda-fork"},
                },
                "base": {
                    "ref": "main",
                    "sha": "cafebabe0987654321",
                    "repo": {"full_name": "example-org/esmeralda-fork"},
                },
                "mergeable_state": "clean",
                "additions": 120,
                "deletions": 5,
                "changed_files": 4,
                "commits": 2,
                "html_url": "https://github.com/example-org/esmeralda-fork/pull/7",
                "created_at": "2026-12-02T10:00:00Z",
                "updated_at": "2026-12-02T11:00:00Z",
            }
        )
    if method == "GET" and "/repos/example-org/esmeralda-fork/pulls?" in url:
        return _json_response(
            [
                {
                    "number": 7,
                    "title": "feat: add governed github mcp",
                    "state": "open",
                    "draft": True,
                    "user": {"login": "esmeralda-builder"},
                    "head": {"ref": "scion/builder-42"},
                    "base": {"ref": "main"},
                    "html_url": "https://github.com/example-org/esmeralda-fork/pull/7",
                    "updated_at": "2026-12-02T11:00:00Z",
                }
            ]
        )
    if method == "GET" and url.endswith("/repos/example-org/esmeralda-fork/commits/deadbeef1234567890/check-runs"):
        return _json_response(
            {
                "total_count": 2,
                "check_runs": [
                    {
                        "name": "pytest",
                        "status": "completed",
                        "conclusion": "success",
                        "html_url": "https://github.com/example-org/esmeralda-fork/runs/101",
                        "started_at": "2026-12-02T11:01:00Z",
                        "completed_at": "2026-12-02T11:02:00Z",
                    },
                    {
                        "name": "guards",
                        "status": "completed",
                        "conclusion": "success",
                        "html_url": "https://github.com/example-org/esmeralda-fork/runs/102",
                        "started_at": "2026-12-02T11:01:00Z",
                        "completed_at": "2026-12-02T11:01:40Z",
                    },
                ],
            }
        )
    if method == "GET" and url.endswith("/repos/example-org/esmeralda-fork/commits/deadbeef1234567890/status"):
        return _json_response(
            {
                "state": "success",
                "statuses": [
                    {
                        "context": "ci/terraform",
                        "state": "success",
                        "description": "Terraform validate passed",
                        "target_url": "https://github.com/example-org/esmeralda-fork/checks",
                    }
                ],
            }
        )
    if method == "POST" and url.endswith("/repos/example-org/esmeralda-fork/issues/7/comments"):
        payload = json.loads((body or b"{}").decode("utf-8"))
        return _json_response(
            {
                "id": 9001,
                "body": payload["body"],
                "user": {"login": "esmeralda-app[bot]"},
                "html_url": "https://github.com/example-org/esmeralda-fork/issues/7#issuecomment-9001",
                "created_at": "2026-12-02T12:00:00Z",
            },
            status_code=201,
        )
    if method == "POST" and url.endswith("/repos/example-org/esmeralda-fork/pulls/7/reviews"):
        payload = json.loads((body or b"{}").decode("utf-8"))
        return _json_response(
            {
                "id": 9002,
                "state": "COMMENTED" if payload["event"] == "COMMENT" else "CHANGES_REQUESTED",
                "user": {"login": "esmeralda-app[bot]"},
                "html_url": "https://github.com/example-org/esmeralda-fork/pull/7#pullrequestreview-9002",
                "submitted_at": "2026-12-02T12:05:00Z",
            },
            status_code=200,
        )
    if method == "POST" and url.endswith("/repos/example-org/esmeralda-fork/pulls"):
        payload = json.loads((body or b"{}").decode("utf-8"))
        return _json_response(
            {
                "number": 8,
                "title": payload["title"],
                "state": "open",
                "draft": payload["draft"],
                "head": {"ref": payload["head"]},
                "base": {"ref": payload["base"]},
                "html_url": "https://github.com/example-org/esmeralda-fork/pull/8",
                "created_at": "2026-12-02T12:10:00Z",
            },
            status_code=201,
        )
    return _json_response({"message": f"Unexpected request: {method} {url}"}, status_code=404)


@pytest.fixture
def configured_server():
    """Configure main with deterministic mock transport and typical upstream-read / fork-write policy."""
    transport = RecordingTransport(_default_handler)
    token = _fake_static_token()
    provider = GitHubTokenProvider(static_token=token, transport=transport)
    client = GitHubClient(provider, transport=transport)
    pol = GitHubPolicy(
        allowed_read_repos=frozenset({"google/esmeralda"}),
        allowed_write_repos=frozenset({"example-org/esmeralda-fork"}),
        denied_write_repos=frozenset({"google/esmeralda"}),
        allow_pr_approve=False,
        max_diff_bytes=1024,
    )
    prev_policy, prev_client = main.get_policy(), main.get_client()
    main.configure(policy=pol, client=client)
    try:
        yield transport, pol, client, token
    finally:
        main.configure(policy=prev_policy, client=prev_client)


# ---------------------------------------------------------------------------
# 1. All 9 governed tools (happy paths + diff truncation)
# ---------------------------------------------------------------------------


def test_all_six_read_tools_and_diff_truncation(configured_server):
    transport, _, _, _ = configured_server

    issue = main._github_get_issue("google", "esmeralda", 42)
    assert issue["status"] == "success"
    assert issue["issue"]["number"] == 42
    assert issue["issue"]["labels"] == ["security", "mcp"]

    issues = main._github_list_issues("google", "esmeralda", state="open", labels="security", limit=10)
    assert issues["status"] == "success"
    # Pull requests returned by GitHub's /issues endpoint must be filtered out.
    assert issues["total_returned"] == 1
    assert issues["issues"][0]["number"] == 42

    pr = main._github_get_pr("example-org", "esmeralda-fork", 7)
    assert pr["status"] == "success"
    assert pr["pull_request"]["head"]["sha"] == "deadbeef1234567890"
    assert pr["pull_request"]["draft"] is True

    prs = main._github_list_prs("example-org", "esmeralda-fork", state="open", limit=20)
    assert prs["status"] == "success"
    assert prs["total_returned"] == 1
    assert prs["pull_requests"][0]["number"] == 7

    diff = main._github_get_pr_diff("example-org", "esmeralda-fork", 7)
    assert diff["status"] == "success"
    assert diff["truncated"] is True
    assert diff["max_bytes"] == 1024
    assert diff["returned_bytes"] <= 1024
    assert diff["total_bytes"] > 1024

    checks = main._github_get_pr_checks("example-org", "esmeralda-fork", 7)
    assert checks["status"] == "success"
    assert checks["combined_status"] == "success"
    assert checks["total_check_runs"] == 2
    assert [r["name"] for r in checks["check_runs"]] == ["pytest", "guards"]
    assert checks["commit_statuses"][0]["context"] == "ci/terraform"
    assert len(transport.calls) >= 7


def test_all_three_write_tools_on_allowed_fork(configured_server):
    transport, _, _, _ = configured_server

    comment = main._github_comment_issue("example-org", "esmeralda-fork", 7, "Tests pass offline.")
    assert comment["status"] == "success"
    assert comment["comment"]["id"] == 9001

    review_comment = main._github_create_pr_review(
        "example-org", "esmeralda-fork", 7, "Looks clean.", event="COMMENT"
    )
    assert review_comment["status"] == "success"
    assert review_comment["review"]["state"] == "COMMENTED"

    review_changes = main._github_create_pr_review(
        "example-org", "esmeralda-fork", 7, "Please add a unit test.", event="REQUEST_CHANGES"
    )
    assert review_changes["status"] == "success"
    assert review_changes["review"]["state"] == "CHANGES_REQUESTED"

    pr = main._github_create_pr(
        "example-org",
        "esmeralda-fork",
        title="feat: add governed github mcp",
        body="Links google/esmeralda#42",
        head="scion/builder-42",
        base="main",
        draft=True,
    )
    assert pr["status"] == "success"
    assert pr["pull_request"]["number"] == 8
    assert pr["pull_request"]["draft"] is True
    assert len(transport.calls) == 4


# ---------------------------------------------------------------------------
# 2. Hard server-side security enforcement (fail-closed, upstream refusal, APPROVE ban)
# ---------------------------------------------------------------------------


def test_fail_closed_when_allowlists_empty():
    transport = RecordingTransport(_default_handler)
    provider = GitHubTokenProvider(static_token=_fake_static_token(), transport=transport)
    client = GitHubClient(provider, transport=transport)
    prev_policy, prev_client = main.get_policy(), main.get_client()
    main.configure(policy=GitHubPolicy.from_env({}), client=client)
    try:
        read_res = main._github_get_issue("google", "esmeralda", 42)
        assert read_res["status"] == "denied"
        assert read_res["reason"] == "read_repo_not_allowed"

        comment_res = main._github_comment_issue("example-org", "esmeralda-fork", 7, "hi")
        assert comment_res["status"] == "denied"
        assert comment_res["reason"] == "write_repo_not_allowed"

        review_res = main._github_create_pr_review("example-org", "esmeralda-fork", 7, "hi")
        assert review_res["status"] == "denied"
        assert review_res["reason"] == "write_repo_not_allowed"

        pr_res = main._github_create_pr("example-org", "esmeralda-fork", "t", "b", "feat/x")
        assert pr_res["status"] == "denied"
        assert pr_res["reason"] == "write_repo_not_allowed"

        # Zero HTTP calls must be made when policy denies.
        assert transport.calls == []
    finally:
        main.configure(policy=prev_policy, client=prev_client)


def test_upstream_writes_are_hard_refused(configured_server):
    transport, _, _, _ = configured_server

    # Upstream repo is readable...
    assert main._github_get_issue("google", "esmeralda", 42)["status"] == "success"
    initial_calls = len(transport.calls)

    # ...but every write tool targeting upstream must be refused before any network call.
    comment_res = main._github_comment_issue("google", "esmeralda", 42, "Should not post upstream")
    assert comment_res["status"] == "denied"
    assert comment_res["reason"] == "write_repo_denied"

    review_res = main._github_create_pr_review("google", "esmeralda", 10, "Should not review upstream")
    assert review_res["status"] == "denied"
    assert review_res["reason"] == "write_repo_denied"

    pr_res = main._github_create_pr("google", "esmeralda", "Upstream PR", "Body", "fork:branch", "main", True)
    assert pr_res["status"] == "denied"
    assert pr_res["reason"] == "write_repo_denied"

    # Unlisted third-party repo is also refused for both reads and writes.
    other_read = main._github_get_issue("other-org", "secret-repo", 1)
    assert other_read["status"] == "denied"
    assert other_read["reason"] == "read_repo_not_allowed"

    assert len(transport.calls) == initial_calls


def test_denied_write_repos_overrides_allowed_write_repos():
    pol = GitHubPolicy.from_env(
        {
            "ALLOWED_WRITE_REPOS": "google/esmeralda,example-org/esmeralda-fork",
            "DENIED_WRITE_REPOS": "google/esmeralda",
        }
    )
    assert "google/esmeralda" not in pol.effective_write_repos
    assert pol.effective_write_repos == frozenset({"example-org/esmeralda-fork"})
    with pytest.raises(PolicyViolationError) as exc:
        pol.authorize_write("github_create_pr", "google", "esmeralda")
    assert exc.value.reason == "write_repo_denied"


def test_pr_approve_forbidden_by_default(configured_server):
    transport, _, _, _ = configured_server

    for event in ("APPROVE", "approve", "Approve"):
        res = main._github_create_pr_review("example-org", "esmeralda-fork", 7, "LGTM", event=event)
        assert res["status"] == "denied"
        assert res["reason"] == "pr_approve_forbidden"

    bad_event = main._github_create_pr_review("example-org", "esmeralda-fork", 7, "bad", event="MERGE")
    assert bad_event["status"] == "denied"
    assert bad_event["reason"] == "invalid_review_event"
    assert transport.calls == []


def test_force_draft_pr_refuses_non_draft():
    pol = GitHubPolicy(
        allowed_write_repos=frozenset({"example-org/esmeralda-fork"}),
        force_draft_pr=True,
    )
    assert pol.validate_pr_draft(True) is True
    with pytest.raises(PolicyViolationError) as exc:
        pol.validate_pr_draft(False)
    assert exc.value.reason == "draft_pr_required"


@pytest.mark.parametrize("bad_list", ["*", "google/*", "*/esmeralda", "not-a-repo"])
def test_wildcards_and_malformed_allowlists_rejected_at_startup(bad_list):
    with pytest.raises(ValueError):
        GitHubPolicy.from_env({"ALLOWED_READ_REPOS": bad_list})
    with pytest.raises(ValueError):
        GitHubPolicy.from_env({"ALLOWED_WRITE_REPOS": bad_list})


@pytest.mark.parametrize(
    ("owner", "repo"),
    [
        ("../google", "esmeralda"),
        ("google", "esmeralda?foo=bar"),
        ("google", "esmeralda/../../admin"),
        ("", "esmeralda"),
        ("google", ""),
    ],
)
def test_slug_traversal_and_injection_rejected(configured_server, owner, repo):
    res = main._github_get_issue(owner, repo, 1)
    assert res["status"] == "denied"
    assert res["reason"] == "invalid_input"


def test_per_caller_tool_policy_narrows_access(configured_server):
    _, _, client, _ = configured_server
    caller_policy = parse_caller_tool_policy(
        json.dumps(
            {
                "esmeralda-reviewer": {
                    "allowed_tools": [
                        "github_get_pr",
                        "github_get_pr_diff",
                        "github_get_pr_checks",
                        "github_create_pr_review",
                    ],
                    "allowed_write_repos": ["example-org/esmeralda-fork"],
                },
                "esmeralda-security-reviewer": {
                    "allowed_tools": ["github_get_pr", "github_get_pr_diff", "github_get_pr_checks"],
                    "allowed_write_repos": [],
                },
            }
        )
    )
    pol = GitHubPolicy(
        allowed_read_repos=frozenset({"google/esmeralda"}),
        allowed_write_repos=frozenset({"example-org/esmeralda-fork"}),
        caller_rules=caller_policy,
    )
    main.configure(policy=pol, client=client)

    allowlist = Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "callers": [
                {
                    "principal": "fa-ec-rev-dev@example-factory.iam.gserviceaccount.com",
                    "caller": "esmeralda-reviewer",
                    "team": "esmeralda-contributors",
                    "cost_centers": ["cc-ec"],
                },
                {
                    "principal": "fa-ec-secrev-dev@example-factory.iam.gserviceaccount.com",
                    "caller": "esmeralda-security-reviewer",
                    "team": "esmeralda-contributors",
                    "cost_centers": ["cc-ec"],
                },
            ],
        }
    )
    guarded = CallerGuard(main.app.app, allowlist)

    with TestClient(guarded) as http:
        rev_headers = {
            **MCP_HEADERS,
            "Authorization": _stripped_jwt("fa-ec-rev-dev@example-factory.iam.gserviceaccount.com"),
        }
        # Reviewer CAN post a COMMENT review...
        ok = http.post(
            "/mcp",
            headers=rev_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "github_create_pr_review",
                    "arguments": {
                        "owner": "example-org",
                        "repo": "esmeralda-fork",
                        "pr_number": 7,
                        "body": "Review summary",
                        "event": "COMMENT",
                    },
                },
            },
        )
        assert ok.status_code == 200
        assert json.loads(ok.json()["result"]["content"][0]["text"])["status"] == "success"

        # ...but reviewer CANNOT open PRs!
        denied = http.post(
            "/mcp",
            headers=rev_headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "github_create_pr",
                    "arguments": {
                        "owner": "example-org",
                        "repo": "esmeralda-fork",
                        "title": "Unauthorized PR",
                        "body": "nope",
                        "head": "feat/nope",
                    },
                },
            },
        )
        assert denied.status_code == 200
        payload = json.loads(denied.json()["result"]["content"][0]["text"])
        assert payload["status"] == "denied"
        assert payload["reason"] == "caller_tool_denied"

        # Security reviewer can read PR diff, cannot comment.
        sec_headers = {
            **MCP_HEADERS,
            "Authorization": _stripped_jwt("fa-ec-secrev-dev@example-factory.iam.gserviceaccount.com"),
        }
        sec_denied = http.post(
            "/mcp",
            headers=sec_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "github_comment_issue",
                    "arguments": {
                        "owner": "example-org",
                        "repo": "esmeralda-fork",
                        "issue_number": 7,
                        "body": "Blocked",
                    },
                },
            },
        )
        assert json.loads(sec_denied.json()["result"]["content"][0]["text"])["reason"] == "caller_tool_denied"


# ---------------------------------------------------------------------------
# 3. GitHub App RS256 JWT minting, token caching, proactive refresh & 401 retry
# ---------------------------------------------------------------------------


def test_github_app_jwt_minting_caching_refresh_and_401_retry():
    private_pem, public_key = _ephemeral_rsa_keypair()
    now = [1_800_000_000.0]
    mint_count = [0]
    issue_calls = [0]
    first_token = _fake_installation_token("1")
    second_token = _fake_installation_token("2")
    third_token = _fake_installation_token("3")
    tokens = [first_token, second_token, third_token]

    def handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        if method == "POST" and url.endswith("/app/installations/98765/access_tokens"):
            auth = headers.get("Authorization", "")
            assert auth.startswith("Bearer ")
            decoded = jwt.decode(
                auth[7:],
                public_key,
                algorithms=["RS256"],
                options={"verify_exp": False, "verify_iat": False},
            )
            assert decoded["iss"] == "123456"
            assert decoded["exp"] - decoded["iat"] == 600
            idx = mint_count[0]
            mint_count[0] += 1
            exp_ts = now[0] + 3600.0
            from datetime import datetime, timezone

            exp_iso = datetime.fromtimestamp(exp_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return _json_response({"token": tokens[idx], "expires_at": exp_iso}, status_code=201)

        if method == "GET" and url.endswith("/repos/google/esmeralda/issues/1"):
            issue_calls[0] += 1
            # Simulate revoked token on the 4th API call to prove single-retry refresh works.
            if issue_calls[0] == 4 and headers.get("Authorization") == f"Bearer {second_token}":
                return _json_response({"message": "Bad credentials"}, status_code=401)
            return _json_response({"number": 1, "title": "Cached token test", "state": "open"})

        return _json_response({"message": "not found"}, status_code=404)

    transport = RecordingTransport(handler)
    provider = GitHubTokenProvider(
        app_id="123456",
        installation_id="98765",
        private_key_pem=private_pem,
        scoped_repositories=["esmeralda-fork"],
        refresh_margin_seconds=300.0,
        transport=transport,
        clock=lambda: now[0],
    )
    assert provider.auth_mode == "github_app"
    client = GitHubClient(provider, transport=transport)

    # First call mints token #1.
    assert client.get_issue("google", "esmeralda", 1)["number"] == 1
    assert mint_count[0] == 1
    # Verify installation token request carried repository scoping.
    mint_body = json.loads(transport.calls[0]["body"].decode("utf-8"))
    assert mint_body == {"repositories": ["esmeralda-fork"]}

    # Second call 10 minutes later reuses cached token #1 (no second mint!).
    now[0] += 600.0
    assert client.get_issue("google", "esmeralda", 1)["number"] == 1
    assert mint_count[0] == 1

    # Advance within the 300s refresh window -> proactively mints token #2.
    now[0] += 2800.0
    assert client.get_issue("google", "esmeralda", 1)["number"] == 1
    assert mint_count[0] == 2

    # 4th API call gets HTTP 401 with token #2 -> invalidates cache, mints token #3, retries once and succeeds!
    assert client.get_issue("google", "esmeralda", 1)["number"] == 1
    assert mint_count[0] == 3
    assert transport.calls[-1]["headers"]["Authorization"] == f"Bearer {third_token}"


def test_public_readonly_mode_refuses_writes():
    transport = RecordingTransport(_default_handler)
    provider = GitHubTokenProvider(transport=transport)
    assert provider.auth_mode == "public_readonly"
    client = GitHubClient(provider, transport=transport)
    pol = GitHubPolicy(
        allowed_read_repos=frozenset({"google/esmeralda"}),
        allowed_write_repos=frozenset({"example-org/esmeralda-fork"}),
    )
    prev_policy, prev_client = main.get_policy(), main.get_client()
    main.configure(policy=pol, client=client)
    try:
        assert main._github_get_issue("google", "esmeralda", 42)["status"] == "success"
        # Authorization header must be absent in public_readonly mode.
        assert "Authorization" not in transport.calls[-1]["headers"]

        write_res = main._github_comment_issue("example-org", "esmeralda-fork", 7, "Cannot write unauthenticated")
        assert write_res["status"] == "error"
        assert write_res["reason"] == "auth_error"
    finally:
        main.configure(policy=prev_policy, client=prev_client)


# ---------------------------------------------------------------------------
# 4. Zero token leakage in errors, repr, /health, and audit logs
# ---------------------------------------------------------------------------


def test_zero_token_leakage_in_errors_logs_health_and_repr(caplog):
    secret_token = _fake_static_token()
    private_pem, _ = _ephemeral_rsa_keypair()

    def leaky_handler(method: str, url: str, headers: Mapping[str, str], body: bytes | None) -> HttpResponse:
        # Simulate an upstream error that echoes back sensitive material.
        return _json_response(
            {"message": f"Upstream rejected Authorization: Bearer {secret_token}"},
            status_code=500,
        )

    transport = RecordingTransport(leaky_handler)
    provider = GitHubTokenProvider(static_token=secret_token, transport=transport)
    client = GitHubClient(provider, transport=transport)
    pol = GitHubPolicy(allowed_read_repos=frozenset({"google/esmeralda"}))

    assert secret_token not in repr(provider)
    assert secret_token not in repr(client)
    assert secret_token not in sanitize_secrets(f"token={secret_token} pem={private_pem}", (secret_token, private_pem))
    assert "PRIVATE KEY" not in sanitize_secrets(private_pem)

    prev_policy, prev_client = main.get_policy(), main.get_client()
    main.configure(policy=pol, client=client)
    try:
        with caplog.at_level(logging.INFO, logger="esmeralda.github_mcp.audit"):
            res = main._github_get_issue("google", "esmeralda", 42)
        assert res["status"] == "error"
        assert res["status_code"] == 500
        assert secret_token not in json.dumps(res)
        for rec in caplog.records:
            assert secret_token not in rec.getMessage()

        with TestClient(main.app) as http:
            h = http.get("/health")
            assert h.status_code == 200
            assert secret_token not in h.text
            assert h.json()["status"] == "ok"
            assert h.json()["auth_mode"] == "static_token"
    finally:
        main.configure(policy=prev_policy, client=prev_client)


# ---------------------------------------------------------------------------
# 5. HTTP /mcp tool list, forbidden tool absence, tools.json parity, CallerGuard & headers
# ---------------------------------------------------------------------------


def test_mcp_exposes_exact_nine_tools_and_forbids_destructive_tools(configured_server):
    with TestClient(main.app) as http:
        resp = http.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert resp.status_code == 200
        exposed = {tool["name"] for tool in resp.json()["result"]["tools"]}
        assert exposed == set(ALL_TOOLS)
        assert exposed.isdisjoint(FORBIDDEN_TOOL_NAMES)


def test_tools_json_matches_registered_tools_and_signatures():
    spec = json.loads((_APP_DIR / "tools.json").read_text(encoding="utf-8"))
    by_name = {t["name"]: t for t in spec["tools"]}
    assert set(by_name) == set(ALL_TOOLS)
    assert set(by_name).isdisjoint(FORBIDDEN_TOOL_NAMES)

    impls = {
        "github_get_issue": main._github_get_issue,
        "github_list_issues": main._github_list_issues,
        "github_get_pr": main._github_get_pr,
        "github_list_prs": main._github_list_prs,
        "github_get_pr_diff": main._github_get_pr_diff,
        "github_get_pr_checks": main._github_get_pr_checks,
        "github_comment_issue": main._github_comment_issue,
        "github_create_pr_review": main._github_create_pr_review,
        "github_create_pr": main._github_create_pr,
    }
    for name, fn in impls.items():
        assert set(by_name[name]["inputSchema"]["properties"]) == set(inspect.signature(fn).parameters), name


def test_vendored_caller_guard_is_byte_identical_and_enforced(configured_server):
    canonical = _REPO_ROOT / "packages/esmeralda/src/esmeralda/attribution.py"
    vendored = _APP_DIR / "caller_guard.py"
    assert vendored.read_bytes() == canonical.read_bytes()
    assert isinstance(main.app, CallerGuard)

    allowlist = Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "callers": [
                {
                    "principal": "fa-ec-bld-dev@example-factory.iam.gserviceaccount.com",
                    "caller": "esmeralda-builder",
                    "team": "esmeralda-contributors",
                    "cost_centers": ["cc-ec"],
                }
            ],
        }
    )
    guarded = CallerGuard(main.app.app, allowlist)
    with TestClient(guarded) as http:
        assert http.get("/health").status_code == 200
        assert http.post("/mcp", headers=MCP_HEADERS, json={}).status_code == 401
        denied = http.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": _stripped_jwt("unknown@example.iam.gserviceaccount.com")},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert denied.status_code == 403
        allowed = http.post(
            "/mcp",
            headers={
                **MCP_HEADERS,
                "Authorization": _stripped_jwt("fa-ec-bld-dev@example-factory.iam.gserviceaccount.com"),
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert allowed.status_code == 200
        assert allowed.headers.get("x-esmeralda-billed-team") == "esmeralda-contributors"


def test_observability_headers_logged_but_never_forwarded_to_github(configured_server, caplog):
    transport, _, _, _ = configured_server
    traceparent = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    with caplog.at_level(logging.INFO, logger="esmeralda.github_mcp.audit"):
        with TestClient(main.app) as http:
            resp = http.post(
                "/mcp",
                headers={
                    **MCP_HEADERS,
                    "X-Esmeralda-Run": "run-abc-123",
                    "X-Esmeralda-Root-Run": "root-xyz-001",
                    "X-Esmeralda-Agent": "esmeralda-builder",
                    "X-Esmeralda-Issue": "42",
                    "traceparent": traceparent,
                },
                json={
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "github_get_issue",
                        "arguments": {"owner": "google", "repo": "esmeralda", "issue_number": 42},
                    },
                },
            )
            assert resp.status_code == 200

    # Internal headers must NEVER be sent to api.github.com.
    gh_headers = {k.lower() for k in transport.calls[-1]["headers"]}
    assert not any(h.startswith("x-esmeralda-") for h in gh_headers)
    assert "traceparent" not in gh_headers

    # Audit log must capture them cleanly.
    records = [json.loads(r.getMessage()) for r in caplog.records if r.name == "esmeralda.github_mcp.audit"]
    assert records
    ctx = records[-1]["context"]
    assert ctx["run_id"] == "run-abc-123"
    assert ctx["root_run"] == "root-xyz-001"
    assert ctx["agent"] == "esmeralda-builder"
    assert ctx["issue"] == "42"
    assert ctx["traceparent"] == traceparent


# ---------------------------------------------------------------------------
# 6. OTLP export target contract (otel_setup._exporter_kwargs)
# ---------------------------------------------------------------------------


def _no_google_credentials():
    raise AssertionError("a collector endpoint must not mint Google credentials")


@pytest.mark.parametrize("value", [None, "", "  "])
def test_exporter_without_endpoint_uses_google_telemetry_api(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    else:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", value)
    creds = object()
    monkeypatch.setattr(otel_setup, "_get_channel_credentials", lambda: creds)
    assert otel_setup._exporter_kwargs() == {"endpoint": "telemetry.googleapis.com:443", "credentials": creds}


def test_exporter_uses_plaintext_and_tls_collector_endpoints(monkeypatch):
    monkeypatch.setattr(otel_setup, "_get_channel_credentials", _no_google_credentials)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector.example:4317")
    assert otel_setup._exporter_kwargs() == {"endpoint": "http://otel-collector.example:4317", "insecure": True}

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel-collector.example:4317")
    assert otel_setup._exporter_kwargs() == {"endpoint": "https://otel-collector.example:4317", "insecure": False}

    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    kwargs = otel_setup._exporter_kwargs()
    OTLPSpanExporter(**kwargs).shutdown()
    OTLPMetricExporter(**kwargs).shutdown()


def test_validate_api_base_url_rejects_non_https_remote():
    assert github_client.validate_api_base_url("https://api.github.com/") == "https://api.github.com"
    assert github_client.validate_api_base_url("http://127.0.0.1:8999") == "http://127.0.0.1:8999"
    with pytest.raises(ValueError):
        github_client.validate_api_base_url("http://api.github.com")
    with pytest.raises(ValueError):
        github_client.validate_api_base_url("file:///etc/passwd")
    assert policy_mod.ALL_TOOLS == policy_mod.READ_TOOLS | policy_mod.WRITE_TOOLS
