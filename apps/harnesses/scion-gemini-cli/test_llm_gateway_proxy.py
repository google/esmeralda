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
