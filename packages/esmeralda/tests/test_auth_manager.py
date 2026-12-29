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

"""Unit tests for Agent Identity Auth Manager (3LO/2LO delegation), MCP claims guard, and --user-token."""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import httpx
import pytest

from esmeralda import auth, auth_manager, cli, context, mcp
from esmeralda import query as q
from esmeralda.config import AgentConfig
from esmeralda.report import Report


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    auth.clear_cache()
    for var in (
        "AGENT_AUTH_PROVIDER",
        "AGENT_AUTH_MANAGER_URL",
        "AGENT_SPIFFE_ID",
        "AGENT_WORKLOAD_CERT_PATH",
        "MCP_ENFORCE_USER_AUTH",
        "AUTHZ_MOCK_USER",
        "MCP_ALLOWED_USER_DOMAINS",
        "ESMERALDA_USER_TOKEN",
        "USER_AUTH_ID",
        "SERVICE_ACCOUNT_EMAIL",
        "ESMERALDA_USER_CREDENTIAL_TARGETS",
        "USER_CREDENTIAL_HEADER",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENT_NAME", "order_ops_specialist")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-project")
    yield
    auth.clear_cache()


# ---------------------------------------------------------------------------
# 1. Agent Identity Auth Manager & Three-Identity Delegation
# ---------------------------------------------------------------------------


def test_delegated_context_and_spiffe_id(monkeypatch, tmp_path):
    assert auth_manager.spiffe_id() is None

    spiffe_uri = (
        "principal://agents.global.org-123456789.system.id.goog/"
        "resources/aiplatform/projects/111222333/locations/us-central1/reasoningEngines/999"
    )
    monkeypatch.setenv("AGENT_SPIFFE_ID", spiffe_uri)
    assert auth_manager.spiffe_id() == spiffe_uri

    ctx = SimpleNamespace(
        session=SimpleNamespace(id="sess-42", user_id="support.agent@example.com", state={}),
    )
    delegated = auth_manager.delegated_context(
        ctx,
        auth_provider="projects/p/locations/global/authProviders/dms-oauth",
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    assert delegated.is_delegated is True
    assert delegated.user_identity == "support.agent@example.com"
    assert delegated.agent_spiffe_id == spiffe_uri
    assert delegated.auth_provider == "projects/p/locations/global/authProviders/dms-oauth"
    assert delegated.scopes == ("https://www.googleapis.com/auth/drive.readonly",)
    assert delegated.to_dict()["user_identity"] == "support.agent@example.com"

    # Workload X.509 certificate fallback when AGENT_SPIFFE_ID is not set
    monkeypatch.delenv("AGENT_SPIFFE_ID")
    cert_file = tmp_path / "certificates.pem"
    cert_file.write_text(f"Subject Alternative Name: URI:{spiffe_uri}\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_WORKLOAD_CERT_PATH", str(cert_file))
    assert auth_manager.spiffe_id() == spiffe_uri


def test_resolve_user_token_prefers_auth_manager_over_invocation_token(monkeypatch):
    monkeypatch.setattr(auth_manager, "acquire_token", lambda *a, **kw: "brokered-3lo-token")
    ctx = SimpleNamespace(state={"temp:user_auth_token": "raw-ge-token"})
    token = auth_manager.resolve_user_token(ctx, auth_provider="projects/p/locations/global/authProviders/dms")
    assert token == "brokered-3lo-token"
    # Without Auth Manager configured, the invocation's own token is used.
    assert auth_manager.resolve_user_token(ctx) == "raw-ge-token"


def test_resolve_user_token_fails_closed_when_auth_manager_fails(monkeypatch):
    def broken(*a, **kw):
        raise RuntimeError("Auth Manager down")

    monkeypatch.setattr(auth_manager, "acquire_token", broken)
    ctx = SimpleNamespace(state={"temp:user_auth_token": "raw-ge-token"})
    with pytest.raises(RuntimeError):
        auth_manager.resolve_user_token(ctx, auth_provider="projects/p/locations/global/authProviders/dms")


def test_resolve_user_token_acquires_3lo_token_from_auth_manager(monkeypatch):
    spiffe_uri = (
        "principal://agents.global.org-123456789.system.id.goog/"
        "resources/aiplatform/projects/111222333/locations/us-central1/reasoningEngines/999"
    )
    monkeypatch.setenv("AGENT_SPIFFE_ID", spiffe_uri)
    monkeypatch.setattr(auth_manager, "_runtime_access_token", lambda: "agent-runtime-access-token")

    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"accessToken": "brokered-3lo-user-token", "expiresIn": "3600s"})

    monkeypatch.setattr(
        auth_manager,
        "http_client",
        lambda **kw: httpx.Client(transport=httpx.MockTransport(handler), **kw),
    )

    ctx = SimpleNamespace(
        session=SimpleNamespace(id="sess-100", user_id="camila.rocha@example.com", state={}),
    )
    provider = "projects/test-gov/locations/global/authProviders/knowledge-base-3lo"
    token = auth_manager.resolve_user_token(
        ctx,
        auth_provider=provider,
        scopes=["dms.read"],
    )

    assert token == "brokered-3lo-user-token"
    assert captured["url"] == f"https://agentidentitycredentials.googleapis.com/v1alpha/{provider}:acquireToken"
    assert captured["headers"]["authorization"] == "Bearer agent-runtime-access-token"
    assert captured["headers"]["x-agent-spiffe-id"] == spiffe_uri
    assert captured["body"] == {
        "userId": "camila.rocha@example.com",
        "sessionId": "sess-100",
        "scopes": ["dms.read"],
        "agentSpiffeId": spiffe_uri,
    }


