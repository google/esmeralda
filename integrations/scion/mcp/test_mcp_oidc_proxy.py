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

"""Unit tests for the Scion-to-Envoy localhost OIDC MCP proxy."""

from __future__ import annotations

import base64
import http.client
import http.server
import json
import shutil
import ssl
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import mcp_oidc_proxy as proxy


def _make_jwt(claims: dict[str, Any]) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.fake-signature"


# ---------------------------------------------------------------------------
# Route parsing & service name validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_path", "expected_service", "expected_upstream"),
    [
        ("/income-verification/mcp", "income-verification", "/mcp"),
        ("/orders/mcp", "orders", "/mcp"),
        ("/a/mcp", "a", "/mcp"),
        ("/svc-01/mcp/sse", "svc-01", "/mcp/sse"),
        ("/legacy-dms/mcp?session=abc", "legacy-dms", "/mcp?session=abc"),
    ],
)
def test_parse_mcp_route_valid(raw_path: str, expected_service: str, expected_upstream: str) -> None:
    service, upstream = proxy.parse_mcp_route(raw_path)
    assert service == expected_service
    assert upstream == expected_upstream


@pytest.mark.parametrize(
    "bad_path",
    [
        "/",
        "/orders",
        "/orders/other",
        "/Orders/mcp",
        "/bad_service/mcp",
        "/bad.service/mcp",
        "/-leading/mcp",
        "/trailing-/mcp",
        "/../mcp",
        "/orders/mcp/../secret",
        "/orders%2fadmin/mcp",
        "/orders%5cadmin/mcp",
        f"/{'a' * 64}/mcp",
    ],
)
def test_parse_mcp_route_rejects_invalid(bad_path: str) -> None:
    with pytest.raises(ValueError):
        proxy.parse_mcp_route(bad_path)


# ---------------------------------------------------------------------------
# Per-audience OIDC token caching & pre-expiry refresh
# ---------------------------------------------------------------------------


def test_token_cache_per_audience_and_pre_expiry_refresh() -> None:
    now = [1000.0]
    calls: list[str] = []

    def fake_fetcher(audience: str) -> str:
        calls.append(audience)
        # Token valid for 3600s from current simulated clock.
        return _make_jwt({"aud": audience, "email": "sa-scion@example.iam.gserviceaccount.com", "exp": now[0] + 3600})

    cache = proxy.OidcTokenCache(fake_fetcher, refresh_margin_seconds=300, clock=lambda: now[0])

    aud_a = "https://income-verification.esmeralda.internal"
    aud_b = "https://legacy-dms.esmeralda.internal"

    tok_a1 = cache.get_token(aud_a)
    tok_a2 = cache.get_token(aud_a)
    tok_b1 = cache.get_token(aud_b)

    assert tok_a1 == tok_a2
    assert tok_a1 != tok_b1
    assert calls == [aud_a, aud_b]

    # Advance to just before refresh margin (1000 + 3600 - 300 = 4300): still cached.
    now[0] = 4299.0
    assert cache.get_token(aud_a) == tok_a1
    assert calls == [aud_a, aud_b]

    # Cross refresh margin: aud_a refreshes, aud_b remains untouched until requested.
    now[0] = 4300.0
    tok_a3 = cache.get_token(aud_a)
    assert tok_a3 != tok_a1
    assert calls == [aud_a, aud_b, aud_a]

    # Invalidate forces immediate refetch.
    cache.invalidate(aud_a)
    cache.get_token(aud_a)
    assert calls == [aud_a, aud_b, aud_a, aud_a]


def test_token_cache_fallback_ttl_without_exp() -> None:
    now = [500.0]
    counter = [0]

    def opaque_fetcher(_audience: str) -> str:
        counter[0] += 1
        return f"opaque-token-{counter[0]}"

    cache = proxy.OidcTokenCache(opaque_fetcher, fallback_ttl_seconds=60, clock=lambda: now[0])
    assert cache.get_token("https://orders.esmeralda.internal") == "opaque-token-1"
    now[0] = 559.0
    assert cache.get_token("https://orders.esmeralda.internal") == "opaque-token-1"
    now[0] = 560.0
    assert cache.get_token("https://orders.esmeralda.internal") == "opaque-token-2"


