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
  - ESMERALDA_ID_TOKEN_MODE: How to acquire the upstream OIDC ID token:
    ``metadata`` (default; GCE/Scion metadata server GSA ID token, with optional
    ``ESMERALDA_IMPERSONATE_SA``) or ``agent-identity`` (GKE Agent Identity
    unbound SPIFFE ID token from the GKE metadata server, verified fail-closed
    for ``spiffe://`` subject and STS Workload Identity Pool issuer).
  - ESMERALDA_IMPERSONATE_SA: Optional service account email to impersonate via
    IAM Credentials ``generateIdToken`` (``metadata`` mode only).
  - ESMERALDA_STATIC_ID_TOKEN: Optional static bearer token for local testing
    outside GCE/Scion metadata environments.
  - GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION: Optional defaults used when
    the client omits ``/projects/<p>/locations/<l>`` from the Vertex AI path.

Inside a Scion agent every request also carries the run origin headers
(``X-Esmeralda-Billed-Team``, ``X-Esmeralda-Run``, ``X-Esmeralda-Root-Run``, ...)
and a W3C ``traceparent`` with the run's trace id, computed once at start from the
Scion and ``ESMERALDA_*`` environment (see :class:`RunContext`, shared with the
MCP proxy ``integrations/scion/mcp/mcp_oidc_proxy.py``). A parent passes its run
to a child with ``python3 llm_gateway_proxy.py --print-child-config | scion start
... --config -``.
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
import socketserver
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from typing import Callable

DEFAULT_GATEWAY_URL = "https://apigee.esmeralda.internal/llm"
DEFAULT_CA_CERT_PATH = "/etc/esmeralda/internal-ca.pem"
DEFAULT_PROXY_HOST = "127.0.0.1"
DEFAULT_PROXY_PORT = 8787
DEFAULT_LOCATION = "global"
DEFAULT_TOKEN_TTL_SECS = 45 * 60
DEFAULT_REFRESH_MARGIN_SECS = 5 * 60

ID_TOKEN_MODE_METADATA = "metadata"
ID_TOKEN_MODE_AGENT_IDENTITY = "agent-identity"
VALID_ID_TOKEN_MODES = frozenset({ID_TOKEN_MODE_METADATA, ID_TOKEN_MODE_AGENT_IDENTITY})

METADATA_BASE_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default"

_AGENT_IDENTITY_SPIFFE_RE = re.compile(
    r"^spiffe://(agents\.global\.(org|proj)-([0-9]+)\.system\.id\.goog)/.+$"
)
_AGENT_IDENTITY_ISSUER_RE = re.compile(
    r"^https://sts\.googleapis\.com/v1/(organizations|projects)/([0-9]+)/locations/global/workloadIdentityPools/"
    r"(agents\.global\.(org|proj)-([0-9]+)\.system\.id\.goog)$"
)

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

# Antigravity CLI (agy) in Enterprise LLM Gateway mode sends Gemini-API-shaped paths. Vertex AI has
# no v1beta, so these three methods are mapped to the scoped Vertex v1 path the llm-gateway accepts.
_GEMINI_API_RE = re.compile(r"^/v1beta/models/([A-Za-z0-9][A-Za-z0-9._@-]*):(generateContent|streamGenerateContent|countTokens)$")

# agy's model discovery (only used when no model list is configured).
_MODEL_LIST_PATHS = frozenset({"/v1beta/models"})

# agy's client telemetry goes to the gateway in gateway mode. It is acknowledged locally with
# 200 {} and never forwarded; any other /v1internal call (the private Cloud Code API) is refused.
LOCAL_ACK_PATHS = frozenset(
    {
        "/v1internal:recordCodeAssistMetrics",
        "/v1internal:registerInteraction",
        "/v1internal:recordInteraction",
    }
)
_V1INTERNAL_PREFIX = "/v1internal"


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
    """Runtime configuration for the localhost LLM gateway proxy."""

    gateway_url: str = DEFAULT_GATEWAY_URL
    audience: str = ""
    ca_cert_path: str = ""
    listen_host: str = DEFAULT_PROXY_HOST
    listen_port: int = DEFAULT_PROXY_PORT
    id_token_mode: str = ID_TOKEN_MODE_METADATA
    metadata_base_url: str = ""
    impersonate_sa: str = ""
    static_id_token: str = ""
    default_project: str = ""
    default_location: str = DEFAULT_LOCATION
    upstream_timeout_secs: float = 180.0
    token_ttl_secs: float = DEFAULT_TOKEN_TTL_SECS
    refresh_margin_secs: float = DEFAULT_REFRESH_MARGIN_SECS
    run_context: RunContext = dataclass_field(default_factory=RunContext)
    # Models answered locally on agy's GET /v1beta/models (ESMERALDA_LLM_GATEWAY_MODELS, else
    # AGY_LLM_GATEWAY_MODELS). Empty: discovery gets a local 404, never the gateway.
    local_models: tuple[str, ...] = ()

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
        id_token_mode = source.get("ESMERALDA_ID_TOKEN_MODE", "").strip().lower() or ID_TOKEN_MODE_METADATA
        if id_token_mode not in VALID_ID_TOKEN_MODES:
            raise ValueError(
                f"Invalid ESMERALDA_ID_TOKEN_MODE {id_token_mode!r}; expected one of {sorted(VALID_ID_TOKEN_MODES)}"
            )
        impersonate_sa = source.get("ESMERALDA_IMPERSONATE_SA", "").strip()
        if id_token_mode == ID_TOKEN_MODE_AGENT_IDENTITY and impersonate_sa:
            raise ValueError(
                "ESMERALDA_IMPERSONATE_SA cannot be used with ESMERALDA_ID_TOKEN_MODE=agent-identity "
                "(Agent Identity tokens are non-impersonable)."
            )
        metadata_base_url = (
            resolve_metadata_base_url(source)
            if (source.get("GCE_METADATA_HOST", "").strip() or source.get("GCE_METADATA_ROOT", "").strip())
            else ""
        )
        static_id_token = source.get("ESMERALDA_STATIC_ID_TOKEN", "").strip()
        default_project = source.get("GOOGLE_CLOUD_PROJECT", "").strip()
        default_location = source.get("GOOGLE_CLOUD_LOCATION", "").strip() or DEFAULT_LOCATION
        raw_models = source.get("ESMERALDA_LLM_GATEWAY_MODELS", "").strip() or source.get("AGY_LLM_GATEWAY_MODELS", "")
        local_models = tuple(m.strip() for m in raw_models.split(",") if m.strip())
        return cls(
            gateway_url=gateway_url,
            audience=audience,
            ca_cert_path=ca_cert_path,
            listen_host=listen_host,
            listen_port=listen_port,
            id_token_mode=id_token_mode,
            metadata_base_url=metadata_base_url,
            impersonate_sa=impersonate_sa,
            static_id_token=static_id_token,
            default_project=default_project,
            default_location=default_location,
            run_context=RunContext.from_env(source),
            local_models=local_models,
        )


def resolve_metadata_base_url(env: Mapping[str, str] | None = None) -> str:
    """Resolve the GCE/GKE metadata service-account base URL from GCE_METADATA_HOST / GCE_METADATA_ROOT."""
    source = os.environ if env is None else env
    raw_host = source.get("GCE_METADATA_HOST", "").strip() or source.get("GCE_METADATA_ROOT", "").strip()
    if not raw_host:
        return METADATA_BASE_URL
    if "://" in raw_host:
        base = raw_host.rstrip("/")
    else:
        base = f"http://{raw_host.rstrip('/')}"
    return f"{base}/computeMetadata/v1/instance/service-accounts/default"


def decode_jwt_payload(token: str) -> dict[str, object] | None:
    """Decode an unverified JWT payload object, or return ``None`` if malformed."""
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return None
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + padding).decode("utf-8"))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def extract_jwt_expiry(token: str) -> float | None:
    """Return the numeric ``exp`` claim from a JWT, or ``None`` if unavailable."""
    payload = decode_jwt_payload(token)
    if payload is None:
        return None
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def validate_agent_identity_token(token: str) -> None:
    """Fail-closed sanity check that a fetched ID token is an unbound SPIFFE Agent Identity JWT.

    Signature and audience verification happen upstream in Apigee ``VJ-Verify-Caller-Token``;
    this check catches misconfigured Pods (for example, missing ``MutatingAdmissionPolicy``
    annotations causing GKE metadata to return a plain GSA token, or an unexpected
    certificate-bound token that TLS-terminating gateways would reject with 401).
    """
    payload = decode_jwt_payload(token)
    if payload is None:
        raise RuntimeError("Agent Identity ID token is not a valid JWT.")

    sub = payload.get("sub")
    sub_match = _AGENT_IDENTITY_SPIFFE_RE.fullmatch(sub) if isinstance(sub, str) else None
    if sub_match is None:
        raise RuntimeError(
            f"Expected SPIFFE Agent Identity ID token (sub=spiffe://agents.global.<org|proj>-<id>.system.id.goog/...), "
            f"got sub={sub!r} (iss={payload.get('iss')!r}); check MutatingAdmissionPolicy and iam.gke.io/identity annotations."
        )

    iss = payload.get("iss")
    iss_match = _AGENT_IDENTITY_ISSUER_RE.fullmatch(iss) if isinstance(iss, str) else None
    if iss_match is None:
        raise RuntimeError(
            f"Expected Agent Identity STS issuer (https://sts.googleapis.com/v1/.../workloadIdentityPools/...), "
            f"got iss={iss!r}."
        )

    sub_td, sub_scope, sub_num = sub_match.group(1), sub_match.group(2), sub_match.group(3)
    iss_scope_word, iss_num, iss_td = iss_match.group(1), iss_match.group(2), iss_match.group(3)
    expected_scope_word = "organizations" if sub_scope == "org" else "projects"
    if iss_td != sub_td or iss_scope_word != expected_scope_word or iss_num != sub_num:
        raise RuntimeError(
            f"Agent Identity JWT issuer/subject trust-domain mismatch: iss={iss!r}, sub={sub!r}."
        )

    cnf = payload.get("cnf")
    if isinstance(cnf, dict) and cnf.get("x5t#S256"):
        raise RuntimeError(
            "Agent Identity ID token is certificate-bound (cnf.x5t#S256); "
            "unbound ID tokens are required behind TLS-terminating gateways."
        )