def test_mcp_headers_for_attaches_delegated_user_token_and_spiffe_id(monkeypatch):
    spiffe_uri = (
        "principal://agents.global.org-123456789.system.id.goog/"
        "resources/aiplatform/projects/111222333/locations/us-central1/reasoningEngines/999"
    )
    monkeypatch.setenv("AGENT_SPIFFE_ID", spiffe_uri)
    monkeypatch.setattr(auth, "id_token", lambda audience: f"id-token-for-{audience}")
    monkeypatch.setattr(auth_manager, "_runtime_access_token", lambda: "runtime-tok")
    monkeypatch.setattr(
        auth_manager,
        "http_client",
        lambda **kw: httpx.Client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"accessToken": "3lo-delegated-tok"})),
            **kw,
        ),
    )

    ctx = SimpleNamespace(user_id="analyst@example.com", state={})
    monkeypatch.setenv("ESMERALDA_USER_CREDENTIAL_TARGETS", '{"knowledge-base.esmeralda.internal": "X-Dms-User"}')
    headers = mcp.headers_for(
        "https://knowledge-base.esmeralda.internal/mcp",
        ctx,
        auth_provider="projects/p/locations/global/authProviders/dms-3lo",
    )

    assert headers["Authorization"] == "Bearer id-token-for-https://knowledge-base.esmeralda.internal"
    assert headers["X-Dms-User"] == "3lo-delegated-tok"
    assert headers["X-Agent-Spiffe-Id"] == spiffe_uri
    assert headers["X-API-Key"] == "order_ops_specialist"

    # A host that isn't listed gets nothing, and Auth Manager isn't even called for it.
    monkeypatch.setattr(auth_manager, "acquire_token", lambda *a, **kw: pytest.fail("Auth Manager called"))
    other = mcp.headers_for(
        "https://notifications.esmeralda.internal/mcp",
        ctx,
        auth_provider="projects/p/locations/global/authProviders/dms-3lo",
    )
    assert "3lo-delegated-tok" not in other.values() and "X-Dms-User" not in other


# ---------------------------------------------------------------------------
# 2. Zero-Latency MCP End-User & Agent Delegation Guard (esmeralda.mcp_authz)
# ---------------------------------------------------------------------------


# Cryptographic MCP validation and real tools/call regressions live in test_mcp_authz.py.


# ---------------------------------------------------------------------------
# 3. esmeralda query --user-token / $ESMERALDA_USER_TOKEN propagation
# ---------------------------------------------------------------------------


def test_query_forwards_user_token_to_adk_state_delta(monkeypatch, tmp_path):
    (tmp_path / "agent.yaml").write_text("name: x\nframework: google-adk\n")
    received: dict = {}

    async def server(request: httpx.Request) -> httpx.Response:
        received["body"] = json.loads(request.content)
        line = json.dumps({"author": "root", "content": {"parts": [{"text": "ok"}]}})
        return httpx.Response(200, text=f"{line}\n")

    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(server), **kw))
    r = Report(stream=io.StringIO(), color=False)
    asyncio.run(
        q.run(
            AgentConfig.load(tmp_path),
            q.Query(
                "verify income",
                caller=context.CallerContext("p", "a"),
                user_token="end-user-oauth-tok",
            ),
            r,
            url="http://localhost:8080",
        )
    )

    assert received["body"]["input"]["state_delta"] == {
        "temp:caller_context": {"project_id": "p", "agent_name": "a"},
        "temp:user_auth_token": "end-user-oauth-tok",
    }


def test_query_forwards_user_token_to_a2a_metadata():
    request = q.Query(
        "verify income",
        caller=context.CallerContext("p", "a"),
        user_token="a2a-end-user-tok",
    )
    assert request.request_metadata() == {
        "caller_context": {"project_id": "p", "agent_name": "a"},
        "user_auth_token": "a2a-end-user-tok",
    }


def test_cli_query_user_token_flag_and_env_var(monkeypatch, tmp_path):
    (tmp_path / "agent.yaml").write_text("name: x\nframework: google-adk\n")
    seen_queries: list[q.Query] = []

    async def fake_run(config, query, report, *, url=None, engine=None):
        seen_queries.append(query)
        report.adk_event({"author": "root", "content": {"parts": [{"text": "done"}]}})

    monkeypatch.setattr(q, "run", fake_run)

    # 1. Explicit --user-token CLI flag
    rc = cli.main(["query", "--agent-dir", str(tmp_path), "--user-token", "cli-flag-token", "hello"])
    assert rc == 0
    assert seen_queries[-1].user_token == "cli-flag-token"

    # 2. Fallback to $ESMERALDA_USER_TOKEN environment variable
    monkeypatch.setenv("ESMERALDA_USER_TOKEN", "env-var-token")
    rc = cli.main(["query", "--agent-dir", str(tmp_path), "hello"])
    assert rc == 0
    assert seen_queries[-1].user_token == "env-var-token"