def test_fetch_metadata_id_token_via_local_metadata_server() -> None:
    captured: dict[str, Any] = {}
    expected_token = _make_jwt({"aud": "https://orders.esmeralda.internal", "exp": time.time() + 3600})

    class FakeMetadataHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            captured["path"] = self.path
            captured["flavor"] = self.headers.get("Metadata-Flavor")
            if self.headers.get("Metadata-Flavor") != "Google":
                self.send_response(403)
                self.end_headers()
                return
            body = expected_token.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    meta_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeMetadataHandler)
    thread = threading.Thread(target=meta_server.serve_forever, daemon=True)
    thread.start()
    try:
        token = proxy.fetch_metadata_id_token(
            "https://orders.esmeralda.internal",
            metadata_host=f"127.0.0.1:{meta_server.server_port}",
        )
        assert token == expected_token
        assert captured["flavor"] == "Google"
        assert "format=full" in captured["path"]
        assert "audience=https%3A%2F%2Forders.esmeralda.internal" in captured["path"]
    finally:
        meta_server.shutdown()
        meta_server.server_close()


# ---------------------------------------------------------------------------
# ProxyConfig & internal CA
# ---------------------------------------------------------------------------


def test_proxy_config_from_env(tmp_path: Path) -> None:
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("dummy")
    cfg = proxy.ProxyConfig.from_env(
        {
            "ESMERALDA_MCP_PROXY_PORT": "9999",
            "ESMERALDA_INTERNAL_DOMAIN": "corp.internal.",
            "ESMERALDA_CA_CERT_PATH": str(ca_file),
            "GCE_METADATA_HOST": "127.0.0.1:8123",
            "ESMERALDA_BILLED_TEAM": "ai-coe",
            "ESMERALDA_COST_CENTER": "cc-ai-coe",
            "ESMERALDA_MCP_ALLOWED_SERVICES": "income-verification, legacy-dms",
            "ESMERALDA_TOKEN_REFRESH_MARGIN_SECONDS": "120",
        }
    )
    assert cfg.listen_host == "127.0.0.1"
    assert cfg.listen_port == 9999
    assert cfg.internal_domain == "corp.internal"
    assert cfg.ca_cert_path == str(ca_file)
    assert cfg.metadata_host == "127.0.0.1:8123"
    assert cfg.billed_team == "ai-coe"
    assert cfg.cost_center == "cc-ai-coe"
    assert cfg.allowed_services == frozenset({"income-verification", "legacy-dms"})
    assert cfg.refresh_margin_seconds == 120
    assert cfg.audience_for("orders") == "https://orders.corp.internal"


def test_build_ssl_context_missing_ca_file(tmp_path: Path) -> None:
    with pytest.raises(proxy.ProxyConfigError, match="does not exist"):
        proxy.build_ssl_context(str(tmp_path / "nonexistent-ca.pem"))


# ---------------------------------------------------------------------------
# End-to-end proxy tests (routing, header injection, SSE streaming, TLS CA)
# ---------------------------------------------------------------------------