_DIRECT_METADATA_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_metadata_id_token(
    audience: str,
    impersonate_sa: str = "",
    *,
    metadata_base_url: str | None = None,
) -> str:
    """Fetch a Google OIDC ID token from the GCE/Scion metadata server."""
    base_url = (metadata_base_url or METADATA_BASE_URL).rstrip("/")
    if impersonate_sa:
        token_req = urllib.request.Request(
            f"{base_url}/token",
            headers={"Metadata-Flavor": "Google"},
        )
        with _DIRECT_METADATA_OPENER.open(token_req, timeout=10) as resp:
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
        f"{base_url}/identity?{query}",
        headers={"Metadata-Flavor": "Google"},
    )
    with _DIRECT_METADATA_OPENER.open(req, timeout=10) as resp:
        return resp.read().decode("utf-8").strip()


def fetch_agent_identity_id_token(
    audience: str,
    impersonate_sa: str = "",
    *,
    metadata_base_url: str | None = None,
) -> str:
    """Fetch an unbound GKE Agent Identity (SPIFFE) OIDC ID token from the GKE metadata server.

    Issues a plain ``GET`` (never a ``POST`` with a ``certificate_chain`` body), matching
    ``google-auth`` ``fetch_id_token_credentials(audience, bind_id_token=False)`` so GKE returns
    an unbound JWT suitable for calls traversing TLS-terminating gateways (entry point + Apigee).
    """
    if impersonate_sa:
        raise ValueError("impersonate_sa is not supported in agent-identity mode.")

    base_url = (metadata_base_url or resolve_metadata_base_url()).rstrip("/")
    query = urllib.parse.urlencode({"audience": audience, "format": "full"})
    req = urllib.request.Request(
        f"{base_url}/identity?{query}",
        headers={"Metadata-Flavor": "Google"},
        method="GET",
    )
    with _DIRECT_METADATA_OPENER.open(req, timeout=10) as resp:
        token = resp.read().decode("utf-8").strip()

    validate_agent_identity_token(token)
    return token


