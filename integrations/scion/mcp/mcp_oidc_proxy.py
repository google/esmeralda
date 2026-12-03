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

"""Localhost OIDC auth-injecting proxy for Scion-to-Envoy Streamable HTTP MCP calls.

Runs inside a Scion agent container on ``127.0.0.1:<port>`` (default ``8788``) so harnesses
such as Gemini CLI can connect to Esmeralda's internal MCP servers over plain localhost HTTP
while this proxy handles:

* Per-service routing: ``/<service>/mcp`` -> ``https://<service>.<domain>/mcp``
* Internal CA verification via ``ESMERALDA_CA_CERT_PATH`` (or ``ESMERALDA_CA_CERT``)
* Per-target-audience OIDC ID tokens (``format=full``, ``aud = https://<service>.<domain>``)
  fetched from the GCE/Scion/GKE metadata server and cached with JWT ``exp``-aware pre-expiry
  refresh, supporting both ``ESMERALDA_ID_TOKEN_MODE=metadata`` (default; VM GSA tokens, optional
  ``ESMERALDA_IMPERSONATE_SA``) and ``ESMERALDA_ID_TOKEN_MODE=agent-identity`` (GKE Agent Identity
  unbound SPIFFE JWTs verified fail-closed)
* Run origin header injection for agent factory chargeback (``X-Esmeralda-Billed-Team``,
  ``X-Esmeralda-Cost-Center``, ``X-Esmeralda-Run``, ``X-Esmeralda-Root-Run``, ``X-Esmeralda-Origin``
  ...), computed once at start from the Scion and ``ESMERALDA_*`` environment (see :class:`RunContext`),
  plus a W3C ``traceparent`` with the run's trace id
* Unbuffered SSE and Streamable HTTP chunked response passthrough

Standard library only — zero third-party dependencies.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import http.server
import json
import logging
import os
import re
import signal
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("esmeralda.scion.mcp_proxy")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8788
DEFAULT_DOMAIN = "esmeralda.internal"
DEFAULT_UPSTREAM_SCHEME = "https"
DEFAULT_UPSTREAM_PORT = 443
DEFAULT_METADATA_HOST = "metadata.google.internal"
DEFAULT_REFRESH_MARGIN_SECONDS = 300
DEFAULT_FALLBACK_TTL_SECONDS = 60
DEFAULT_METADATA_TIMEOUT_SECONDS = 5.0
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 300.0
DEFAULT_STREAM_CHUNK_SIZE = 8192

ID_TOKEN_MODE_METADATA = "metadata"
ID_TOKEN_MODE_AGENT_IDENTITY = "agent-identity"
VALID_ID_TOKEN_MODES = frozenset({ID_TOKEN_MODE_METADATA, ID_TOKEN_MODE_AGENT_IDENTITY})

_AGENT_IDENTITY_SPIFFE_RE = re.compile(
    r"^spiffe://(agents\.global\.(org|proj)-([0-9]+)\.system\.id\.goog)/.+$"
)
_AGENT_IDENTITY_ISSUER_RE = re.compile(
    r"^https://sts\.googleapis\.com/v1/(organizations|projects)/([0-9]+)/locations/global/workloadIdentityPools/"
    r"(agents\.global\.(org|proj)-([0-9]+)\.system\.id\.goog)$"
)

_DIRECT_METADATA_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# Strict RFC 1123 DNS label: lowercase alphanumeric and internal hyphens, 1..63 chars.
SERVICE_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# Hop-by-hop headers that must not be forwarded between client and upstream (RFC 9110 §7.6.1).
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


class ProxyConfigError(ValueError):
    """Raised when proxy configuration is invalid."""


class TokenFetchError(RuntimeError):
    """Raised when an OIDC ID token cannot be fetched from the metadata server."""


# ---- BEGIN run origin (shared) -----------------------------------------------------------------
# This block is byte-identical in integrations/scion/mcp/mcp_oidc_proxy.py (MCP calls) and
# apps/harnesses/scion-gemini-cli/llm_gateway_proxy.py (model calls); tests/guards/
# test_run_origin_copies.py fails when they differ. Edit one, copy it over the other.
#
# Every upstream request carries the run's origin, so the gateway can record who pays for it and
# which run tree it belongs to. The gateways never trust the payer header: they check it against the
# team of the verified service account (catalog principal_teams) and strip the run headers before
# the request goes further (Envoy keeps X-Esmeralda-Cost-Center: the MCP caller guard reads it).
# Every request of a run also carries a W3C traceparent whose trace id is derived from the run id,
# so the gateways record the same trace_id for a run's model and tool calls.
# See docs/src/5-integrations/scion-factory.md, "Run origin and chargeback".

_run_logger = logging.getLogger("esmeralda.scion.run_origin")

ROOT_CONTEXT_ENV = "ESMERALDA_ROOT_CONTEXT"

# W3C trace context headers: the proxy replaces the caller's with the run's trace.
TRACE_HEADERS: frozenset[str] = frozenset({"traceparent", "tracestate"})

# RunContext field -> upstream header.
RUN_HEADERS: tuple[tuple[str, str], ...] = (
    ("billed_team", "X-Esmeralda-Billed-Team"),
    ("cost_center", "X-Esmeralda-Cost-Center"),
    ("scion_project", "X-Esmeralda-Scion-Project"),
    ("origin", "X-Esmeralda-Origin"),
    ("initiated_by", "X-Esmeralda-Initiated-By"),
    ("root_run", "X-Esmeralda-Root-Run"),
    ("run", "X-Esmeralda-Run"),
    ("parent_run", "X-Esmeralda-Parent-Run"),
    ("agent", "X-Esmeralda-Agent"),
    ("issue", "X-Esmeralda-Issue"),
)

# Fields a child run inherits from its root through ESMERALDA_ROOT_CONTEXT (plus parent_run).
INHERITED_FIELDS: tuple[str, ...] = ("billed_team", "cost_center", "origin", "initiated_by", "root_run", "issue")

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ORIGIN_RE = re.compile(r"^(ui|cli|api|schedule|trigger(:[a-z0-9][a-z0-9_.-]{0,62})?)$")
_ISSUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,127}$")
# Printable ASCII only: the value travels in an HTTP header.
_INITIATOR_RE = re.compile(r"^[\x21-\x7e][\x20-\x7e]{0,255}$")

_RUN_FIELD_PATTERNS: dict[str, re.Pattern[str]] = {
    "billed_team": _NAME_RE,
    "cost_center": _NAME_RE,
    "scion_project": _RUN_ID_RE,
    "origin": _ORIGIN_RE,
    "initiated_by": _INITIATOR_RE,
    "root_run": _RUN_ID_RE,
    "run": _RUN_ID_RE,
    "parent_run": _RUN_ID_RE,
    "agent": _NAME_RE,
    "issue": _ISSUE_RE,
}


def _valid(field: str, value: object) -> str | None:
    """Return ``value`` stripped when it matches the field's contract pattern, else ``None``."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and _RUN_FIELD_PATTERNS[field].fullmatch(value) else None