def _start_proxy_with_fake_upstream(
    upstream_port: int,
    *,
    scheme: str = "http",
    ca_cert_path: str | None = None,
    billed_team: str | None = "platform",
    cost_center: str | None = "cc-platform",
    allowed_services: frozenset[str] | None = None,
    token_fetcher: Any = None,
) -> tuple[proxy.MCPOidcProxyServer, list[str]]:
    requested_hosts: list[str] = []

    def conn_factory(host: str, port: int, timeout: float, ssl_ctx: ssl.SSLContext | None) -> http.client.HTTPConnection:
        requested_hosts.append(host)
        if scheme == "https":
            # Connect to 127.0.0.1 while keeping TLS verification active against the cert SAN.
            return http.client.HTTPSConnection("127.0.0.1", port=upstream_port, timeout=timeout, context=ssl_ctx)
        return http.client.HTTPConnection("127.0.0.1", port=upstream_port, timeout=timeout)

    cfg = proxy.ProxyConfig(
        listen_host="127.0.0.1",
        listen_port=0,
        internal_domain="esmeralda.internal",
        upstream_scheme=scheme,
        upstream_port=443 if scheme == "https" else 80,
        ca_cert_path=ca_cert_path,
        billed_team=billed_team,
        cost_center=cost_center,
        allowed_services=allowed_services,
    )
    fetcher = token_fetcher or (lambda aud: _make_jwt({"aud": aud, "exp": time.time() + 3600}))
    server = proxy.MCPOidcProxyServer(
        cfg,
        token_cache=proxy.OidcTokenCache(fetcher),
        connection_factory=conn_factory,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, requested_hosts


def test_proxy_routing_header_injection_and_allowlist() -> None:
    received: list[dict[str, Any]] = []

    class FakeEnvoyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            received.append(
                {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body.decode("utf-8"),
                }
            )
            reply = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "sess-123")
            self.send_header("X-Esmeralda-Billed-Team", "platform")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeEnvoyHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    seen_audiences: list[str] = []

    def fetcher(aud: str) -> str:
        seen_audiences.append(aud)
        return _make_jwt({"aud": aud, "exp": time.time() + 3600})

    proxy_srv, hosts = _start_proxy_with_fake_upstream(
        upstream.server_port,
        billed_team="platform",
        cost_center="cc-platform",
        allowed_services=frozenset({"income-verification", "orders"}),
        token_fetcher=fetcher,
    )
    try:
        # 1. Health endpoint
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request("GET", "/healthz")
        health_resp = conn.getresponse()
        assert health_resp.status == 200
        assert json.loads(health_resp.read()) == {"status": "ok"}
        conn.close()

        # 2. Valid MCP call with spoofed Authorization header (must be overwritten)
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        conn.request(
            "POST",
            "/income-verification/mcp",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": "Bearer spoofed-token",
                "X-Serverless-Authorization": "Bearer spoofed-serverless",
                "Mcp-Protocol-Version": "2025-03-26",
            },
        )
        resp = conn.getresponse()
        resp_body = json.loads(resp.read())
        assert resp.status == 200
        assert resp_body["result"]["ok"] is True
        assert resp.getheader("Mcp-Session-Id") == "sess-123"
        assert resp.getheader("X-Esmeralda-Billed-Team") == "platform"
        conn.close()

        assert hosts == ["income-verification.esmeralda.internal"]
        assert seen_audiences == ["http://income-verification.esmeralda.internal"]
        assert len(received) == 1
        req = received[0]
        assert req["path"] == "/mcp"
        assert req["headers"]["host"] == "income-verification.esmeralda.internal"
        assert req["headers"]["authorization"].startswith("Bearer ")
        assert "spoofed" not in req["headers"]["authorization"]
        assert "x-serverless-authorization" not in req["headers"]
        assert req["headers"]["x-esmeralda-billed-team"] == "platform"
        assert req["headers"]["x-esmeralda-cost-center"] == "cc-platform"
        assert req["headers"]["mcp-protocol-version"] == "2025-03-26"

        # 3. Disallowed service returns 403
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request("POST", "/corporate-email/mcp", body=b"{}")
        denied = conn.getresponse()
        assert denied.status == 403
        assert json.loads(denied.read())["error"] == "service_not_allowed"
        conn.close()

        # 4. Invalid service / route returns 400
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request("POST", "/Bad_Service/mcp", body=b"{}")
        bad = conn.getresponse()
        assert bad.status == 400
        assert json.loads(bad.read())["error"] == "invalid_mcp_route"
        conn.close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_proxy_streams_sse_incrementally_without_buffering() -> None:
    allow_second_event = threading.Event()

    class FakeSSEHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

            event1 = b"event: message\ndata: {\"step\": 1}\n\n"
            self.wfile.write(f"{len(event1):x}\r\n".encode("ascii") + event1 + b"\r\n")
            self.wfile.flush()

            # Block until the client confirms it already received event 1.
            allow_second_event.wait(timeout=5.0)

            event2 = b"event: message\ndata: {\"step\": 2}\n\n"
            self.wfile.write(f"{len(event2):x}\r\n".encode("ascii") + event2 + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeSSEHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    proxy_srv, _ = _start_proxy_with_fake_upstream(upstream.server_port)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request(
            "POST",
            "/orders/mcp",
            body=b'{"jsonrpc":"2.0","id":1,"method":"tools/call"}',
            headers={"Content-Type": "application/json", "Accept": "text/event-stream"},
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert "text/event-stream" in (resp.getheader("Content-Type") or "")
        assert resp.chunked is True

        # Read first event while upstream is still blocked on allow_second_event.
        first_chunk = resp.read1(4096)
        assert b'{"step": 1}' in first_chunk

        # Unblock upstream and confirm second event arrives cleanly.
        allow_second_event.set()
        rest = resp.read()
        assert b'{"step": 2}' in rest
        conn.close()
    finally:
        allow_second_event.set()
        proxy_srv.shutdown()
        proxy_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_proxy_internal_ca_tls_verification(tmp_path: Path) -> None:
    if shutil.which("openssl") is None:
        pytest.skip("openssl binary not available")

    ca_key = tmp_path / "ca.key"
    ca_cert = tmp_path / "ca.crt"
    srv_key = tmp_path / "srv.key"
    srv_csr = tmp_path / "srv.csr"
    srv_cert = tmp_path / "srv.crt"
    ext_file = tmp_path / "ext.cnf"
    ext_file.write_text("subjectAltName=IP:127.0.0.1,DNS:localhost\n")

    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(ca_key), "-out", str(ca_cert), "-days", "1",
         "-subj", "/CN=Esmeralda Test Internal CA"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(srv_key), "-out", str(srv_csr),
         "-subj", "/CN=127.0.0.1"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["openssl", "x509", "-req", "-in", str(srv_csr),
         "-CA", str(ca_cert), "-CAkey", str(ca_key), "-CAcreateserial",
         "-out", str(srv_cert), "-days", "1", "-extfile", str(ext_file)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    class TlsUpstreamHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            body = b'{"tls":"verified"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TlsUpstreamHandler)
    srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv_ctx.load_cert_chain(certfile=str(srv_cert), keyfile=str(srv_key))
    upstream.socket = srv_ctx.wrap_socket(upstream.socket, server_side=True)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    # With ESMERALDA_CA_CERT_PATH set to our internal CA, HTTPS succeeds and audience is https://...
    seen_auds: list[str] = []
    proxy_trusted, _ = _start_proxy_with_fake_upstream(
        upstream.server_port,
        scheme="https",
        ca_cert_path=str(ca_cert),
        token_fetcher=lambda aud: (seen_auds.append(aud) or _make_jwt({"aud": aud, "exp": time.time() + 3600})),
    )
    # Without the internal CA, TLS verification must reject the self-signed cert (502).
    proxy_untrusted, _ = _start_proxy_with_fake_upstream(
        upstream.server_port,
        scheme="https",
        ca_cert_path=None,
    )
    try:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_trusted.server_port, timeout=5)
        conn.request("POST", "/orders/mcp", body=b"{}")
        resp = conn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read()) == {"tls": "verified"}
        assert seen_auds == ["https://orders.esmeralda.internal"]
        conn.close()

        conn = http.client.HTTPConnection("127.0.0.1", proxy_untrusted.server_port, timeout=5)
        conn.request("POST", "/orders/mcp", body=b"{}")
        resp_fail = conn.getresponse()
        assert resp_fail.status == 502
        assert json.loads(resp_fail.read())["error"] == "upstream_error"
        conn.close()
    finally:
        proxy_trusted.shutdown()
        proxy_trusted.server_close()
        proxy_untrusted.shutdown()
        proxy_untrusted.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_proxy_returns_502_when_metadata_fails() -> None:
    def failing_fetcher(aud: str) -> str:
        raise proxy.TokenFetchError(f"metadata unavailable for {aud}")

    proxy_srv, _ = _start_proxy_with_fake_upstream(1, token_fetcher=failing_fetcher)
    try:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request("POST", "/orders/mcp", body=b"{}")
        resp = conn.getresponse()
        assert resp.status == 502
        assert json.loads(resp.read()) == {"error": "token_fetch_failed", "service": "orders"}
        conn.close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
