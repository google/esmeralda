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
import re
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
    run_context: proxy.RunContext | None = None,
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
        run_context=run_context,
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


# ---------------------------------------------------------------------------
# Run origin (agent factory chargeback)
# ---------------------------------------------------------------------------

AGENT_ID = "0b6f3c1e-2d4a-4c1b-9f6e-7a8b9c0d1e2f"
LAUNCH_ID = "launch-7f3a"
PROJECT_ID = "5c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f"

ROOT_ENV = {
    "SCION_AGENT_ID": AGENT_ID,
    "SCION_AGENT_SLUG": "lead-150",
    "SCION_LAUNCH_ID": LAUNCH_ID,
    "SCION_PROJECT_ID": PROJECT_ID,
    "SCION_CREATOR": "camila.rocha@example.com",
    "ESMERALDA_BILLED_TEAM": "esmeralda-contributors",
    "ESMERALDA_BILLED_COST_CENTER": "cc-esmeralda-contributors",
    "ESMERALDA_AGENT": "esmeralda-lead",
    "ESMERALDA_ISSUE": "150",
}


def test_run_context_of_a_root_run() -> None:
    ctx = proxy.RunContext.from_env(ROOT_ENV)
    assert ctx.headers() == {
        "X-Esmeralda-Billed-Team": "esmeralda-contributors",
        "X-Esmeralda-Cost-Center": "cc-esmeralda-contributors",
        "X-Esmeralda-Scion-Project": PROJECT_ID,
        "X-Esmeralda-Origin": "ui",
        "X-Esmeralda-Initiated-By": "camila.rocha@example.com",
        "X-Esmeralda-Root-Run": AGENT_ID,
        "X-Esmeralda-Run": LAUNCH_ID,
        "X-Esmeralda-Agent": "esmeralda-lead",
        "X-Esmeralda-Issue": "150",
    }
    assert ctx.parent_run is None
    assert ctx.agent_id == AGENT_ID


def test_run_falls_back_to_the_agent_id_without_a_launch_id() -> None:
    env = {k: v for k, v in ROOT_ENV.items() if k != "SCION_LAUNCH_ID"}
    assert proxy.RunContext.from_env(env).run == AGENT_ID


def test_child_inherits_the_root_context_and_names_its_parent() -> None:
    root = proxy.RunContext.from_env(ROOT_ENV)
    child_env = {
        "SCION_AGENT_ID": "child-agent-1",
        "SCION_LAUNCH_ID": "child-launch-1",
        "SCION_PROJECT_ID": PROJECT_ID,
        # Scion sets the parent agent's name as the child's creator: the root's initiator wins.
        "SCION_CREATOR": "lead-150",
        "ESMERALDA_BILLED_TEAM": "esmeralda-contributors",
        "ESMERALDA_AGENT": "esmeralda-builder",
        proxy.ROOT_CONTEXT_ENV: root.child_context(),
    }
    child = proxy.RunContext.from_env(child_env)
    assert child.root_run == AGENT_ID
    assert child.parent_run == AGENT_ID
    assert child.run == "child-launch-1"
    assert child.initiated_by == "camila.rocha@example.com"
    assert child.origin == "ui"
    assert child.issue == "150"
    assert child.agent == "esmeralda-builder"
    assert child.cost_center == "cc-esmeralda-contributors"
    # A grandchild keeps the root and gets the child as its parent.
    grandchild = proxy.RunContext.from_env({"SCION_AGENT_ID": "gc", proxy.ROOT_CONTEXT_ENV: child.child_context()})
    assert (grandchild.root_run, grandchild.parent_run) == (AGENT_ID, "child-agent-1")


@pytest.mark.parametrize(
    ("extra", "origin"),
    [
        ({}, "ui"),
        ({"ESMERALDA_ORIGIN": "cli"}, "cli"),
        ({"ESMERALDA_ORIGIN": "schedule"}, "schedule"),
        ({"SCION_CREATOR": "sa-backend@example-project.iam.gserviceaccount.com"}, "api"),
        ({"SCION_TRIGGER_ID": "trg-1"}, "trigger"),
        ({"SCION_TRIGGER_ID": "trg-1", "ESMERALDA_TRIGGER_SOURCE": "github"}, "trigger:github"),
        ({"SCION_TRIGGER_ID": "trg-1", "ESMERALDA_TRIGGER_SOURCE": "Bad Source!"}, "trigger"),
        # A trigger wins over a declared origin.
        ({"SCION_TRIGGER_ID": "trg-1", "ESMERALDA_ORIGIN": "cli"}, "trigger"),
    ],
)
def test_origin_of_a_root_run(extra: dict[str, str], origin: str) -> None:
    assert proxy.RunContext.from_env({**ROOT_ENV, **extra}).origin == origin


