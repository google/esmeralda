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

"""Garimpo Notifications MCP server (customer updates and support ticket notes)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from caller_guard import CallerGuard
from mcp_authz import verify_request
from otel_setup import init_telemetry, trace_tool

tracer = init_telemetry()

# ---------------------------------------------------------------------------
# In-memory synthetic notification and support ticket audit logs
# ---------------------------------------------------------------------------

_VALID_CHANNELS = ("email", "push", "sms")
_NOTIFICATIONS: list[dict] = []
_TICKET_NOTES: list[dict] = []
_NOTIFICATION_SEQ = 1000
_TICKET_SEQ = 2000


def reset_notifications() -> None:
    """Clear in-memory notification and ticket note state (for tests)."""
    global _NOTIFICATION_SEQ, _TICKET_SEQ
    _NOTIFICATIONS.clear()
    _TICKET_NOTES.clear()
    _NOTIFICATION_SEQ = 1000
    _TICKET_SEQ = 2000


def _send_customer_update(
    customer_id: str,
    subject: str,
    message: str,
    channel: str = "email",
) -> dict:
    """Record a synthetic customer notification and return a delivery receipt."""
    global _NOTIFICATION_SEQ
    normalized_customer = customer_id.strip().upper()
    normalized_channel = (channel or "email").strip().lower()
    if normalized_channel not in _VALID_CHANNELS:
        return {
            "status": "error",
            "error": (
                f"Unsupported channel '{normalized_channel}'. "
                f"Expected one of: {', '.join(_VALID_CHANNELS)}."
            ),
        }
    if not normalized_customer:
        return {"status": "error", "error": "customer_id must not be empty."}

    _NOTIFICATION_SEQ += 1
    record = {
        "notification_id": f"NTF-{_NOTIFICATION_SEQ}",
        "customer_id": normalized_customer,
        "channel": normalized_channel,
        "subject": subject,
        "message": message,
        "status": "sent",
        "sent_at": datetime.now(timezone.utc).isoformat(),
    }
    _NOTIFICATIONS.append(record)
    return dict(record)


def _create_support_ticket_note(
    order_id: str,
    summary: str,
    category: str = "general",
) -> dict:
    """Record an internal support ticket note for auditability."""
    global _TICKET_SEQ
    normalized_order = order_id.strip().upper()
    normalized_category = (category or "general").strip().lower() or "general"
    if not normalized_order:
        return {"status": "error", "error": "order_id must not be empty."}

    _TICKET_SEQ += 1
    record = {
        "ticket_note_id": f"TKT-{_TICKET_SEQ}",
        "order_id": normalized_order,
        "category": normalized_category,
        "summary": summary,
        "status": "recorded",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _TICKET_NOTES.append(record)
    return dict(record)


def _list_notifications(customer_id: str) -> dict:
    """List synthetic notifications recorded for a customer."""
    normalized_customer = customer_id.strip().upper()
    matches = [dict(item) for item in _NOTIFICATIONS if item["customer_id"] == normalized_customer]
    return {
        "customer_id": normalized_customer,
        "count": len(matches),
        "notifications": matches,
    }


# ---------------------------------------------------------------------------
# FastMCP server
# ---------------------------------------------------------------------------

mcp = FastMCP(name="notifications")


@mcp.tool()
def send_customer_update(
    customer_id: str,
    subject: str,
    message: str,
    channel: str = "email",
) -> dict:
    """Send a synthetic status update notification to a Garimpo customer.

    Args:
        customer_id: Customer identifier (for example, CUST-1001).
        subject: Notification subject line.
        message: Notification body text.
        channel: Delivery channel (email, sms, or push).

    Returns:
        Delivery receipt including notification_id (NTF-xxxx) and timestamp.
    """
    with trace_tool(tracer, "send_customer_update"):
        return _send_customer_update(customer_id, subject, message, channel)


@mcp.tool()
def create_support_ticket_note(
    order_id: str,
    summary: str,
    category: str = "general",
) -> dict:
    """Append an internal support ticket note for an order to the audit log.

    Args:
        order_id: Order identifier (for example, ORD-2026-4102).
        summary: Concise summary of the support action taken.
        category: Support category (for example, general, refunds, warranty, shipping).

    Returns:
        Recorded ticket note receipt including ticket_note_id (TKT-xxxx).
    """
    with trace_tool(tracer, "create_support_ticket_note"):
        return _create_support_ticket_note(order_id, summary, category)


@mcp.tool()
def list_notifications(customer_id: str) -> dict:
    """List all notifications previously recorded for a customer.

    Args:
        customer_id: Customer identifier (for example, CUST-1001).

    Returns:
        Dictionary containing the customer ID, notification count, and notification list.
    """
    with trace_tool(tracer, "list_notifications"):
        return _list_notifications(customer_id)


# ---------------------------------------------------------------------------
# Starlette app with health endpoint + FastMCP mount
# ---------------------------------------------------------------------------


async def health(request):
    return JSONResponse({"status": "ok"})


_mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True, host_origin_protection=False)

_starlette = Starlette(
    routes=[
        Route("/health", health),
        Mount("/", app=_mcp_app),
    ],
    lifespan=_mcp_app.lifespan,
)

# Catalog caller guard: only the callers compiled from the catalog (ESMERALDA_CALLER_ALLOWLIST,
# set by the Terraform unit) get through, each attributed to its team. Off when the variable is unset.
app = CallerGuard(
    _starlette,
    sensitive_tools=("send_customer_update", "create_support_ticket_note", "list_notifications"),
    user_verifier=verify_request,
)
