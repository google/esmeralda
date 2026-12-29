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

"""Caller context: which project and agent made the call, for telemetry.

How it travels:

* Direct calls (Agent Runtime query API): the caller sends it as session state,
  ``"state_delta": {"temp:caller_context": {"project_id": ..., "agent_name": ...}}``. The
  ``temp:`` prefix keeps it for the current invocation only; it is never persisted.
* Agent-to-agent calls (A2A): the calling agent adds ``outgoing_metadata()`` to the A2A request
  metadata; ADK exposes it on the receiving side as ``run_config.custom_metadata["a2a_metadata"]``.

``EsmeraldaTelemetryPlugin`` reads it with ``from_invocation`` and puts it in OpenTelemetry baggage, and
``BaggageSpanProcessor`` copies it onto every span.

The values are whatever the caller sends: use them for telemetry only, never for authorization.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

CALLER_CONTEXT_KEY = "caller_context"
STATE_KEY = f"temp:{CALLER_CONTEXT_KEY}"
A2A_METADATA_KEY = "a2a_metadata"
TRACEPARENT_KEY = "traceparent"
TRACESTATE_KEY = "tracestate"

BAGGAGE_PROJECT_ID = "caller.project_id"
BAGGAGE_AGENT_NAME = "caller.agent_name"

_MAX_LEN = 128
_MAX_TRACESTATE_LEN = 512
_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")


@dataclass(frozen=True)
class CallerContext:
    project_id: str
    agent_name: str

    @classmethod
    def from_mapping(cls, value: Any) -> CallerContext | None:
        """Builds a CallerContext from untrusted input; returns None if there is nothing usable."""
        if not isinstance(value, Mapping):
            return None
        project_id = _clean(value.get("project_id"))
        agent_name = _clean(value.get("agent_name"))
        if not project_id and not agent_name:
            return None
        return cls(project_id=project_id or "unknown", agent_name=agent_name or "unknown")

    def to_dict(self) -> dict[str, str]:
        return {"project_id": self.project_id, "agent_name": self.agent_name}


def _clean(value: Any) -> str:
    return value.strip()[:_MAX_LEN] if isinstance(value, str) else ""


def current_identity() -> CallerContext:
    """This agent's own identity, as it should appear to the agents it calls."""
    return CallerContext(
        project_id=os.environ.get("GOOGLE_CLOUD_PROJECT") or "unknown",
        agent_name=os.environ.get("AGENT_NAME") or "unknown",
    )


def outgoing_metadata() -> dict[str, dict[str, str]]:
    """A2A request metadata that identifies this agent to the agent it calls."""
    return {CALLER_CONTEXT_KEY: current_identity().to_dict()}


def from_invocation(invocation_context: Any) -> CallerContext | None:
    """Reads the caller context of an ADK invocation (session state first, then A2A metadata)."""
    session = getattr(invocation_context, "session", None)
    state = getattr(session, "state", None)
    if isinstance(state, Mapping):
        caller = CallerContext.from_mapping(state.get(STATE_KEY))
        if caller:
            return caller

    run_config = getattr(invocation_context, "run_config", None)
    custom_metadata = getattr(run_config, "custom_metadata", None)
    if isinstance(custom_metadata, Mapping):
        a2a_metadata = custom_metadata.get(A2A_METADATA_KEY)
        if isinstance(a2a_metadata, Mapping):
            return CallerContext.from_mapping(a2a_metadata.get(CALLER_CONTEXT_KEY))
    return None