def test_initiator_falls_back_to_the_trigger_or_schedule() -> None:
    env = {k: v for k, v in ROOT_ENV.items() if k != "SCION_CREATOR"}
    assert proxy.RunContext.from_env({**env, "SCION_TRIGGER_ID": "trg-1"}).initiated_by == "trigger:trg-1"
    assert proxy.RunContext.from_env({**env, "ESMERALDA_SCHEDULE": "weekly"}).initiated_by == "schedule:weekly"


def test_outside_a_scion_run_only_the_payer_is_sent() -> None:
    ctx = proxy.RunContext.from_env({"ESMERALDA_BILLED_TEAM": "platform", "ESMERALDA_COST_CENTER": "cc-platform"})
    assert ctx.headers() == {"X-Esmeralda-Billed-Team": "platform", "X-Esmeralda-Cost-Center": "cc-platform"}


def test_invalid_values_are_dropped_never_sent() -> None:
    env = {
        **ROOT_ENV,
        "ESMERALDA_BILLED_TEAM": "Not A Team",
        "ESMERALDA_AGENT": "esmeralda lead",
        "ESMERALDA_ISSUE": "-150",
        "SCION_CREATOR": "evil\r\nX-Injected: 1",
        "SCION_LAUNCH_ID": "x" * 200,
    }
    headers = proxy.RunContext.from_env(env).headers()
    for dropped in ("X-Esmeralda-Billed-Team", "X-Esmeralda-Agent", "X-Esmeralda-Issue", "X-Esmeralda-Initiated-By"):
        assert dropped not in headers
    assert headers["X-Esmeralda-Run"] == AGENT_ID  # too long: falls back to the agent id
    assert all("\n" not in value and "\r" not in value for value in headers.values())


@pytest.mark.parametrize("raw", ["not-base64!!", base64.urlsafe_b64encode(b"[1,2]").decode(), "e30"])
def test_malformed_or_empty_root_context_makes_a_root_run(raw: str) -> None:
    ctx = proxy.RunContext.from_env({**ROOT_ENV, proxy.ROOT_CONTEXT_ENV: raw})
    assert (ctx.root_run, ctx.parent_run) == (AGENT_ID, None)


def test_root_context_drops_invalid_inherited_fields() -> None:
    payload = {"billed_team": "BAD TEAM", "root_run": "root-1", "origin": "phone", "parent_run": "p-1", "extra": "x"}
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    assert proxy.decode_root_context(raw) == {"root_run": "root-1", "parent_run": "p-1"}


def test_proxy_config_reads_the_run_context() -> None:
    cfg = proxy.ProxyConfig.from_env(ROOT_ENV)
    assert cfg.cost_center == "cc-esmeralda-contributors"  # ESMERALDA_BILLED_COST_CENTER (factory sync)
    assert cfg.run_context is not None and cfg.run_context.root_run == AGENT_ID


def test_proxy_sends_run_headers_and_drops_agent_supplied_ones() -> None:
    received: list[dict[str, str]] = []

    class FakeEnvoyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            received.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeEnvoyHandler)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    proxy_srv, _ = _start_proxy_with_fake_upstream(
        upstream.server_port,
        billed_team="esmeralda-contributors",
        cost_center="cc-esmeralda-contributors",
        run_context=proxy.RunContext.from_env(ROOT_ENV),
    )
    try:
        conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
        conn.request(
            "POST",
            "/orders/mcp",
            body=b"{}",
            headers={
                "X-Esmeralda-Billed-Team": "someone-else",
                "X-Esmeralda-Parent-Run": "forged",
                "traceparent": "00-" + "a" * 32 + "-" + "b" * 16 + "-01",
                "tracestate": "vendor=x",
            },
        )
        assert conn.getresponse().status == 200
        conn.close()
        headers = received[0]
        assert headers["x-esmeralda-billed-team"] == "esmeralda-contributors"
        assert headers["x-esmeralda-root-run"] == AGENT_ID
        assert headers["x-esmeralda-run"] == LAUNCH_ID
        assert headers["x-esmeralda-origin"] == "ui"
        assert headers["x-esmeralda-agent"] == "esmeralda-lead"
        assert "x-esmeralda-parent-run" not in headers
        # The run's trace replaces the caller's.
        trace_id = proxy.RunContext.from_env(ROOT_ENV).trace_id
        assert headers["traceparent"].split("-")[1] == trace_id
        assert "tracestate" not in headers
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        upstream.shutdown()
        upstream.server_close()