def decode_root_context(raw: str) -> dict[str, str]:
    """Decode ``ESMERALDA_ROOT_CONTEXT`` (base64url JSON object); invalid fields are dropped.

    Never raises: a malformed context means "no inherited values", so the run reports itself as a root.
    """
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        decoded = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        _run_logger.warning("Ignoring malformed %s", ROOT_CONTEXT_ENV)
        return {}
    if not isinstance(decoded, dict):
        return {}
    out: dict[str, str] = {}
    for field in (*INHERITED_FIELDS, "parent_run"):
        value = _valid(field, decoded.get(field))
        if value is not None:
            out[field] = value
    return out


def derive_origin(env: Mapping[str, str]) -> str:
    """What started the root run: trigger[:<source>], schedule, api, cli or ui (design: section 3)."""
    explicit = env.get("ESMERALDA_ORIGIN", "").strip().lower()
    if env.get("SCION_TRIGGER_ID", "").strip():
        source = env.get("ESMERALDA_TRIGGER_SOURCE", "").strip().lower()
        origin = f"trigger:{source}" if source else "trigger"
        return origin if _ORIGIN_RE.fullmatch(origin) else "trigger"
    if explicit == "schedule":
        return "schedule"
    if env.get("SCION_CREATOR", "").strip().lower().endswith(".gserviceaccount.com"):
        return "api"
    if explicit == "cli":
        return "cli"
    return "ui"


