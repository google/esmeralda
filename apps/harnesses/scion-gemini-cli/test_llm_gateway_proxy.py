"""Unit tests for the Scion Gemini CLI localhost LLM gateway proxy."""

from __future__ import annotations

import base64
import dataclasses
import http.client
import http.server
import importlib.util
import json
import pathlib
import re
import sys
import threading

import pytest

_MODULE_PATH = pathlib.Path(__file__).resolve().parent / "llm_gateway_proxy.py"
_SPEC = importlib.util.spec_from_file_location("llm_gateway_proxy", _MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
proxy = importlib.util.module_from_spec(_SPEC)
sys.modules["llm_gateway_proxy"] = proxy
_SPEC.loader.exec_module(proxy)


def _make_jwt(exp: int) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps({"aud": "https://gw.example", "exp": exp}).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.signature"


class _MockUpstreamServer:
    """In-process mock upstream HTTP server for proxy integration tests."""

    def __init__(self, handler_fn):
        self.received: list[dict] = []
        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _handle(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                server_ref.received.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                )
                handler_fn(self)

            do_GET = _handle
            do_POST = _handle

        self.httpd = proxy.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2)


class _RunningProxy:
    def __init__(self, config: proxy.ProxyConfig, token_provider: proxy.TokenProvider | None = None):
        self.server = proxy.create_server(config, token_provider=token_provider)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)


def test_rewrite_path_prefixes_and_preserves_query():
    got = proxy.rewrite_path(
        "/v1beta1/projects/p1/locations/global/publishers/google/models/gemini:streamGenerateContent?alt=sse",
        base_path="/llm",
    )
    assert got == "/llm/v1beta1/projects/p1/locations/global/publishers/google/models/gemini:streamGenerateContent?alt=sse"


def test_rewrite_path_is_idempotent_when_prefix_present():
    got = proxy.rewrite_path(
        "/llm/v1/projects/p1/locations/us-central1/publishers/google/models/gemini:generateContent?foo=1&alt=sse",
        base_path="/llm",
    )
    assert got == "/llm/v1/projects/p1/locations/us-central1/publishers/google/models/gemini:generateContent?foo=1&alt=sse"


def test_rewrite_path_fills_default_project_and_location():
    got = proxy.rewrite_path(
        "/v1beta1/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
        base_path="/llm",
        default_project="demo-proj",
        default_location="us-central1",
    )
    assert (
        got
        == "/llm/v1beta1/projects/demo-proj/locations/us-central1/publishers/google/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
    )


def test_rewrite_path_leaves_unscoped_path_when_no_default_project():
    got = proxy.rewrite_path("/v1/models/gemini:generateContent", base_path="/llm", default_project="")
    assert got == "/llm/v1/models/gemini:generateContent"


def test_config_from_env_parses_all_fields():
    cfg = proxy.ProxyConfig.from_env(
        {
            "ESMERALDA_LLM_GATEWAY_URL": "https://gw.example.internal:8443/custom/",
            "ESMERALDA_LLM_GATEWAY_AUDIENCE": "https://aud.example.internal",
            "ESMERALDA_CA_CERT_PATH": "/tmp/custom-ca.pem",
            "ESMERALDA_PROXY_PORT": "9999",
            "GOOGLE_CLOUD_PROJECT": "demo-project",
            "GOOGLE_CLOUD_LOCATION": "us-east1",
        }
    )
    assert cfg.upstream_scheme == "https"
    assert cfg.upstream_host == "gw.example.internal"
    assert cfg.upstream_port == 8443
    assert cfg.upstream_base_path == "/custom"
    assert cfg.effective_audience == "https://aud.example.internal"
    assert cfg.ca_cert_path == "/tmp/custom-ca.pem"
    assert cfg.listen_port == 9999
    assert cfg.default_project == "demo-project"
    assert cfg.default_location == "us-east1"


def test_token_provider_caches_and_refreshes_before_jwt_expiry():
    now = [1000.0]
    calls = []

    def fake_fetcher(audience: str, impersonate_sa: str) -> str:
        calls.append((audience, impersonate_sa))
        exp = int(now[0]) + 3600
        return _make_jwt(exp)

    cfg = proxy.ProxyConfig(
        gateway_url="https://apigee.esmeralda.internal/llm",
        refresh_margin_secs=300.0,
    )
    provider = proxy.TokenProvider(cfg, fetcher=fake_fetcher, clock=lambda: now[0])

    tok1 = provider.get_token()
    assert len(calls) == 1
    assert calls[0] == ("https://apigee.esmeralda.internal", "")

    # Still well before refresh margin (1000 + 3600 - 300 = 4300)
    now[0] = 4299.0
    assert provider.get_token() == tok1
    assert len(calls) == 1

    # At refresh margin -> refreshes
    now[0] = 4300.0
    tok2 = provider.get_token()
    assert tok2 != tok1
    assert len(calls) == 2


