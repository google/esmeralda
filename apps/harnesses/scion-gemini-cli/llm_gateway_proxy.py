#!/usr/bin/env python3
"""Localhost auth-swap reverse proxy for Esmeralda's LLM gateway.

Listens on ``127.0.0.1:8787`` (configured via ``GOOGLE_VERTEX_BASE_URL``),
replaces the incoming OAuth2 bearer token with a cached Google OIDC ID token
scoped to the configured gateway audience, normalizes the Vertex AI request
path under the gateway base prefix, and streams responses unbuffered.

All runtime configuration is supplied via environment variables:
  - ESMERALDA_LLM_GATEWAY_URL: Upstream gateway base URL
    (default: ``https://apigee.esmeralda.internal/llm``).
  - ESMERALDA_LLM_GATEWAY_AUDIENCE: OIDC token audience
    (default: ``<scheme>://<host>`` derived from ``ESMERALDA_LLM_GATEWAY_URL``).
  - ESMERALDA_CA_CERT_PATH: Optional path to a PEM CA bundle for upstream TLS.
    Falls back to ``/etc/esmeralda/internal-ca.pem`` if present, else system CAs.
  - ESMERALDA_PROXY_HOST: Bind address (default: ``127.0.0.1``).
  - ESMERALDA_PROXY_PORT: Bind port (default: ``8787``).
  - ESMERALDA_IMPERSONATE_SA: Optional service account email to impersonate via
    IAM Credentials ``generateIdToken``.
  - ESMERALDA_STATIC_ID_TOKEN: Optional static bearer token for local testing
    outside GCE/Scion metadata environments.
  - GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION: Optional defaults used when
    the client omits ``/projects/<p>/locations/<l>`` from the Vertex AI path.
"""

from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import re
import socketserver
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Callable

DEFAULT_GATEWAY_URL = "https://apigee.esmeralda.internal/llm"
DEFAULT_CA_CERT_PATH = "/etc/esmeralda/internal-ca.pem"
DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 8787
DEFAULT_LOCATION = "global"
DEFAULT_TOKEN_TTL_SECS = 45 * 60
DEFAULT_REFRESH_MARGIN_SECS = 5 * 60

METADATA_BASE_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default"

HOP_BY_HOP_REQUEST_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "authorization",
        "accept-encoding",
        "content-length",
    }
)

HOP_BY_HOP_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
    }
)

_UNSCOPED_VERTEX_RE = re.compile(r"^/(v1(?:beta1)?)/(publishers/google/.*|models/.*)$")