class TokenProvider:
    """Thread-safe OIDC ID token cache with pre-expiry refresh."""

    def __init__(
        self,
        config: ProxyConfig,
        fetcher: Callable[[str, str], str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        if fetcher is not None:
            self._fetcher = fetcher
        elif config.id_token_mode == ID_TOKEN_MODE_AGENT_IDENTITY:
            base = config.metadata_base_url or None
            self._fetcher = lambda aud, imp: fetch_agent_identity_id_token(aud, imp, metadata_base_url=base)
        else:
            base = config.metadata_base_url or None
            self._fetcher = (
                (lambda aud, imp: fetch_metadata_id_token(aud, imp, metadata_base_url=base))
                if base
                else fetch_metadata_id_token
            )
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

    gemini_api = _GEMINI_API_RE.match(path) if default_project else None
    if gemini_api:
        model, method = gemini_api.group(1), gemini_api.group(2)
        path = f"/v1/projects/{default_project}/locations/{default_location}/publishers/google/models/{model}:{method}"
    elif default_project and "/projects/" not in path:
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

        def _send_json(self, status: int, payload: object) -> None:
            encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(encoded)
            self.wfile.flush()

        def _answer_locally(self) -> bool:
            """Answer agy's telemetry and model discovery here; True when the request was handled."""
            path = self.path.partition("?")[0]
            if path in LOCAL_ACK_PATHS:
                self._read_request_body()
                self._send_json(200, {})
                return True
            if path == _V1INTERNAL_PREFIX or path.startswith(_V1INTERNAL_PREFIX + ":") or path.startswith(
                _V1INTERNAL_PREFIX + "/"
            ):
                self._read_request_body()
                self._send_json(404, {"error": {"code": 404, "message": "not served by the local gateway proxy"}})
                return True
            if self.command == "GET" and path in _MODEL_LIST_PATHS:
                if not config.local_models:
                    self._send_json(404, {"error": {"code": 404, "message": "no model list configured"}})
                    return True
                methods = ["generateContent", "streamGenerateContent", "countTokens"]
                models = [
                    {"name": f"models/{m}", "displayName": m, "supportedGenerationMethods": methods}
                    for m in config.local_models
                ]
                self._send_json(200, {"models": models})
                return True
            return False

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
            if self._answer_locally():
                self.log_message("%s %s -> answered locally", self.command, self.path.partition("?")[0])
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
            # Run origin headers and the run's traceparent; drops any X-Esmeralda-* the agent sent.
            config.run_context.apply(fwd_headers)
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
    if "--print-child-context" in sys.argv[1:]:
        # For a parent: the ESMERALDA_ROOT_CONTEXT value of a child it starts.
        print(RunContext.from_env().child_context())
        return
    if "--print-child-config" in sys.argv[1:]:
        # For a parent: python3 llm_gateway_proxy.py --print-child-config | scion start ... --config -
        print(RunContext.from_env().child_config())
        return
    config = ProxyConfig.from_env()
    server = create_server(config)
    ca_display = config.ca_cert_path or "system-default"
    run = config.run_context
    sys.stderr.write(
        f"[llm-gw-proxy] Listening on http://{config.listen_host}:{config.listen_port} "
        f"-> {config.gateway_url} (aud={config.effective_audience}, mode={config.id_token_mode}, CA={ca_display}, "
        f"run={run.run or '-'}, root_run={run.root_run or '-'}, trace_id={run.trace_id or '-'})\n"
    )
    sys.stderr.flush()
    server.serve_forever()


if __name__ == "__main__":
    main()
