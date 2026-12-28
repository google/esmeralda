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

"""Garimpo Customers MCP server (customer profiles + delegated user context)."""

from __future__ import annotations

import contextvars
import logging
import os

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from caller_guard import CallerGuard
from mcp_authz import verify_request
from otel_setup import init_telemetry, trace_tool

tracer = init_telemetry()
logger = logging.getLogger("customers")
if not logger.handlers:
    logger.addHandler(logging.StreamHandler())
    logger.setLevel(logging.INFO)

mcp = FastMCP(name="customers")

# Delegated user credential: the header this server reads it from. It must match the header the
# catalog's `user_credential` block configures for this target (agents send it only when listed).
USER_CREDENTIAL_HEADER = os.environ.get("USER_CREDENTIAL_HEADER", "").strip() or "X-User-Token"

_user_context_present: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "customers_user_context_present", default=False
)


class UserContextMiddleware:
    """Notes whether a request carries the delegated user credential, without ever logging its value.

    Example only: a real server would verify the credential (e.g. ``esmeralda.mcp_authz``) and use
    it to call the system of record on the user's behalf.
    """

    def __init__(self, app, header: str = USER_CREDENTIAL_HEADER):
        self.app = app
        self.header = header.lower().encode("latin-1")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        present = any(name == self.header and value for name, value in scope.get("headers", ()))
        scope.setdefault("state", {})["user_context"] = present
        if present:
            logger.info("User context received (%s header present)", USER_CREDENTIAL_HEADER)

        ctx_reset = _user_context_present.set(present)
        try:
            await self.app(scope, receive, send)
        finally:
            _user_context_present.reset(ctx_reset)


# ---------------------------------------------------------------------------
# Synthetic Garimpo customer fixtures
# ---------------------------------------------------------------------------

_CUSTOMERS: dict[str, dict] = {
    "CUST-1001": {
        "customer_id": "CUST-1001",
        "name": "Camila Rocha",
        "email": "camila.rocha@example.com",
        "tier": "gold",
        "region": "BR",
        "member_since": "2023-04-12",
    },
    "CUST-1002": {
        "customer_id": "CUST-1002",
        "name": "Mateo Alvarez",
        "email": "mateo.alvarez@example.com",
        "tier": "platinum",
        "region": "MX",
        "member_since": "2021-09-03",
    },
    "CUST-1003": {
        "customer_id": "CUST-1003",
        "name": "Priya Nair",
        "email": "priya.nair@example.com",
        "tier": "standard",
        "region": "US",
        "member_since": "2025-01-20",
    },
    "CUST-1004": {
        "customer_id": "CUST-1004",
        "name": "Lucas Meyer",
        "email": "lucas.meyer@example.com",
        "tier": "standard",
        "region": "DE",
        "member_since": "2024-06-15",
    },
}


def _customer_response(customer: dict) -> dict:
    present = _user_context_present.get()
    return {
        "status": "success",
        "customer": {
            **customer,
            "user_context_present": present,
        },
        "metadata": {
            "user_context_verified": present,
        },
    }


def _get_customer(customer_id: str) -> dict:
    """Look up a synthetic Garimpo customer profile by customer ID."""
    key = customer_id.strip().upper()
    customer = _CUSTOMERS.get(key)
    if customer:
        return _customer_response(customer)
    return {
        "status": "error",
        "error": f"Customer '{customer_id}' not found.",
    }


def _lookup_customer_by_email(email: str) -> dict:
    """Resolve a synthetic Garimpo customer profile by email address."""
    normalized = email.strip().lower()
    for customer in _CUSTOMERS.values():
        if customer["email"].lower() == normalized:
            return _customer_response(customer)
    return {
        "status": "error",
        "error": f"No customer found for email '{email}'.",
    }


# ---------------------------------------------------------------------------
# MCP tools
# ---------------------------------------------------------------------------


@mcp.tool()
def get_customer(customer_id: str) -> dict:
    """Fetch a Garimpo customer profile by customer ID.

    Args:
        customer_id: The unique customer identifier (e.g. 'CUST-1001').

    Returns:
        Dictionary with customer name, email, tier, region, member_since, and user context status.
    """
    with trace_tool(tracer, "get_customer"):
        return _get_customer(customer_id)


@mcp.tool()
def lookup_customer_by_email(email: str) -> dict:
    """Look up a Garimpo customer profile by email address.

    Args:
        email: Customer email address (e.g. 'camila.rocha@example.com').

    Returns:
        Dictionary with customer profile details and user context status.
    """
    with trace_tool(tracer, "lookup_customer_by_email"):
        return _lookup_customer_by_email(email)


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

# Catalog caller guard (outermost): only the callers compiled from the catalog
# (ESMERALDA_CALLER_ALLOWLIST, set by the Terraform unit) get through, each attributed to its team.
# Off when the variable is unset.
app = CallerGuard(
    UserContextMiddleware(_starlette),
    sensitive_tools=("get_customer", "lookup_customer_by_email"),
    user_verifier=verify_request,
)