@dataclass(frozen=True)
class ProxyConfig:
    """Runtime configuration for the localhost LLM gateway proxy."""

    gateway_url: str = DEFAULT_GATEWAY_URL
    audience: str = ""
    ca_cert_path: str = ""
    listen_host: str = DEFAULT_PROXY_HOST
    listen_port: int = DEFAULT_PROXY_PORT
    impersonate_sa: str = ""
    static_id_token: str = ""
    default_project: str = ""
    default_location: str = DEFAULT_LOCATION
    upstream_timeout_secs: float = 180.0
    token_ttl_secs: float = DEFAULT_TOKEN_TTL_SECS
    refresh_margin_secs: float = DEFAULT_REFRESH_MARGIN_SECS

    @property
    def parsed_gateway(self) -> urllib.parse.SplitResult:
        return urllib.parse.urlsplit(self.gateway_url)

    @property
    def upstream_scheme(self) -> str:
        return (self.parsed_gateway.scheme or "https").lower()

    @property
    def upstream_host(self) -> str:
        host = self.parsed_gateway.hostname
        if not host:
            raise ValueError(f"Invalid ESMERALDA_LLM_GATEWAY_URL: {self.gateway_url!r}")
        return host

    @property
    def upstream_port(self) -> int:
        if self.parsed_gateway.port is not None:
            return self.parsed_gateway.port
        return 443 if self.upstream_scheme == "https" else 80

    @property
    def upstream_base_path(self) -> str:
        return self.parsed_gateway.path.rstrip("/")

    @property
    def effective_audience(self) -> str:
        if self.audience:
            return self.audience
        return f"{self.upstream_scheme}://{self.upstream_host}"

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> ProxyConfig:
        source = os.environ if env is None else env
        gateway_url = source.get("ESMERALDA_LLM_GATEWAY_URL", "").strip() or DEFAULT_GATEWAY_URL
        audience = source.get("ESMERALDA_LLM_GATEWAY_AUDIENCE", "").strip()
        ca_cert_path = source.get("ESMERALDA_CA_CERT_PATH", "").strip()
        if not ca_cert_path and os.path.isfile(DEFAULT_CA_CERT_PATH):
            ca_cert_path = DEFAULT_CA_CERT_PATH
        listen_host = source.get("ESMERALDA_PROXY_HOST", "").strip() or DEFAULT_PROXY_HOST
        listen_port = int(source.get("ESMERALDA_PROXY_PORT", "").strip() or str(DEFAULT_PROXY_PORT))
        impersonate_sa = source.get("ESMERALDA_IMPERSONATE_SA", "").strip()
        static_id_token = source.get("ESMERALDA_STATIC_ID_TOKEN", "").strip()
        default_project = source.get("GOOGLE_CLOUD_PROJECT", "").strip()
        default_location = source.get("GOOGLE_CLOUD_LOCATION", "").strip() or DEFAULT_LOCATION
        return cls(
            gateway_url=gateway_url,
            audience=audience,
            ca_cert_path=ca_cert_path,
            listen_host=listen_host,
            listen_port=listen_port,
            impersonate_sa=impersonate_sa,
            static_id_token=static_id_token,
            default_project=default_project,
            default_location=default_location,
        )


def extract_jwt_expiry(token: str) -> float | None:
    """Return the numeric ``exp`` claim from a JWT, or ``None`` if unavailable."""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8"))
    except Exception:
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)):
        return float(exp)
    return None


