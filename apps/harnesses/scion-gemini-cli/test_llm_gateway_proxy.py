"""Unit tests for the Scion Gemini CLI localhost LLM gateway proxy."""

from __future__ import annotations

import base64
import http.client
import http.server
import importlib.util
import json
import pathlib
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