def caller_trace_context(invocation_context: Any) -> dict[str, str]:
    """Reads validated W3C ``traceparent`` / ``tracestate`` carried in A2A metadata, if present.

    Agent Runtime's A2A edge can re-root incoming HTTP trace headers. Carrying the caller's W3C
    trace context in ``a2a_metadata`` lets the callee link its invocation span back to the caller's
    span even across a trace re-root. Oversized ``tracestate`` values (> 512 chars) are omitted
    rather than truncated mid-entry, per the W3C Trace Context specification.
    """
    run_config = getattr(invocation_context, "run_config", None)
    custom_metadata = getattr(run_config, "custom_metadata", None)
    if not isinstance(custom_metadata, Mapping):
        return {}
    a2a_metadata = custom_metadata.get(A2A_METADATA_KEY)
    if not isinstance(a2a_metadata, Mapping):
        return {}
    raw_traceparent = a2a_metadata.get(TRACEPARENT_KEY)
    if not isinstance(raw_traceparent, str):
        return {}
    traceparent = raw_traceparent.strip().lower()
    match = _TRACEPARENT_RE.fullmatch(traceparent)
    if not match or match.group(1) == "ff" or set(match.group(2)) == {"0"} or set(match.group(3)) == {"0"}:
        return {}
    carrier: dict[str, str] = {TRACEPARENT_KEY: traceparent}
    raw_tracestate = a2a_metadata.get(TRACESTATE_KEY)
    if isinstance(raw_tracestate, str):
        tracestate = raw_tracestate.strip()
        if tracestate and len(tracestate) <= _MAX_TRACESTATE_LEN:
            from opentelemetry.trace.span import TraceState

            parsed_ts = TraceState.from_header([tracestate]).to_header()
            if parsed_ts:
                carrier[TRACESTATE_KEY] = parsed_ts
    return carrier


def caller_span_context(invocation_context: Any) -> Any:
    """Extracts a validated remote ``SpanContext`` from A2A metadata, or ``None``."""
    carrier = caller_trace_context(invocation_context)
    if not carrier:
        return None
    from opentelemetry import context as otel_context
    from opentelemetry import trace
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    extracted = TraceContextTextMapPropagator().extract(carrier=carrier, context=otel_context.Context())
    span_ctx = trace.get_current_span(extracted).get_span_context()
    return span_ctx if span_ctx.is_valid else None


def attach_baggage(caller: CallerContext) -> object:
    """Puts the caller in OpenTelemetry baggage for the current context; returns a detach token."""
    from opentelemetry import baggage, context

    ctx = baggage.set_baggage(BAGGAGE_PROJECT_ID, caller.project_id)
    ctx = baggage.set_baggage(BAGGAGE_AGENT_NAME, caller.agent_name, context=ctx)
    return context.attach(ctx)


def detach_baggage(token: object | None) -> None:
    """Restores the context saved by attach_baggage.

    A streaming response can be closed from a different asyncio task than the one that started
    it; the context is then already gone, and the detach is skipped.
    """
    if token is None:
        return
    from opentelemetry import context

    try:
        context.detach(token)
    except ValueError as exc:
        logger.debug("Baggage detach skipped after a context switch: %s", exc)


# --------------------------------------------------------------------------------------------
# User token: the end user's OAuth token, forwarded to MCP servers and other agents
# --------------------------------------------------------------------------------------------

USER_TOKEN_KEY = "user_auth_token"
"""A2A metadata key, and default authorization id, of the user's token."""


def user_token_state_key() -> str:
    """Session-state key of the user token for this invocation.

    Gemini Enterprise passes the user's authorizations to ``streaming_agent_run_with_events``,
    which stores each one as ``temp:<authorization id>`` (never persisted). ``USER_AUTH_ID`` names
    the authorization configured for the agent (default ``user_auth_token``).
    """
    return f"temp:{os.environ.get('USER_AUTH_ID') or USER_TOKEN_KEY}"


def user_token(ctx: Any) -> str | None:
    """The user's token for the current invocation, if any.

    ``ctx`` is an ADK invocation context or a callback/tool/readonly context. The token comes from
    the ``temp:`` session state (Gemini Enterprise authorizations), else from the A2A request
    metadata of a calling agent. Persisted (non-``temp:``) state is never read.

    The token is a secret: never put it in baggage, span attributes, logs, usage records,
    exception messages or persisted state. Forward it only through ``esmeralda.user_credential``
    (``mcp.toolset`` and ``a2a.remote_agent`` do), and mask it with ``user_credential.redact``.
    """
    state = getattr(ctx, "state", None)
    if state is None:
        state = getattr(getattr(ctx, "session", None), "state", None)
    if isinstance(state, Mapping):
        token = state.get(user_token_state_key())
        if isinstance(token, str) and token:
            return token

    custom_metadata = getattr(getattr(ctx, "run_config", None), "custom_metadata", None)
    if isinstance(custom_metadata, Mapping):
        a2a_metadata = custom_metadata.get(A2A_METADATA_KEY)
        if isinstance(a2a_metadata, Mapping):
            token = a2a_metadata.get(USER_TOKEN_KEY)
            if isinstance(token, str) and token:
                return token
    return None