def fetch_metadata_id_token(audience: str, impersonate_sa: str = "") -> str:
    """Fetch a Google OIDC ID token from the GCE/Scion metadata server."""
    if impersonate_sa:
        token_req = urllib.request.Request(
            f"{METADATA_BASE_URL}/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with urllib.request.urlopen(token_req, timeout=10) as resp:
            access_token = json.loads(resp.read().decode("utf-8"))["access_token"]
        iam_url = (
            f"https://iamcredentials.googleapis.com/v1/projects/-/"
            f"serviceAccounts/{urllib.parse.quote(impersonate_sa, safe='@.-_')}:generateIdToken"
        )
        body = json.dumps({"audience": audience, "includeEmail": True}).encode("utf-8")
        iam_req = urllib.request.Request(
            iam_url,
            data=body,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(iam_req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))["token"].strip()

    query = urllib.parse.urlencode({"audience": audience, "format": "full"})
    req = urllib.request.Request(
        f"{METADATA_BASE_URL}/identity?{query}",
        headers={"Metadata-Flavor": "Google"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.read().decode("utf-8").strip()


class TokenProvider:
    """Thread-safe OIDC ID token cache with pre-expiry refresh."""

    def __init__(
        self,
        config: ProxyConfig,
        fetcher: Callable[[str, str], str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._fetcher = fetcher or fetch_metadata_id_token
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._cached_token = ""
        self._refresh_at = 0.0

    def get_token(self) -> str:
        if self._config.static_id_token:
            return self._config.static_id_token

        now = self._clock()
        with self._lock:
            if self._cached_token and now < self._refresh_at:
                return self._cached_token

            token = self._fetcher(self._config.effective_audience, self._config.impersonate_sa)
            exp = extract_jwt_expiry(token)
            if exp is not None:
                refresh_at = exp - self._config.refresh_margin_secs
            else:
                refresh_at = now + self._config.token_ttl_secs

            self._cached_token = token
            self._refresh_at = refresh_at
            return token


def rewrite_path(
    raw_path: str,
    base_path: str = "/llm",
    default_project: str = "",
    default_location: str = DEFAULT_LOCATION,
) -> str:
    """Normalize a Vertex AI request path and prefix it with ``base_path``.

    Preserves the query string (including ``?alt=sse``) verbatim and is
    idempotent if ``base_path`` is already present.
    """
    path, sep, query = raw_path.partition("?")
    normalized_base = base_path.rstrip("/")

    if normalized_base and (path == normalized_base or path.startswith(normalized_base + "/")):
        path = path[len(normalized_base) :] or "/"

    if not path.startswith("/"):
        path = "/" + path

    if default_project and "/projects/" not in path:
        match = _UNSCOPED_VERTEX_RE.match(path)
        if match:
            ver, tail = match.group(1), match.group(2)
            if tail.startswith("models/"):
                tail = f"publishers/google/{tail}"
            path = f"/{ver}/projects/{default_project}/locations/{default_location}/{tail}"

    rewritten = f"{normalized_base}{path}" if normalized_base else path
    return f"{rewritten}?{query}" if sep else rewritten


def requests_sse(raw_path: str) -> bool:
    """Return True if the request query string asks for ``alt=sse``."""
    _, _, query = raw_path.partition("?")
    if not query:
        return False
    params = urllib.parse.parse_qs(query, keep_blank_values=True)
    return any(v.lower() == "sse" for v in params.get("alt", []))


def json_payload_to_sse(raw_json: bytes) -> tuple[bytes, int]:
    """Convert a Vertex JSON object or JSON array response into SSE frames."""
    items = json.loads(raw_json.decode("utf-8"))
    if not isinstance(items, list):
        items = [items]
    sse_body = "".join(f"data: {json.dumps(item)}\n\n" for item in items).encode("utf-8")
    return sse_body, len(items)


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _build_ssl_context(ca_cert_path: str) -> ssl.SSLContext:
    if ca_cert_path:
        return ssl.create_default_context(cafile=ca_cert_path)
    return ssl.create_default_context()


def _open_upstream_connection(config: ProxyConfig) -> http.client.HTTPConnection:
    if config.upstream_scheme == "https":
        ctx = _build_ssl_context(config.ca_cert_path)
        return http.client.HTTPSConnection(
            config.upstream_host,
            config.upstream_port,
            context=ctx,
            timeout=config.upstream_timeout_secs,
        )
    return http.client.HTTPConnection(
        config.upstream_host,
        config.upstream_port,
        timeout=config.upstream_timeout_secs,
    )


def make_handler(config: ProxyConfig, token_provider: TokenProvider) -> type[http.server.BaseHTTPRequestHandler]:
    """Create a request handler class bound to ``config`` and ``token_provider``."""

    class ProxyHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: object) -> None:
            sys.stderr.write("[llm-gw-proxy] " + (fmt % args) + "\n")
            sys.stderr.flush()

        def _send_text(self, status: int, body: str) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(encoded)
            self.wfile.flush()

        def _read_request_body(self) -> bytes:
            te = self.headers.get("Transfer-Encoding", "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                while True:
                    line = self.rfile.readline().strip()
                    if not line:
                        break
                    size = int(line.split(b";", 1)[0], 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
                return b"".join(chunks)
            content_length = int(self.headers.get("Content-Length", "0"))
            return self.rfile.read(content_length) if content_length > 0 else b""

        def _proxy(self) -> None:
            if self.command == "GET" and self.path == "/_healthz":
                self._send_text(200, "ok\n")
                return

            body = self._read_request_body()
            target_path = rewrite_path(
                self.path,
                base_path=config.upstream_base_path,
                default_project=config.default_project,
                default_location=config.default_location,
            )

            try:
                token = token_provider.get_token()
            except Exception as exc:
                self.log_message("TOKEN ERROR: %s", exc)
                self._send_text(502, f"Failed to fetch OIDC ID token: {exc}\n")
                return

            fwd_headers: dict[str, str] = {}
            for key, value in self.headers.items():
                if key.lower() in HOP_BY_HOP_REQUEST_HEADERS:
                    continue
                fwd_headers[key] = value
            fwd_headers["Host"] = config.upstream_host
            fwd_headers["Authorization"] = f"Bearer {token}"
            if body:
                fwd_headers["Content-Length"] = str(len(body))

            conn = _open_upstream_connection(config)
            try:
                conn.request(self.command, target_path, body=body, headers=fwd_headers)
                resp = conn.getresponse()
                resp_ct = resp.getheader("Content-Type", "")
                self.log_message(
                    "%s %s -> %s [%d] (req_bytes=%d, ct=%s)",
                    self.command,
                    self.path,
                    target_path,
                    resp.status,
                    len(body),
                    resp_ct,
                )

                # Fallback: if the caller requested ?alt=sse but an upstream proxy
                # returned application/json (e.g. a JSON array), convert to SSE frames.
                if resp.status == 200 and requests_sse(self.path) and "application/json" in resp_ct.lower():
                    raw_json = resp.read()
                    sse_body, count = json_payload_to_sse(raw_json)
                    self.send_response(200, "OK")
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Content-Length", str(len(sse_body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(sse_body)
                    self.wfile.flush()
                    self.log_message(
                        "DONE %s: converted %d JSON items -> %d SSE bytes",
                        target_path,
                        count,
                        len(sse_body),
                    )
                    return

                self.send_response(resp.status, resp.reason)
                is_chunked = False
                has_length = False
                for key, value in resp.getheaders():
                    kl = key.lower()
                    if kl in HOP_BY_HOP_RESPONSE_HEADERS:
                        continue
                    if kl == "transfer-encoding" and "chunked" in value.lower():
                        is_chunked = True
                        continue
                    if kl == "content-length":
                        has_length = True
                    self.send_header(key, value)

                if not has_length:
                    self.send_header("Transfer-Encoding", "chunked")
                    is_chunked = True
                self.send_header("Connection", "close")
                self.end_headers()

                total_resp = 0
                if is_chunked:
                    while True:
                        chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
                        if not chunk:
                            break
                        total_resp += len(chunk)
                        self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                else:
                    while True:
                        chunk = resp.read(16384)
                        if not chunk:
                            break
                        total_resp += len(chunk)
                        self.wfile.write(chunk)
                        self.wfile.flush()
                self.log_message("DONE %s: resp_bytes=%d", target_path, total_resp)
            except Exception as exc:
                self.log_message("UPSTREAM ERROR for %s: %s", target_path, exc)
                try:
                    self._send_text(502, f"Upstream error: {exc}\n")
                except Exception:
                    pass
            finally:
                conn.close()

        do_GET = _proxy
        do_POST = _proxy
        do_PUT = _proxy
        do_DELETE = _proxy
        do_PATCH = _proxy

    return ProxyHandler


def create_server(
    config: ProxyConfig,
    token_provider: TokenProvider | None = None,
) -> ThreadingHTTPServer:
    """Instantiate the localhost proxy server without starting the serve loop."""
    provider = token_provider or TokenProvider(config)
    handler = make_handler(config, provider)
    return ThreadingHTTPServer((config.listen_host, config.listen_port), handler)


def main() -> None:
    config = ProxyConfig.from_env()
    server = create_server(config)
    ca_display = config.ca_cert_path or "system-default"
    sys.stderr.write(
        f"[llm-gw-proxy] Listening on http://{config.listen_host}:{config.listen_port} "
        f"-> {config.gateway_url} (aud={config.effective_audience}, CA={ca_display})\n"
    )
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