@dataclass(frozen=True)
class RunContext:
    """The run origin a Scion agent's proxy sends with every upstream request.

    Root runs compute it from the Scion broker's environment (``SCION_AGENT_ID``, ``SCION_LAUNCH_ID``,
    ``SCION_PROJECT_ID``, ``SCION_CREATOR``, ``SCION_TRIGGER_ID``) and the project / template
    environment (``ESMERALDA_BILLED_TEAM``, ``ESMERALDA_COST_CENTER`` or ``ESMERALDA_BILLED_COST_CENTER``,
    ``ESMERALDA_AGENT``, ``ESMERALDA_ISSUE``, ``ESMERALDA_ORIGIN``, ``ESMERALDA_TRIGGER_SOURCE``).
    Child runs take the root's payer, origin, initiator, root run and issue from
    ``ESMERALDA_ROOT_CONTEXT`` (see :meth:`child_context`), plus their parent's agent id.
    Values that don't match the usage contract are dropped, never sent.
    """

    billed_team: str | None = None
    cost_center: str | None = None
    scion_project: str | None = None
    origin: str | None = None
    initiated_by: str | None = None
    root_run: str | None = None
    run: str | None = None
    parent_run: str | None = None
    agent: str | None = None
    issue: str | None = None
    # This agent's own Scion id: the parent_run its children report. Not sent as a header.
    agent_id: str | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> RunContext:
        env = os.environ if environ is None else environ
        agent_id = _valid("run", env.get("SCION_AGENT_ID", ""))
        inherited = decode_root_context(env.get(ROOT_CONTEXT_ENV, ""))
        is_run = agent_id is not None or bool(inherited)

        creator = env.get("SCION_CREATOR", "").strip()
        trigger_id = env.get("SCION_TRIGGER_ID", "").strip()
        schedule = env.get("ESMERALDA_SCHEDULE", "").strip()
        initiator = creator or (f"trigger:{trigger_id}" if trigger_id else "") or (f"schedule:{schedule}" if schedule else "")

        values: dict[str, str | None] = {
            "billed_team": env.get("ESMERALDA_BILLED_TEAM", ""),
            "cost_center": env.get("ESMERALDA_COST_CENTER", "").strip() or env.get("ESMERALDA_BILLED_COST_CENTER", ""),
            "scion_project": env.get("SCION_PROJECT_ID", ""),
            "origin": derive_origin(env) if is_run else None,
            "initiated_by": initiator if is_run else None,
            "root_run": agent_id,
            "run": _valid("run", env.get("SCION_LAUNCH_ID", "")) or agent_id,
            "parent_run": None,
            "agent": env.get("ESMERALDA_AGENT", ""),
            "issue": env.get("ESMERALDA_ISSUE", ""),
        }
        values.update(inherited)
        clean = {field: _valid(field, value) for field, value in values.items()}
        return cls(**clean, agent_id=agent_id)

    def headers(self) -> dict[str, str]:
        """The upstream headers for this run (only fields that are set)."""
        return {header: value for field, header in RUN_HEADERS if (value := getattr(self, field))}

    def child_context(self) -> str:
        """``ESMERALDA_ROOT_CONTEXT`` for a child this agent starts (passed by :meth:`child_config`)."""
        payload = {field: getattr(self, field) for field in INHERITED_FIELDS if getattr(self, field)}
        if self.agent_id:
            payload["parent_run"] = self.agent_id
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    def child_config(self) -> str:
        """A Scion inline agent config (``scion start ... --config -``) that passes :meth:`child_context`."""
        return json.dumps({"env": {ROOT_CONTEXT_ENV: self.child_context()}}, separators=(",", ":"))

    @property
    def trace_id(self) -> str | None:
        """The run's W3C trace id: 32 lowercase hex characters derived from the run id (``None`` outside a run)."""
        run = self.run or self.root_run
        if not run:
            return None
        return hashlib.sha256(f"esmeralda-run/{run}".encode("utf-8")).hexdigest()[:32]

    def traceparent(self) -> str | None:
        """A W3C ``traceparent`` for one upstream request: the run's trace id and a fresh parent span id."""
        trace_id = self.trace_id
        if trace_id is None:
            return None
        span_id = "0" * 16
        while span_id == "0" * 16:
            span_id = os.urandom(8).hex()
        return f"00-{trace_id}-{span_id}-01"

    def apply(self, headers: dict[str, str]) -> dict[str, str]:
        """Put this run's headers on an upstream request (``headers`` is changed in place and returned).

        The proxy owns ``X-Esmeralda-*``: any copy already in ``headers`` is removed first, so the agent
        can't add or override run origin headers. Inside a run the caller's trace context is replaced
        by the run's ``traceparent``; outside one (no run id) it is left as it is.
        """
        traceparent = self.traceparent()
        for name in list(headers):
            lower = name.lower()
            if lower.startswith("x-esmeralda-") or (traceparent and lower in TRACE_HEADERS):
                del headers[name]
        headers.update(self.headers())
        if traceparent:
            headers["traceparent"] = traceparent
        return headers


# ---- END run origin (shared) -------------------------------------------------------------------