def test_print_child_context(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    for key, value in ROOT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(proxy.sys, "argv", ["mcp_oidc_proxy.py", "--print-child-context"])
    assert proxy.main() == 0
    inherited = proxy.decode_root_context(capsys.readouterr().out.strip())
    assert inherited["root_run"] == AGENT_ID and inherited["parent_run"] == AGENT_ID


def test_print_child_config_is_a_scion_inline_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for key, value in ROOT_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(proxy.sys, "argv", ["mcp_oidc_proxy.py", "--print-child-config"])
    assert proxy.main() == 0
    config = json.loads(capsys.readouterr().out)
    assert list(config) == ["env"] and list(config["env"]) == [proxy.ROOT_CONTEXT_ENV]
    child = proxy.RunContext.from_env({"SCION_AGENT_ID": "child-agent-1", **config["env"]})
    assert (child.root_run, child.parent_run, child.billed_team) == (AGENT_ID, AGENT_ID, "esmeralda-contributors")


def test_run_trace_is_stable_per_run_with_a_fresh_span_per_request() -> None:
    ctx = proxy.RunContext.from_env(ROOT_ENV)
    first, second = ctx.traceparent(), ctx.traceparent()
    assert first is not None and second is not None
    pattern = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-01$")
    m1, m2 = pattern.fullmatch(first), pattern.fullmatch(second)
    assert m1 and m2
    assert m1[1] == m2[1] == ctx.trace_id == proxy.RunContext.from_env(ROOT_ENV).trace_id
    assert m1[2] != m2[2]
    # Another run of the same tree gets its own trace.
    child = proxy.RunContext.from_env({"SCION_AGENT_ID": "child-agent-1", proxy.ROOT_CONTEXT_ENV: ctx.child_context()})
    assert child.trace_id not in (None, ctx.trace_id)


def test_outside_a_run_the_callers_trace_passes_through() -> None:
    ctx = proxy.RunContext.from_env({"ESMERALDA_BILLED_TEAM": "platform"})
    assert ctx.trace_id is None and ctx.traceparent() is None
    caller = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"
    headers = ctx.apply({"traceparent": caller, "X-Esmeralda-Run": "forged"})
    assert headers == {"traceparent": caller, "X-Esmeralda-Billed-Team": "platform"}


# ---------------------------------------------------------------------------
# ID token modes: metadata (default) vs agent-identity (GKE SPIFFE unbound)
# ---------------------------------------------------------------------------


def _org_spiffe_jwt(
    exp: float,
    *,
    org: str = "1234567890",
    sa: str = "fa-ec-bld-dev",
    aud: str = "https://knowledge-base.esmeralda.internal",
    extra: dict[str, Any] | None = None,
) -> str:
    td = f"agents.global.org-{org}.system.id.goog"
    claims: dict[str, Any] = {
        "iss": f"https://sts.googleapis.com/v1/organizations/{org}/locations/global/workloadIdentityPools/{td}",
        "sub": f"spiffe://{td}/resources/container/projects/999999/locations/us-central1-c/clusters/gke-scion-factory/ns/scion-agents/sa/{sa}",
        "aud": aud,
        "exp": exp,
    }
    if extra:
        claims.update(extra)
    return _make_jwt(claims)


def _proj_spiffe_jwt(
    exp: float,
    *,
    proj: str = "999999",
    sa: str = "fa-ec-bld-dev",
    aud: str = "https://knowledge-base.esmeralda.internal",
) -> str:
    td = f"agents.global.proj-{proj}.system.id.goog"
    return _make_jwt(
        {
            "iss": f"https://sts.googleapis.com/v1/projects/{proj}/locations/global/workloadIdentityPools/{td}",
            "sub": f"spiffe://{td}/resources/container/projects/{proj}/locations/us-central1-c/clusters/gke-scion-factory/ns/scion-agents/sa/{sa}",
            "aud": aud,
            "exp": exp,
        }
    )


def test_config_id_token_mode_defaults_to_metadata_and_validates(tmp_path: Path) -> None:
    default_cfg = proxy.ProxyConfig.from_env({})
    assert default_cfg.id_token_mode == "metadata"
    assert default_cfg.impersonate_sa == ""

    ca_file = tmp_path / "internal-ca.pem"
    ca_file.write_text("dummy")
    ai_cfg = proxy.ProxyConfig.from_env(
        {
            "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
            "GCE_METADATA_ROOT": "127.0.0.1:8088",
            "ESMERALDA_CA_CERT": str(ca_file),
        }
    )
    assert ai_cfg.id_token_mode == "agent-identity"
    assert ai_cfg.metadata_host == "127.0.0.1:8088"
    assert ai_cfg.ca_cert_path == str(ca_file)

    with pytest.raises(proxy.ProxyConfigError, match="Invalid ESMERALDA_ID_TOKEN_MODE"):
        proxy.ProxyConfig.from_env({"ESMERALDA_ID_TOKEN_MODE": "bogus"})

    with pytest.raises(proxy.ProxyConfigError, match="ESMERALDA_IMPERSONATE_SA cannot be used"):
        proxy.ProxyConfig.from_env(
            {
                "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
                "ESMERALDA_IMPERSONATE_SA": "fa-ec-bld-dev@example.iam.gserviceaccount.com",
            }
        )


def test_fetch_agent_identity_id_token_bypasses_http_proxy_and_accepts_org_and_proj(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Poison HTTP_PROXY to confirm metadata fetches bypass proxy settings (ProxyHandler({})).
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")

    tokens = [_org_spiffe_jwt(exp=time.time() + 3600), _proj_spiffe_jwt(exp=time.time() + 3600)]
    captured: list[dict[str, Any]] = []

    class FakeGkeMetadataHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            captured.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "flavor": self.headers.get("Metadata-Flavor"),
                }
            )
            body = tokens.pop(0).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mds = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGkeMetadataHandler)
    threading.Thread(target=mds.serve_forever, daemon=True).start()
    try:
        host = f"127.0.0.1:{mds.server_port}"
        org_tok = proxy.fetch_agent_identity_id_token(
            "https://knowledge-base.esmeralda.internal",
            metadata_host=host,
        )
        proj_tok = proxy.fetch_agent_identity_id_token(
            "https://knowledge-base.esmeralda.internal",
            metadata_host=host,
        )
    finally:
        mds.shutdown()
        mds.server_close()

    org_payload = proxy.decode_jwt_payload(org_tok)
    proj_payload = proxy.decode_jwt_payload(proj_tok)
    assert org_payload is not None and str(org_payload["sub"]).startswith("spiffe://agents.global.org-1234567890.system.id.goog/")
    assert proj_payload is not None and str(proj_payload["sub"]).startswith("spiffe://agents.global.proj-999999.system.id.goog/")
    assert len(captured) == 2
    for req in captured:
        assert req["method"] == "GET"
        assert req["flavor"] == "Google"
        assert "format=full" in req["path"]
        assert "audience=https%3A%2F%2Fknowledge-base.esmeralda.internal" in req["path"]

    with pytest.raises(proxy.ProxyConfigError, match="impersonate_sa is not supported"):
        proxy.fetch_agent_identity_id_token(
            "https://knowledge-base.esmeralda.internal",
            impersonate_sa="fa-ec-bld-dev@example.iam.gserviceaccount.com",
        )