def test_token_provider_non_jwt_uses_ttl_and_static_bypasses_fetcher():
    now = [500.0]
    calls = 0

    def fake_fetcher(audience: str, impersonate_sa: str) -> str:
        nonlocal calls
        calls += 1
        return f"opaque-token-{calls}"

    cfg = proxy.ProxyConfig(token_ttl_secs=60.0)
    provider = proxy.TokenProvider(cfg, fetcher=fake_fetcher, clock=lambda: now[0])

    assert provider.get_token() == "opaque-token-1"
    now[0] = 559.0
    assert provider.get_token() == "opaque-token-1"
    now[0] = 560.0
    assert provider.get_token() == "opaque-token-2"

    static_cfg = proxy.ProxyConfig(static_id_token="local-dev-token")
    static_provider = proxy.TokenProvider(static_cfg, fetcher=fake_fetcher)
    assert static_provider.get_token() == "local-dev-token"
    assert calls == 2


def test_proxy_streams_sse_unbuffered_and_swaps_auth():
    gate = threading.Event()

    def upstream_sse(handler: http.server.BaseHTTPRequestHandler):
        handler.send_response(200, "OK")
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()

        chunk1 = b'data: {"chunk": 1}\n\n'
        handler.wfile.write(f"{len(chunk1):x}\r\n".encode("ascii") + chunk1 + b"\r\n")
        handler.wfile.flush()

        # Hold chunk 2 until the client proves it already received chunk 1 unbuffered.
        gate.wait(timeout=5.0)
        chunk2 = b'data: {"chunk": 2}\n\n'
        handler.wfile.write(f"{len(chunk2):x}\r\n".encode("ascii") + chunk2 + b"\r\n")
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()

    with _MockUpstreamServer(upstream_sse) as upstream:
        cfg = proxy.ProxyConfig(
            gateway_url=f"http://127.0.0.1:{upstream.port}/llm",
            listen_port=0,
            static_id_token="oidc-id-token-xyz",
        )
        with _RunningProxy(cfg) as running:
            conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
            conn.request(
                "POST",
                "/v1beta1/projects/p/locations/global/publishers/google/models/gemini:streamGenerateContent?alt=sse",
                body=b'{"contents":[]}',
                headers={
                    "Authorization": "Bearer incoming-oauth-token",
                    "Content-Type": "application/json",
                },
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert "text/event-stream" in resp.getheader("Content-Type", "")

            first_data = resp.read1(4096)
            assert b'data: {"chunk": 1}\n\n' in first_data
            gate.set()
            rest = resp.read()
            assert b'data: {"chunk": 2}\n\n' in rest
            conn.close()

        assert len(upstream.received) == 1
        req = upstream.received[0]
        assert (
            req["path"]
            == "/llm/v1beta1/projects/p/locations/global/publishers/google/models/gemini:streamGenerateContent?alt=sse"
        )
        assert req["headers"]["authorization"] == "Bearer oidc-id-token-xyz"
        assert req["body"] == b'{"contents":[]}'


def test_proxy_converts_json_array_to_sse_when_alt_sse_requested():
    payload = json.dumps([{"candidates": [{"text": "hello"}]}, {"candidates": [{"text": "world"}]}]).encode("utf-8")

    def upstream_json(handler: http.server.BaseHTTPRequestHandler):
        handler.send_response(200, "OK")
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    with _MockUpstreamServer(upstream_json) as upstream:
        cfg = proxy.ProxyConfig(
            gateway_url=f"http://127.0.0.1:{upstream.port}/llm",
            listen_port=0,
            static_id_token="oidc-token",
        )
        with _RunningProxy(cfg) as running:
            conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
            conn.request(
                "POST",
                "/v1beta1/projects/p/locations/global/publishers/google/models/gemini:streamGenerateContent?alt=sse",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            conn.close()

            assert resp.status == 200
            assert "text/event-stream" in resp.getheader("Content-Type", "")
            frames = [line for line in body.strip().split("\n\n") if line]
            assert len(frames) == 2
            assert json.loads(frames[0].removeprefix("data: ")) == {"candidates": [{"text": "hello"}]}
            assert json.loads(frames[1].removeprefix("data: ")) == {"candidates": [{"text": "world"}]}


def test_proxy_healthz_and_token_error_handling():
    def failing_fetcher(audience: str, impersonate_sa: str) -> str:
        raise RuntimeError("metadata unavailable")

    cfg = proxy.ProxyConfig(gateway_url="http://127.0.0.1:1/llm", listen_port=0)
    provider = proxy.TokenProvider(cfg, fetcher=failing_fetcher)
    with _RunningProxy(cfg, token_provider=provider) as running:
        conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
        conn.request("GET", "/_healthz")
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.read() == b"ok\n"
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
        conn.request("POST", "/v1/projects/p/locations/global/publishers/google/models/gemini:generateContent", body=b"{}")
        resp = conn.getresponse()
        assert resp.status == 502
        assert b"metadata unavailable" in resp.read()
        conn.close()


# ---------------------------------------------------------------------------
# Run origin and trace (agent factory chargeback)
# ---------------------------------------------------------------------------

AGENT_ID = "0b6f3c1e-2d4a-4c1b-9f6e-7a8b9c0d1e2f"
LAUNCH_ID = "launch-7f3a"
PROJECT_ID = "5c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f"

ROOT_ENV = {
    "SCION_AGENT_ID": AGENT_ID,
    "SCION_LAUNCH_ID": LAUNCH_ID,
    "SCION_PROJECT_ID": PROJECT_ID,
    "SCION_CREATOR": "camila.rocha@example.com",
    "ESMERALDA_BILLED_TEAM": "esmeralda-contributors",
    "ESMERALDA_BILLED_COST_CENTER": "cc-esmeralda-contributors",
    "ESMERALDA_AGENT": "esmeralda-builder",
    "ESMERALDA_ISSUE": "150",
    "ESMERALDA_ORIGIN": "cli",
}

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-01$")


def _ok_json(handler: http.server.BaseHTTPRequestHandler) -> None:
    handler.send_response(200, "OK")
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", "2")
    handler.end_headers()
    handler.wfile.write(b"{}")


def _post_through_proxy(cfg_env: dict[str, str], headers: dict[str, str], calls: int = 1) -> list[dict]:
    with _MockUpstreamServer(_ok_json) as upstream:
        cfg = proxy.ProxyConfig.from_env(
            {**cfg_env, "ESMERALDA_LLM_GATEWAY_URL": f"http://127.0.0.1:{upstream.port}/llm", "ESMERALDA_PROXY_PORT": "0"}
        )
        cfg = dataclasses.replace(cfg, static_id_token="oidc-token")
        with _RunningProxy(cfg) as running:
            for _ in range(calls):
                conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
                conn.request(
                    "POST",
                    "/v1/projects/p/locations/global/publishers/google/models/gemini:generateContent",
                    body=b"{}",
                    headers={"Content-Type": "application/json", **headers},
                )
                assert conn.getresponse().status == 200
                conn.close()
        return upstream.received


def test_config_reads_the_run_context():
    cfg = proxy.ProxyConfig.from_env(ROOT_ENV)
    assert cfg.run_context.root_run == AGENT_ID
    assert cfg.run_context.run == LAUNCH_ID
    assert cfg.run_context.billed_team == "esmeralda-contributors"
    assert cfg.run_context.cost_center == "cc-esmeralda-contributors"
    assert cfg.run_context.origin == "cli"


def test_model_calls_carry_the_run_headers_and_the_run_trace():
    received = _post_through_proxy(
        ROOT_ENV,
        {
            # The agent can't add or override run origin headers, or move its calls to another trace.
            "X-Esmeralda-Billed-Team": "someone-else",
            "X-Esmeralda-Parent-Run": "forged",
            "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
            "tracestate": "vendor=x",
        },
        calls=2,
    )
    first, second = (r["headers"] for r in received)
    for headers in (first, second):
        assert headers["x-esmeralda-billed-team"] == "esmeralda-contributors"
        assert headers["x-esmeralda-cost-center"] == "cc-esmeralda-contributors"
        assert headers["x-esmeralda-scion-project"] == PROJECT_ID
        assert headers["x-esmeralda-origin"] == "cli"
        assert headers["x-esmeralda-initiated-by"] == "camila.rocha@example.com"
        assert headers["x-esmeralda-root-run"] == AGENT_ID
        assert headers["x-esmeralda-run"] == LAUNCH_ID
        assert headers["x-esmeralda-agent"] == "esmeralda-builder"
        assert headers["x-esmeralda-issue"] == "150"
        assert "x-esmeralda-parent-run" not in headers
        assert "tracestate" not in headers
        assert headers["authorization"] == "Bearer oidc-token"
    m1, m2 = _TRACEPARENT_RE.fullmatch(first["traceparent"]), _TRACEPARENT_RE.fullmatch(second["traceparent"])
    assert m1 and m2
    # One trace per run (what the gateways record as trace_id), a new parent span per call.
    assert m1[1] == m2[1] == proxy.RunContext.from_env(ROOT_ENV).trace_id
    assert m1[2] != m2[2]


def test_outside_a_scion_run_no_run_headers_and_the_callers_trace_passes_through():
    caller = "00-" + "c" * 32 + "-" + "d" * 16 + "-01"
    (req,) = _post_through_proxy({}, {"traceparent": caller, "X-Esmeralda-Run": "forged"})
    assert req["headers"]["traceparent"] == caller
    assert not [name for name in req["headers"] if name.startswith("x-esmeralda-")]


def test_model_and_tool_calls_of_a_run_share_one_trace_and_the_same_headers():
    """The MCP proxy (tool calls) holds the same run origin block: same headers, same trace id."""
    mcp_path = pathlib.Path(__file__).resolve().parents[3] / "integrations/scion/mcp/mcp_oidc_proxy.py"
    spec = importlib.util.spec_from_file_location("mcp_oidc_proxy_for_parity", mcp_path)
    assert spec is not None and spec.loader is not None
    mcp = importlib.util.module_from_spec(spec)
    sys.modules["mcp_oidc_proxy_for_parity"] = mcp
    spec.loader.exec_module(mcp)
    llm_ctx, mcp_ctx = proxy.RunContext.from_env(ROOT_ENV), mcp.RunContext.from_env(ROOT_ENV)
    assert llm_ctx.headers() == mcp_ctx.headers()
    assert llm_ctx.trace_id == mcp_ctx.trace_id is not None
    assert llm_ctx.child_context() == mcp_ctx.child_context()


def test_print_child_config_starts_a_child_in_the_same_run_tree(monkeypatch, capsys):
    for key, value in ROOT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(proxy.sys, "argv", ["llm_gateway_proxy.py", "--print-child-config"])
    proxy.main()
    config = json.loads(capsys.readouterr().out)
    assert list(config) == ["env"] and list(config["env"]) == [proxy.ROOT_CONTEXT_ENV]
    child = proxy.RunContext.from_env(
        {
            "SCION_AGENT_ID": "child-agent-1",
            "SCION_LAUNCH_ID": "child-launch-1",
            "SCION_CREATOR": "lead-150",  # Scion names the parent agent: the root's initiator wins
            "ESMERALDA_AGENT": "esmeralda-reviewer",
            **config["env"],
        }
    )
    assert child.root_run == AGENT_ID and child.parent_run == AGENT_ID and child.run == "child-launch-1"
    assert (child.billed_team, child.origin, child.initiated_by, child.issue) == (
        "esmeralda-contributors",
        "cli",
        "camila.rocha@example.com",
        "150",
    )
    assert child.agent == "esmeralda-reviewer"
    assert child.trace_id not in (None, proxy.RunContext.from_env(ROOT_ENV).trace_id)


def test_print_child_context(monkeypatch, capsys):
    for key, value in ROOT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(proxy.sys, "argv", ["llm_gateway_proxy.py", "--print-child-context"])
    proxy.main()
    inherited = proxy.decode_root_context(capsys.readouterr().out.strip())
    assert inherited["root_run"] == AGENT_ID and inherited["parent_run"] == AGENT_ID


# ---------------------------------------------------------------------------
# ID token modes: metadata (default) vs agent-identity (GKE SPIFFE unbound)
# ---------------------------------------------------------------------------


def _make_jwt_claims(claims: dict) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.signature"


def _org_spiffe_jwt(exp: int, *, org: str = "1234567890", sa: str = "fa-ec-bld-dev", extra: dict | None = None) -> str:
    td = f"agents.global.org-{org}.system.id.goog"
    claims = {
        "iss": f"https://sts.googleapis.com/v1/organizations/{org}/locations/global/workloadIdentityPools/{td}",
        "sub": f"spiffe://{td}/resources/container/projects/999999/locations/us-central1/clusters/gke-scion-factory/ns/scion-agents/sa/{sa}",
        "aud": "https://apigee.esmeralda.internal",
        "exp": exp,
    }
    if extra:
        claims.update(extra)
    return _make_jwt_claims(claims)


def _proj_spiffe_jwt(exp: int, *, proj: str = "999999", sa: str = "fa-ec-bld-dev") -> str:
    td = f"agents.global.proj-{proj}.system.id.goog"
    return _make_jwt_claims(
        {
            "iss": f"https://sts.googleapis.com/v1/projects/{proj}/locations/global/workloadIdentityPools/{td}",
            "sub": f"spiffe://{td}/resources/container/projects/{proj}/locations/us-central1/clusters/gke-scion-factory/ns/scion-agents/sa/{sa}",
            "aud": "https://apigee.esmeralda.internal",
            "exp": exp,
        }
    )


def test_config_id_token_mode_defaults_to_metadata_and_validates():
    default_cfg = proxy.ProxyConfig.from_env({})
    assert default_cfg.id_token_mode == "metadata"
    assert default_cfg.metadata_base_url == ""

    ai_cfg = proxy.ProxyConfig.from_env(
        {
            "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
            "GCE_METADATA_HOST": "127.0.0.1:8088",
        }
    )
    assert ai_cfg.id_token_mode == "agent-identity"
    assert ai_cfg.metadata_base_url == "http://127.0.0.1:8088/computeMetadata/v1/instance/service-accounts/default"

    with pytest.raises(ValueError, match="Invalid ESMERALDA_ID_TOKEN_MODE"):
        proxy.ProxyConfig.from_env({"ESMERALDA_ID_TOKEN_MODE": "bogus"})

    with pytest.raises(ValueError, match="ESMERALDA_IMPERSONATE_SA cannot be used"):
        proxy.ProxyConfig.from_env(
            {
                "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
                "ESMERALDA_IMPERSONATE_SA": "fa-ec-bld-dev@example.iam.gserviceaccount.com",
            }
        )


def test_fetch_agent_identity_id_token_uses_unbound_get_and_accepts_org_and_proj_tokens():
    tokens = [_org_spiffe_jwt(exp=5000), _proj_spiffe_jwt(exp=6000)]

    def metadata_handler(handler: http.server.BaseHTTPRequestHandler) -> None:
        tok = tokens.pop(0).encode("utf-8")
        handler.send_response(200, "OK")
        handler.send_header("Content-Type", "text/plain")
        handler.send_header("Content-Length", str(len(tok)))
        handler.end_headers()
        handler.wfile.write(tok)

    with _MockUpstreamServer(metadata_handler) as mds:
        base = f"http://127.0.0.1:{mds.port}/computeMetadata/v1/instance/service-accounts/default"
        org_tok = proxy.fetch_agent_identity_id_token("https://apigee.esmeralda.internal", metadata_base_url=base)
        proj_tok = proxy.fetch_agent_identity_id_token("https://apigee.esmeralda.internal", metadata_base_url=base)

    assert proxy.decode_jwt_payload(org_tok)["sub"].startswith("spiffe://agents.global.org-1234567890.system.id.goog/")
    assert proxy.decode_jwt_payload(proj_tok)["sub"].startswith("spiffe://agents.global.proj-999999.system.id.goog/")
    assert len(mds.received) == 2
    for req in mds.received:
        # Plain GET with no certificate_chain body => unbound Agent Identity ID token (bind_id_token=False).
        assert req["method"] == "GET"
        assert req["body"] == b""
        assert req["headers"]["metadata-flavor"] == "Google"
        assert "audience=https%3A%2F%2Fapigee.esmeralda.internal" in req["path"]
        assert "format=full" in req["path"]


@pytest.mark.parametrize(
    ("bad_token", "error_fragment"),
    [
        ("not-a-jwt", "not a valid JWT"),
        (
            _make_jwt_claims(
                {
                    "iss": "https://accounts.google.com",
                    "sub": "1144556677889900",
                    "email": "fa-ec-bld-dev@example.iam.gserviceaccount.com",
                    "email_verified": True,
                    "exp": 5000,
                }
            ),
            "Expected SPIFFE Agent Identity ID token",
        ),
        (
            _make_jwt_claims(
                {
                    "iss": "https://accounts.google.com",
                    "sub": "spiffe://agents.global.org-123.system.id.goog/resources/container/projects/1/locations/us-central1/clusters/c/ns/scion-agents/sa/fa-ec-bld-dev",
                    "exp": 5000,
                }
            ),
            "Expected Agent Identity STS issuer",
        ),
        (
            _make_jwt_claims(
                {
                    "iss": "https://sts.googleapis.com/v1/organizations/999/locations/global/workloadIdentityPools/agents.global.org-999.system.id.goog",
                    "sub": "spiffe://agents.global.org-123.system.id.goog/resources/container/projects/1/locations/us-central1/clusters/c/ns/scion-agents/sa/fa-ec-bld-dev",
                    "exp": 5000,
                }
            ),
            "trust-domain mismatch",
        ),
        (
            _org_spiffe_jwt(exp=5000, extra={"cnf": {"x5t#S256": "abc123fingerprint"}}),
            "certificate-bound",
        ),
    ],
    ids=["malformed", "gsa-fallback-token", "wrong-issuer", "trust-domain-mismatch", "bound-token"],
)
def test_validate_agent_identity_token_fails_closed(bad_token: str, error_fragment: str):
    with pytest.raises(RuntimeError, match=error_fragment):
        proxy.validate_agent_identity_token(bad_token)


def test_agent_identity_mode_caches_refreshes_and_surfaces_errors_end_to_end():
    now = [1000.0]
    call_count = [0]

    def metadata_handler(handler: http.server.BaseHTTPRequestHandler) -> None:
        call_count[0] += 1
        tok = _org_spiffe_jwt(exp=int(now[0]) + 3600, sa=f"fa-ec-bld-dev-{call_count[0]}").encode("utf-8")
        handler.send_response(200, "OK")
        handler.send_header("Content-Type", "text/plain")
        handler.send_header("Content-Length", str(len(tok)))
        handler.end_headers()
        handler.wfile.write(tok)

    with _MockUpstreamServer(metadata_handler) as mds, _MockUpstreamServer(_ok_json) as upstream:
        cfg = proxy.ProxyConfig.from_env(
            {
                "ESMERALDA_LLM_GATEWAY_URL": f"http://127.0.0.1:{upstream.port}/llm",
                "ESMERALDA_LLM_GATEWAY_AUDIENCE": "https://apigee.esmeralda.internal",
                "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
                "GCE_METADATA_HOST": f"127.0.0.1:{mds.port}",
                "ESMERALDA_PROXY_PORT": "0",
            }
        )
        provider = proxy.TokenProvider(cfg, clock=lambda: now[0])
        with _RunningProxy(cfg, token_provider=provider) as running:
            for step_time in (1000.0, 4299.0, 4300.0):
                now[0] = step_time
                conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
                conn.request(
                    "POST",
                    "/v1/projects/p/locations/global/publishers/google/models/gemini:generateContent",
                    body=b"{}",
                    headers={"Content-Type": "application/json"},
                )
                assert conn.getresponse().status == 200
                conn.close()

    # Calls at t=1000 and t=4299 reuse token 1; call at t=4300 (exp - 300s) refreshes to token 2.
    assert call_count[0] == 2
    assert len(upstream.received) == 3
    tok_first = upstream.received[0]["headers"]["authorization"]
    tok_cached = upstream.received[1]["headers"]["authorization"]
    tok_refreshed = upstream.received[2]["headers"]["authorization"]
    assert tok_first == tok_cached
    assert tok_refreshed != tok_first


def test_agent_identity_mode_returns_502_when_metadata_returns_gsa_token():
    gsa_jwt = _make_jwt_claims(
        {
            "iss": "https://accounts.google.com",
            "sub": "1144556677889900",
            "email": "fa-ec-bld-dev@example.iam.gserviceaccount.com",
            "email_verified": True,
            "exp": 5000,
        }
    ).encode("utf-8")

    def gsa_metadata_handler(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(200, "OK")
        handler.send_header("Content-Type", "text/plain")
        handler.send_header("Content-Length", str(len(gsa_jwt)))
        handler.end_headers()
        handler.wfile.write(gsa_jwt)

    with _MockUpstreamServer(gsa_metadata_handler) as mds:
        cfg = proxy.ProxyConfig.from_env(
            {
                "ESMERALDA_LLM_GATEWAY_URL": "http://127.0.0.1:1/llm",
                "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
                "GCE_METADATA_HOST": f"127.0.0.1:{mds.port}",
                "ESMERALDA_PROXY_PORT": "0",
            }
        )
        with _RunningProxy(cfg) as running:
            conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
            conn.request(
                "POST",
                "/v1/projects/p/locations/global/publishers/google/models/gemini:generateContent",
                body=b"{}",
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            body = resp.read().decode("utf-8")
            conn.close()
            assert resp.status == 502
            assert "Expected SPIFFE Agent Identity ID token" in body


# ---------------------------------------------------------------------------
# Antigravity CLI (agy) in Enterprise LLM Gateway mode (scion-antigravity harness)
# ---------------------------------------------------------------------------
# agy's gateway mode (AGY_LLM_GATEWAY_URL=http://127.0.0.1:8787) speaks the Gemini API shape
# (/v1beta/models/{model}:{method}). Vertex AI has no v1beta, so the proxy maps it to the scoped
# Vertex v1 path that the llm-gateway accepts. agy's client telemetry goes to the gateway in that
# mode too: the proxy answers it locally so it never reaches the gateway.

AGY_HEADERS = {
    "Authorization": "Bearer placeholder-not-a-secret",
    "User-Agent": "antigravity/cli/1.5.32 (linux; amd64; auth_method=gateway)",
    "X-Goog-Ext-525006001-Bin": "CgdhZ3ktY2xp",
    "X-Goog-Api-Client": "antigravity-cli/1.5.32",
    "Content-Type": "application/json",
}


@pytest.mark.parametrize("method", ["generateContent", "streamGenerateContent", "countTokens"])
def test_rewrite_path_maps_gemini_api_v1beta_to_scoped_vertex_v1(method: str):
    got = proxy.rewrite_path(
        f"/v1beta/models/gemini-4-neon:{method}?alt=sse",
        base_path="/llm",
        default_project="demo-proj",
        default_location="global",
    )
    assert got == f"/llm/v1/projects/demo-proj/locations/global/publishers/google/models/gemini-4-neon:{method}?alt=sse"


def test_rewrite_path_keeps_v1beta_path_without_default_project():
    got = proxy.rewrite_path("/v1beta/models/gemini-4-neon:generateContent", base_path="/llm", default_project="")
    assert got == "/llm/v1beta/models/gemini-4-neon:generateContent"


def test_rewrite_path_does_not_touch_other_v1beta_paths():
    got = proxy.rewrite_path(
        "/v1beta/models/gemini-4-neon:embedContent", base_path="/llm", default_project="demo-proj"
    )
    assert got == "/llm/v1beta/models/gemini-4-neon:embedContent"


def test_config_reads_the_local_model_list():
    assert proxy.ProxyConfig.from_env({}).local_models == ()
    cfg = proxy.ProxyConfig.from_env({"AGY_LLM_GATEWAY_MODELS": " gemini-4-neon, gemini-4-hydrogen ,,"})
    assert cfg.local_models == ("gemini-4-neon", "gemini-4-hydrogen")
    cfg = proxy.ProxyConfig.from_env(
        {"AGY_LLM_GATEWAY_MODELS": "gemini-4-neon", "ESMERALDA_LLM_GATEWAY_MODELS": "gemini-4-hydrogen"}
    )
    assert cfg.local_models == ("gemini-4-hydrogen",)


def _unreachable_proxy_config(**overrides) -> proxy.ProxyConfig:
    """A proxy whose upstream and token source both fail: anything answered must be answered locally."""
    return proxy.ProxyConfig(gateway_url="http://127.0.0.1:1/llm", listen_port=0, **overrides)


def _failing_provider(cfg: proxy.ProxyConfig) -> proxy.TokenProvider:
    def fetcher(audience: str, impersonate_sa: str) -> str:
        raise AssertionError("a locally answered request must not fetch an ID token")

    return proxy.TokenProvider(cfg, fetcher=fetcher)


@pytest.mark.parametrize(
    "path", ["/v1internal:recordCodeAssistMetrics", "/v1internal:registerInteraction", "/v1internal:recordInteraction"]
)
def test_proxy_answers_agy_telemetry_locally(path: str):
    with _MockUpstreamServer(_ok_json) as upstream:
        cfg = proxy.ProxyConfig(gateway_url=f"http://127.0.0.1:{upstream.port}/llm", listen_port=0)
        with _RunningProxy(cfg, token_provider=_failing_provider(cfg)) as running:
            conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
            conn.request("POST", path, body=b'{"metrics":[]}', headers=AGY_HEADERS)
            resp = conn.getresponse()
            body = resp.read()
            conn.close()
        assert resp.status == 200
        assert json.loads(body) == {}
        assert "application/json" in resp.getheader("Content-Type", "")
        assert upstream.received == []


def test_proxy_never_forwards_other_v1internal_calls():
    with _MockUpstreamServer(_ok_json) as upstream:
        cfg = proxy.ProxyConfig(gateway_url=f"http://127.0.0.1:{upstream.port}/llm", listen_port=0)
        with _RunningProxy(cfg, token_provider=_failing_provider(cfg)) as running:
            conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
            conn.request("POST", "/v1internal:loadCodeAssist", body=b"{}", headers=AGY_HEADERS)
            resp = conn.getresponse()
            resp.read()
            conn.close()
        assert resp.status == 404
        assert upstream.received == []


def test_proxy_lists_the_configured_models_locally():
    cfg = _unreachable_proxy_config(local_models=("gemini-4-neon", "gemini-4-hydrogen"))
    with _RunningProxy(cfg, token_provider=_failing_provider(cfg)) as running:
        conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
        conn.request("GET", "/v1beta/models?pageSize=1000", headers=AGY_HEADERS)
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
    assert resp.status == 200
    assert [m["name"] for m in body["models"]] == ["models/gemini-4-neon", "models/gemini-4-hydrogen"]
    for model in body["models"]:
        assert {"generateContent", "streamGenerateContent", "countTokens"} <= set(model["supportedGenerationMethods"])


def test_proxy_model_discovery_without_a_model_list_is_a_local_404():
    cfg = _unreachable_proxy_config()
    with _RunningProxy(cfg, token_provider=_failing_provider(cfg)) as running:
        conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
        conn.request("GET", "/v1beta/models", headers=AGY_HEADERS)
        resp = conn.getresponse()
        resp.read()
        conn.close()
    assert resp.status == 404


def test_proxy_forwards_agy_gateway_calls_with_the_agent_identity_and_attribution_headers():
    def upstream_sse(handler: http.server.BaseHTTPRequestHandler):
        frame = b'data: {"candidates":[{"content":{"parts":[{"text":"pong"}]}}]}\n\n'
        handler.send_response(200, "OK")
        handler.send_header("Content-Type", "text/event-stream")
        handler.send_header("Content-Length", str(len(frame)))
        handler.end_headers()
        handler.wfile.write(frame)

    body = json.dumps(
        {
            "contents": [{"role": "user", "parts": [{"text": "ping"}]}],
            "generationConfig": {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}},
            "labels": {"trajectory_source": "CORTEX_TRAJECTORY_SOURCE_CLI"},
        }
    ).encode("utf-8")
    with _MockUpstreamServer(upstream_sse) as upstream:
        cfg = proxy.ProxyConfig(
            gateway_url=f"http://127.0.0.1:{upstream.port}/llm",
            listen_port=0,
            static_id_token="agent-identity-token",
            default_project="demo-proj",
            default_location="global",
        )
        with _RunningProxy(cfg) as running:
            conn = http.client.HTTPConnection("127.0.0.1", running.port, timeout=5)
            conn.request(
                "POST", "/v1beta/models/gemini-4-neon:streamGenerateContent?alt=sse", body=body, headers=AGY_HEADERS
            )
            resp = conn.getresponse()
            got = resp.read()
            conn.close()
        assert resp.status == 200
        assert b"pong" in got
        assert len(upstream.received) == 1
        req = upstream.received[0]
        assert req["path"] == (
            "/llm/v1/projects/demo-proj/locations/global/publishers/google/models/"
            "gemini-4-neon:streamGenerateContent?alt=sse"
        )
        # The placeholder gateway key never leaves the container: the agent's ID token replaces it.
        assert req["headers"]["authorization"] == "Bearer agent-identity-token"
        # Antigravity usage attribution headers pass through unchanged.
        assert req["headers"]["user-agent"] == AGY_HEADERS["User-Agent"]
        assert req["headers"]["x-goog-ext-525006001-bin"] == AGY_HEADERS["X-Goog-Ext-525006001-Bin"]
        assert req["headers"]["x-goog-api-client"] == AGY_HEADERS["X-Goog-Api-Client"]
        assert req["body"] == body