@dataclass(frozen=True)
class ProxyConfig:
    """Runtime configuration for :class:`MCPOidcProxyServer`."""

    listen_host: str = DEFAULT_HOST
    listen_port: int = DEFAULT_PORT
    internal_domain: str = DEFAULT_DOMAIN
    upstream_scheme: str = DEFAULT_UPSTREAM_SCHEME
    upstream_port: int = DEFAULT_UPSTREAM_PORT
    ca_cert_path: str | None = None
    metadata_host: str = DEFAULT_METADATA_HOST
    metadata_timeout: float = DEFAULT_METADATA_TIMEOUT_SECONDS
    upstream_timeout: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS
    refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS
    id_token_mode: str = ID_TOKEN_MODE_METADATA
    impersonate_sa: str = ""
    billed_team: str | None = None
    cost_center: str | None = None
    allowed_services: frozenset[str] | None = None
    run_context: RunContext | None = None

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ProxyConfig:
        env = os.environ if environ is None else environ

        port_raw = env.get("ESMERALDA_MCP_PROXY_PORT", "").strip()
        listen_port = int(port_raw) if port_raw else DEFAULT_PORT
        if not (0 <= listen_port <= 65535):
            raise ProxyConfigError(f"ESMERALDA_MCP_PROXY_PORT out of range: {listen_port}")

        domain = env.get("ESMERALDA_INTERNAL_DOMAIN", "").strip().strip(".") or DEFAULT_DOMAIN
        scheme = env.get("ESMERALDA_UPSTREAM_SCHEME", "").strip().lower() or DEFAULT_UPSTREAM_SCHEME
        if scheme not in ("https", "http"):
            raise ProxyConfigError(f"ESMERALDA_UPSTREAM_SCHEME must be 'https' or 'http', got {scheme!r}")

        up_port_raw = env.get("ESMERALDA_UPSTREAM_PORT", "").strip()
        upstream_port = int(up_port_raw) if up_port_raw else (443 if scheme == "https" else 80)

        ca_cert_path = (
            env.get("ESMERALDA_CA_CERT_PATH", "").strip()
            or env.get("ESMERALDA_CA_CERT", "").strip()
            or None
        )
        metadata_host = (
            env.get("ESMERALDA_METADATA_HOST", "").strip()
            or env.get("GCE_METADATA_HOST", "").strip()
            or env.get("GCE_METADATA_ROOT", "").strip()
            or DEFAULT_METADATA_HOST
        )

        id_token_mode = env.get("ESMERALDA_ID_TOKEN_MODE", "").strip().lower() or ID_TOKEN_MODE_METADATA
        if id_token_mode not in VALID_ID_TOKEN_MODES:
            raise ProxyConfigError(
                f"Invalid ESMERALDA_ID_TOKEN_MODE {id_token_mode!r}; expected one of {sorted(VALID_ID_TOKEN_MODES)}"
            )
        impersonate_sa = env.get("ESMERALDA_IMPERSONATE_SA", "").strip()
        if id_token_mode == ID_TOKEN_MODE_AGENT_IDENTITY and impersonate_sa:
            raise ProxyConfigError(
                "ESMERALDA_IMPERSONATE_SA cannot be used with ESMERALDA_ID_TOKEN_MODE=agent-identity "
                "(Agent Identity tokens are non-impersonable)."
            )

        margin_raw = env.get("ESMERALDA_TOKEN_REFRESH_MARGIN_SECONDS", "").strip()
        refresh_margin = int(margin_raw) if margin_raw else DEFAULT_REFRESH_MARGIN_SECONDS
        if refresh_margin < 0:
            raise ProxyConfigError("ESMERALDA_TOKEN_REFRESH_MARGIN_SECONDS must be >= 0")

        timeout_raw = env.get("ESMERALDA_UPSTREAM_TIMEOUT_SECONDS", "").strip()
        upstream_timeout = float(timeout_raw) if timeout_raw else DEFAULT_UPSTREAM_TIMEOUT_SECONDS

        billed_team = env.get("ESMERALDA_BILLED_TEAM", "").strip() or None
        cost_center = (
            env.get("ESMERALDA_COST_CENTER", "").strip() or env.get("ESMERALDA_BILLED_COST_CENTER", "").strip() or None
        )

        allowed_raw = env.get("ESMERALDA_MCP_ALLOWED_SERVICES", "").strip()
        allowed_services: frozenset[str] | None = None
        if allowed_raw:
            parsed = []
            for item in allowed_raw.split(","):
                name = item.strip()
                if not name:
                    continue
                if not is_valid_service_name(name):
                    raise ProxyConfigError(f"Invalid service name in ESMERALDA_MCP_ALLOWED_SERVICES: {name!r}")
                parsed.append(name)
            allowed_services = frozenset(parsed)

        return cls(
            listen_host=DEFAULT_HOST,
            listen_port=listen_port,
            internal_domain=domain,
            upstream_scheme=scheme,
            upstream_port=upstream_port,
            ca_cert_path=ca_cert_path,
            metadata_host=metadata_host,
            upstream_timeout=upstream_timeout,
            refresh_margin_seconds=refresh_margin,
            id_token_mode=id_token_mode,
            impersonate_sa=impersonate_sa,
            billed_team=billed_team,
            cost_center=cost_center,
            allowed_services=allowed_services,
            run_context=RunContext.from_env(env),
        )

    def audience_for(self, service: str) -> str:
        """Return the OIDC ID token audience for ``service`` (origin without default port)."""
        host = f"{service}.{self.internal_domain}"
        default_port = 443 if self.upstream_scheme == "https" else 80
        if self.upstream_port != default_port:
            return f"{self.upstream_scheme}://{host}:{self.upstream_port}"
        return f"{self.upstream_scheme}://{host}"

    def upstream_host_header(self, service: str) -> str:
        host = f"{service}.{self.internal_domain}"
        default_port = 443 if self.upstream_scheme == "https" else 80
        if self.upstream_port != default_port:
            return f"{host}:{self.upstream_port}"
        return host