@pytest.mark.parametrize(
    ("bad_token", "error_fragment"),
    [
        ("not-a-jwt", "not a valid JWT"),
        (
            _make_jwt(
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
            _make_jwt(
                {
                    "iss": "https://accounts.google.com",
                    "sub": "spiffe://agents.global.org-123.system.id.goog/resources/container/projects/1/locations/us-central1/clusters/c/ns/scion-agents/sa/fa-ec-bld-dev",
                    "exp": 5000,
                }
            ),
            "Expected Agent Identity STS issuer",
        ),
        (
            _make_jwt(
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
def test_validate_agent_identity_token_fails_closed(bad_token: str, error_fragment: str) -> None:
    with pytest.raises(proxy.TokenFetchError, match=error_fragment):
        proxy.validate_agent_identity_token(bad_token)


def test_agent_identity_mode_caches_per_service_and_forwards_run_context() -> None:
    now = [1000.0]
    mds_calls: list[str] = []
    upstream_received: list[dict[str, Any]] = []

    class FakeGkeMetadataHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            qs = proxy.urllib.parse.parse_qs(proxy.urllib.parse.urlsplit(self.path).query)
            aud = qs["audience"][0]
            mds_calls.append(aud)
            tok = _org_spiffe_jwt(exp=now[0] + 3600, aud=aud, sa=f"fa-ec-bld-dev-{len(mds_calls)}").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(tok)))
            self.end_headers()
            self.wfile.write(tok)

    class FakeEnvoyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            upstream_received.append({k.lower(): v for k, v in self.headers.items()})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    mds = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGkeMetadataHandler)
    upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeEnvoyHandler)
    threading.Thread(target=mds.serve_forever, daemon=True).start()
    threading.Thread(target=upstream.serve_forever, daemon=True).start()

    cfg = proxy.ProxyConfig.from_env(
        {
            **ROOT_ENV,
            "ESMERALDA_MCP_PROXY_PORT": "0",
            "ESMERALDA_UPSTREAM_SCHEME": "http",
            "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
            "GCE_METADATA_HOST": f"127.0.0.1:{mds.server_port}",
        }
    )
    cache = proxy.OidcTokenCache(
        lambda aud: proxy.fetch_agent_identity_id_token(aud, metadata_host=cfg.metadata_host),
        refresh_margin_seconds=300,
        clock=lambda: now[0],
    )
    proxy_srv = proxy.MCPOidcProxyServer(
        cfg,
        token_cache=cache,
        connection_factory=lambda _h, _p, timeout, _ctx: http.client.HTTPConnection(
            "127.0.0.1", port=upstream.server_port, timeout=timeout
        ),
    )
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
    try:
        for step_time, path in (
            (1000.0, "/knowledge-base/mcp"),
            (4299.0, "/knowledge-base/mcp"),
            (4300.0, "/knowledge-base/mcp"),
            (4300.0, "/orders/mcp"),
        ):
            now[0] = step_time
            conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
            conn.request("POST", path, body=b"{}", headers={"Content-Type": "application/json"})
            assert conn.getresponse().status == 200
            conn.close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        mds.shutdown()
        mds.server_close()
        upstream.shutdown()
        upstream.server_close()

    assert mds_calls == [
        "http://knowledge-base.esmeralda.internal",
        "http://knowledge-base.esmeralda.internal",
        "http://orders.esmeralda.internal",
    ]
    assert upstream_received[0]["authorization"] == upstream_received[1]["authorization"]
    assert upstream_received[2]["authorization"] != upstream_received[0]["authorization"]
    assert upstream_received[0]["x-esmeralda-billed-team"] == "esmeralda-contributors"
    assert upstream_received[0]["x-esmeralda-root-run"] == AGENT_ID
    assert upstream_received[0]["x-esmeralda-run"] == LAUNCH_ID
    assert upstream_received[0]["traceparent"].split("-")[1] == proxy.RunContext.from_env(ROOT_ENV).trace_id


def test_agent_identity_mode_returns_502_when_metadata_returns_gsa_or_bound_token() -> None:
    bad_tokens = [
        _make_jwt(
            {
                "iss": "https://accounts.google.com",
                "sub": "1144556677889900",
                "email": "fa-ec-bld-dev@example.iam.gserviceaccount.com",
                "email_verified": True,
                "exp": time.time() + 3600,
            }
        ),
        _org_spiffe_jwt(exp=time.time() + 3600, extra={"cnf": {"x5t#S256": "bound-fp"}}),
    ]

    class BadMetadataHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_GET(self) -> None:  # noqa: N802
            body = bad_tokens.pop(0).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    mds = http.server.ThreadingHTTPServer(("127.0.0.1", 0), BadMetadataHandler)
    threading.Thread(target=mds.serve_forever, daemon=True).start()
    cfg = proxy.ProxyConfig.from_env(
        {
            "ESMERALDA_MCP_PROXY_PORT": "0",
            "ESMERALDA_UPSTREAM_SCHEME": "http",
            "ESMERALDA_ID_TOKEN_MODE": "agent-identity",
            "GCE_METADATA_HOST": f"127.0.0.1:{mds.server_port}",
        }
    )
    proxy_srv = proxy.MCPOidcProxyServer(cfg)
    threading.Thread(target=proxy_srv.serve_forever, daemon=True).start()
    try:
        for _ in range(2):
            conn = http.client.HTTPConnection("127.0.0.1", proxy_srv.server_port, timeout=5)
            conn.request("POST", "/orders/mcp", body=b"{}")
            resp = conn.getresponse()
            assert resp.status == 502
            assert json.loads(resp.read()) == {"error": "token_fetch_failed", "service": "orders"}
            conn.close()
    finally:
        proxy_srv.shutdown()
        proxy_srv.server_close()
        mds.shutdown()
        mds.server_close()