def is_valid_service_name(name: str) -> bool:
    """Return True iff ``name`` is a valid lowercase RFC 1123 DNS label."""
    return bool(SERVICE_NAME_RE.fullmatch(name))


def parse_mcp_route(raw_path: str) -> tuple[str, str]:
    """Parse ``/<service>/mcp[...][?query]`` into ``(service, upstream_path_with_query)``.

    Raises :class:`ValueError` with a descriptive reason when the path is invalid or uses
    encoded slashes / traversal segments.
    """
    if not raw_path or not raw_path.startswith("/"):
        raise ValueError("Path must start with '/'")

    split = urllib.parse.urlsplit(raw_path)
    path = split.path

    # Reject percent-encoded slashes or backslashes to prevent path confusion.
    lower_path = path.lower()
    if "%2f" in lower_path or "%5c" in lower_path or "\\" in path:
        raise ValueError("Encoded slashes and backslashes are not allowed")

    parts = path.lstrip("/").split("/")
    if len(parts) < 2:
        raise ValueError("Expected path '/<service>/mcp'")

    service = parts[0]
    if not is_valid_service_name(service):
        raise ValueError(f"Invalid service name: {service!r}")

    if parts[1] != "mcp":
        raise ValueError("Expected '/<service>/mcp' route")

    tail_segments = parts[2:]
    if any(seg in ("..", ".") for seg in tail_segments):
        raise ValueError("Dot segments are not allowed in MCP path")

    upstream_path = "/mcp" if not tail_segments else "/mcp/" + "/".join(tail_segments)
    if split.query:
        upstream_path = f"{upstream_path}?{split.query}"
    return service, upstream_path


def decode_jwt_payload(token: str) -> dict[str, Any] | None:
    """Decode an unverified JWT payload object, or return ``None`` if malformed."""
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def extract_jwt_exp(token: str) -> float | None:
    """Extract numeric ``exp`` claim from a JWT without verifying the signature.

    Returns ``None`` if the token is not a 3-segment JWT or lacks a numeric ``exp`` claim.
    """
    parts = token.split(".")
    if len(parts) != 3 or not parts[1]:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def validate_agent_identity_token(token: str) -> None:
    """Fail-closed sanity check that a fetched ID token is an unbound SPIFFE Agent Identity JWT.

    Cryptographic signature and audience verification happen upstream in Cloud Run IAM on Envoy
    and the target MCP service; this check catches misconfigured Pods (for example, missing
    ``MutatingAdmissionPolicy`` annotations causing GKE metadata to return a plain GSA token, or
    an unexpected certificate-bound token that TLS-terminating gateways would reject with 401).
    """
    payload = decode_jwt_payload(token)
    if payload is None:
        raise TokenFetchError("Agent Identity ID token is not a valid JWT.")

    sub = payload.get("sub")
    sub_match = _AGENT_IDENTITY_SPIFFE_RE.fullmatch(sub) if isinstance(sub, str) else None
    if sub_match is None:
        raise TokenFetchError(
            "Expected SPIFFE Agent Identity ID token "
            "(sub=spiffe://agents.global.<org|proj>-<id>.system.id.goog/...), "
            f"got sub={sub!r} (iss={payload.get('iss')!r}); "
            "check MutatingAdmissionPolicy and iam.gke.io/identity annotations."
        )

    iss = payload.get("iss")
    iss_match = _AGENT_IDENTITY_ISSUER_RE.fullmatch(iss) if isinstance(iss, str) else None
    if iss_match is None:
        raise TokenFetchError(
            f"Expected Agent Identity STS issuer (https://sts.googleapis.com/v1/.../workloadIdentityPools/...), "
            f"got iss={iss!r}."
        )

    sub_td, sub_scope, sub_num = sub_match.group(1), sub_match.group(2), sub_match.group(3)
    iss_scope_word, iss_num, iss_td = iss_match.group(1), iss_match.group(2), iss_match.group(3)
    expected_scope_word = "organizations" if sub_scope == "org" else "projects"
    if iss_td != sub_td or iss_scope_word != expected_scope_word or iss_num != sub_num:
        raise TokenFetchError(
            f"Agent Identity JWT issuer/subject trust-domain mismatch: iss={iss!r}, sub={sub!r}."
        )

    cnf = payload.get("cnf")
    if isinstance(cnf, dict) and cnf.get("x5t#S256"):
        raise TokenFetchError(
            "Agent Identity ID token is certificate-bound (cnf.x5t#S256); "
            "unbound ID tokens are required behind TLS-terminating gateways."
        )


def _metadata_service_account_base(metadata_host: str) -> str:
    base = metadata_host.strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"http://{base}"
    return f"{base}/computeMetadata/v1/instance/service-accounts/default"


def build_metadata_identity_url(metadata_host: str, audience: str) -> str:
    """Build the GCE/Scion/GKE metadata server URL for a full-format OIDC ID token."""
    query = urllib.parse.urlencode({"audience": audience, "format": "full"})
    return f"{_metadata_service_account_base(metadata_host)}/identity?{query}"


def fetch_metadata_id_token(
    audience: str,
    *,
    metadata_host: str = DEFAULT_METADATA_HOST,
    timeout: float = DEFAULT_METADATA_TIMEOUT_SECONDS,
    impersonate_sa: str = "",
) -> str:
    """Fetch a Google OIDC ID token (``format=full``) from the metadata server.

    Bypasses environment ``HTTP_PROXY`` settings because the metadata server is always
    link-local or loopback. When ``impersonate_sa`` is set (``metadata`` mode only),
    exchanges a metadata access token via IAM Credentials ``generateIdToken``.
    """
    if impersonate_sa:
        token_url = f"{_metadata_service_account_base(metadata_host)}/token"
        token_req = urllib.request.Request(token_url, headers={"Metadata-Flavor": "Google"}, method="GET")
        try:
            with _DIRECT_METADATA_OPENER.open(token_req, timeout=timeout) as resp:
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
            with urllib.request.urlopen(iam_req, timeout=max(timeout, 15.0)) as resp:
                token = json.loads(resp.read().decode("utf-8"))["token"].strip()
        except urllib.error.HTTPError as exc:
            raise TokenFetchError(
                f"IAM generateIdToken returned HTTP {exc.code} for audience {audience}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, KeyError, ValueError) as exc:
            raise TokenFetchError(f"Failed to impersonate {impersonate_sa} for audience {audience}: {exc}") from exc
        if not token:
            raise TokenFetchError(f"Empty impersonated ID token for audience {audience}")
        return token

    url = build_metadata_identity_url(metadata_host, audience)
    req = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"}, method="GET")
    try:
        with _DIRECT_METADATA_OPENER.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        raise TokenFetchError(f"Metadata server returned HTTP {exc.code} for audience {audience}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise TokenFetchError(f"Failed to reach metadata server for audience {audience}: {exc}") from exc

    if status != 200 or not body:
        raise TokenFetchError(f"Empty or invalid metadata token response (status={status})")
    return body


def fetch_agent_identity_id_token(
    audience: str,
    *,
    metadata_host: str = DEFAULT_METADATA_HOST,
    timeout: float = DEFAULT_METADATA_TIMEOUT_SECONDS,
    impersonate_sa: str = "",
) -> str:
    """Fetch an unbound GKE Agent Identity (SPIFFE) OIDC ID token from the GKE metadata server.

    Issues a plain ``GET`` bypassing ``HTTP_PROXY`` (never a ``POST`` with a ``certificate_chain``
    body), matching ``google-auth`` ``fetch_id_token_credentials(audience, bind_id_token=False)``
    so GKE returns an unbound JWT suitable for calls traversing Envoy and Cloud Run MCP servers.
    """
    if impersonate_sa:
        raise ProxyConfigError("impersonate_sa is not supported in agent-identity mode.")

    token = fetch_metadata_id_token(
        audience,
        metadata_host=metadata_host,
        timeout=timeout,
    )
    validate_agent_identity_token(token)
    return token


@dataclass(frozen=True)
class _CachedToken:
    token: str
    refresh_at: float


class OidcTokenCache:
    """Thread-safe per-audience OIDC ID token cache with JWT ``exp``-aware pre-expiry refresh."""

    def __init__(
        self,
        fetcher: Callable[[str], str],
        *,
        refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS,
        fallback_ttl_seconds: int = DEFAULT_FALLBACK_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._fetcher = fetcher
        self._refresh_margin = refresh_margin_seconds
        self._fallback_ttl = fallback_ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: dict[str, _CachedToken] = {}

    def get_token(self, audience: str) -> str:
        """Return a valid ID token for ``audience``, refreshing before expiry."""
        now = self._clock()
        with self._lock:
            cached = self._entries.get(audience)
            if cached is not None and now < cached.refresh_at:
                return cached.token

        token = self._fetcher(audience)
        now = self._clock()
        exp = extract_jwt_exp(token)
        if exp is not None:
            refresh_at = exp - self._refresh_margin
        else:
            refresh_at = now + self._fallback_ttl

        with self._lock:
            self._entries[audience] = _CachedToken(token=token, refresh_at=refresh_at)
        return token

    def invalidate(self, audience: str) -> None:
        """Remove a cached token for ``audience``."""
        with self._lock:
            self._entries.pop(audience, None)


def build_ssl_context(ca_cert_path: str | None) -> ssl.SSLContext:
    """Build a TLS client context using Esmeralda's internal CA bundle when configured."""
    if ca_cert_path:
        if not os.path.isfile(ca_cert_path):
            raise ProxyConfigError(f"ESMERALDA_CA_CERT_PATH does not exist: {ca_cert_path}")
        ctx = ssl.create_default_context(cafile=ca_cert_path)
    else:
        ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _connection_header_tokens(headers: Mapping[str, str] | list[tuple[str, str]]) -> set[str]:
    """Return header names nominated as hop-by-hop by any ``Connection`` header."""
    items = headers.items() if isinstance(headers, Mapping) else headers
    extra: set[str] = set()
    for name, value in items:
        if name.lower() == "connection":
            for token in value.split(","):
                tok = token.strip().lower()
                if tok:
                    extra.add(tok)
    return extra


def _read_chunked_body(rfile: Any) -> bytes:
    """Decode an HTTP/1.1 ``Transfer-Encoding: chunked`` request body."""
    chunks: list[bytes] = []
    while True:
        size_line = rfile.readline()
        if not size_line:
            break
        size_token = size_line.split(b";", 1)[0].strip()
        chunk_size = int(size_token, 16)
        if chunk_size == 0:
            # Consume trailing headers until empty line.
            while True:
                trailer = rfile.readline()
                if not trailer or trailer in (b"\r\n", b"\n"):
                    break
            break
        data = rfile.read(chunk_size)
        chunks.append(data)
        # Consume trailing CRLF after chunk payload.
        rfile.read(2)
    return b"".join(chunks)


class MCPOidcProxyServer(http.server.ThreadingHTTPServer):
    """Multi-threaded localhost HTTP/1.1 server that bridges Scion MCP calls to Envoy."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        config: ProxyConfig,
        *,
        token_cache: OidcTokenCache | None = None,
        ssl_context: ssl.SSLContext | None = None,
        connection_factory: Callable[[str, int, float, ssl.SSLContext | None], http.client.HTTPConnection] | None = None,
    ) -> None:
        self.config = config
        if token_cache is not None:
            self.token_cache = token_cache
        elif config.id_token_mode == ID_TOKEN_MODE_AGENT_IDENTITY:
            self.token_cache = OidcTokenCache(
                lambda aud: fetch_agent_identity_id_token(
                    aud,
                    metadata_host=config.metadata_host,
                    timeout=config.metadata_timeout,
                    impersonate_sa=config.impersonate_sa,
                ),
                refresh_margin_seconds=config.refresh_margin_seconds,
            )
        else:
            self.token_cache = OidcTokenCache(
                lambda aud: fetch_metadata_id_token(
                    aud,
                    metadata_host=config.metadata_host,
                    timeout=config.metadata_timeout,
                    impersonate_sa=config.impersonate_sa,
                ),
                refresh_margin_seconds=config.refresh_margin_seconds,
            )
        if ssl_context is not None:
            self.ssl_context: ssl.SSLContext | None = ssl_context
        elif config.upstream_scheme == "https":
            self.ssl_context = build_ssl_context(config.ca_cert_path)
        else:
            self.ssl_context = None
        self._connection_factory = connection_factory
        super().__init__((config.listen_host, config.listen_port), _MCPOidcProxyHandler)

    def open_upstream_connection(self, host: str) -> http.client.HTTPConnection:
        if self._connection_factory is not None:
            return self._connection_factory(host, self.config.upstream_port, self.config.upstream_timeout, self.ssl_context)
        if self.config.upstream_scheme == "https":
            return http.client.HTTPSConnection(
                host,
                port=self.config.upstream_port,
                timeout=self.config.upstream_timeout,
                context=self.ssl_context,
            )
        return http.client.HTTPConnection(
            host,
            port=self.config.upstream_port,
            timeout=self.config.upstream_timeout,
        )


class _MCPOidcProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: MCPOidcProxyServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.info("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:  # noqa: N802
        if self.path in ("/healthz", "/health"):
            self._send_json(200, {"status": "ok"})
            return
        self._proxy_request()

    def do_POST(self) -> None:  # noqa: N802
        self._proxy_request()

    def do_DELETE(self) -> None:  # noqa: N802
        self._proxy_request()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._proxy_request()

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()
        self.close_connection = True

    def _read_request_body(self) -> bytes | None:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return _read_chunked_body(self.rfile)
        length_raw = self.headers.get("Content-Length")
        if length_raw is None:
            return None
        length = int(length_raw)
        if length <= 0:
            return b""
        return self.rfile.read(length)

    def _build_upstream_headers(self, service: str, id_token: str, body: bytes | None) -> dict[str, str]:
        incoming = list(self.headers.items())
        skip = HOP_BY_HOP_HEADERS | _connection_header_tokens(incoming) | {
            "host",
            "authorization",
            "x-serverless-authorization",
            "content-length",
        }
        out: dict[str, str] = {}
        for name, value in incoming:
            # X-Esmeralda-* is the proxy's to set: the agent can't add or override run origin headers.
            if name.lower() in skip or name.lower().startswith("x-esmeralda-"):
                continue
            out[name] = value

        out["Host"] = self.server.config.upstream_host_header(service)
        out["Authorization"] = f"Bearer {id_token}"
        if self.server.config.run_context is not None:
            self.server.config.run_context.apply(out)
        if self.server.config.billed_team:
            out.setdefault("X-Esmeralda-Billed-Team", self.server.config.billed_team)
        if self.server.config.cost_center:
            out.setdefault("X-Esmeralda-Cost-Center", self.server.config.cost_center)
        if body is not None:
            out["Content-Length"] = str(len(body))
        return out

    def _proxy_request(self) -> None:
        try:
            service, upstream_path = parse_mcp_route(self.path)
        except ValueError as exc:
            self._send_json(400, {"error": "invalid_mcp_route", "detail": str(exc)})
            return

        allowed = self.server.config.allowed_services
        if allowed is not None and service not in allowed:
            self._send_json(403, {"error": "service_not_allowed", "service": service})
            return

        try:
            body = self._read_request_body()
        except (ValueError, OSError) as exc:
            self._send_json(400, {"error": "invalid_request_body", "detail": str(exc)})
            return

        audience = self.server.config.audience_for(service)
        try:
            id_token = self.server.token_cache.get_token(audience)
        except TokenFetchError as exc:
            logger.error("Token fetch failed for service=%s: %s", service, exc)
            self._send_json(502, {"error": "token_fetch_failed", "service": service})
            return

        upstream_host = f"{service}.{self.server.config.internal_domain}"
        upstream_headers = self._build_upstream_headers(service, id_token, body)

        conn: http.client.HTTPConnection | None = None
        try:
            conn = self.server.open_upstream_connection(upstream_host)
            conn.request(self.command, upstream_path, body=body, headers=upstream_headers)
            resp = conn.getresponse()
            self._stream_upstream_response(resp)
        except TimeoutError:
            logger.error("Upstream timeout for service=%s path=%s", service, upstream_path)
            self._send_json(504, {"error": "upstream_timeout", "service": service})
        except (http.client.HTTPException, ssl.SSLError, OSError) as exc:
            logger.error("Upstream error for service=%s: %s", service, exc)
            self._send_json(502, {"error": "upstream_error", "service": service})
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def _stream_upstream_response(self, resp: http.client.HTTPResponse) -> None:
        raw_headers = resp.getheaders()
        skip = HOP_BY_HOP_HEADERS | _connection_header_tokens(raw_headers)

        content_type = (resp.getheader("Content-Type") or "").lower()
        content_length = resp.getheader("Content-Length")
        is_sse = "text/event-stream" in content_type
        use_chunked = is_sse or resp.chunked or content_length is None

        self.send_response(resp.status, resp.reason)
        for name, value in raw_headers:
            lower = name.lower()
            if lower in skip:
                continue
            if use_chunked and lower == "content-length":
                continue
            self.send_header(name, value)

        if use_chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        try:
            if use_chunked:
                while True:
                    # read1() returns immediately when bytes arrive from the socket,
                    # preserving low-latency SSE event framing.
                    chunk = resp.read1(DEFAULT_STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            else:
                while True:
                    chunk = resp.read(DEFAULT_STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("Downstream client disconnected during response streaming")


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("ESMERALDA_MCP_PROXY_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if "--print-child-context" in sys.argv[1:]:
        # For a parent: the ESMERALDA_ROOT_CONTEXT value of a child it starts.
        print(RunContext.from_env().child_context())
        return 0
    if "--print-child-config" in sys.argv[1:]:
        # For a parent: python3 mcp_oidc_proxy.py --print-child-config | scion start ... --config -
        print(RunContext.from_env().child_config())
        return 0
    try:
        config = ProxyConfig.from_env()
        server = MCPOidcProxyServer(config)
    except ProxyConfigError as exc:
        logger.error("Configuration error: %s", exc)
        return 2

    def _handle_signal(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d, shutting down", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    logger.info(
        "Esmeralda Scion MCP OIDC proxy listening on http://%s:%d -> %s://*.%s/mcp",
        config.listen_host,
        server.server_port,
        config.upstream_scheme,
        config.internal_domain,
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
