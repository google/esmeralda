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

"""Garimpo Refunds MCP server (eligibility checks and idempotent refund initiation)."""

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
# Synthetic order snapshots and refund policy (Garimpo)
# ---------------------------------------------------------------------------

RETURN_WINDOW_DAYS = 30

AUTO_APPROVE_LIMITS: dict[str, float] = {
    "standard": 250.0,
    "gold": 500.0,
    "platinum": 500.0,
}

_DEFECT_KEYWORDS = (
    "defective",
    "damaged",
    "broken",
    "faulty",
    "malfunction",
    "dead on arrival",
    "doa",
    "warranty",
)

_ORDERS: dict[str, dict] = {
    "ORD-2026-4102": {
        "order_id": "ORD-2026-4102",
        "customer_id": "CUST-1001",
        "item": "Vintage 1974 Vinyl LP — Emerald Edition (Collector Pressing)",
        "amount": 189.90,
        "currency": "USD",
        "status": "delivered",
        "days_since_delivery": 4,
        "warranty_days": 365,
    },
    "ORD-2026-3890": {
        "order_id": "ORD-2026-3890",
        "customer_id": "CUST-1001",
        "item": "Vintage Brass Coffee Grinder",
        "amount": 74.50,
        "currency": "USD",
        "status": "delivered",
        "days_since_delivery": 48,
        "warranty_days": 365,
    },
    "ORD-2026-4155": {
        "order_id": "ORD-2026-4155",
        "customer_id": "CUST-1002",
        "item": "1970s Analog Film Camera (Collector Grade)",
        "amount": 649.00,
        "currency": "USD",
        "status": "delivered",
        "days_since_delivery": 5,
        "warranty_days": 365,
    },
    "ORD-2026-4201": {
        "order_id": "ORD-2026-4201",
        "customer_id": "CUST-1003",
        "item": "Vintage Denim Tote Bag",
        "amount": 42.00,
        "currency": "USD",
        "status": "shipped",
        "days_since_delivery": None,
        "warranty_days": 365,
    },
    "ORD-2026-3999": {
        "order_id": "ORD-2026-3999",
        "customer_id": "CUST-1004",
        "item": "Restored Mechanical Typewriter",
        "amount": 120.00,
        "currency": "USD",
        "status": "refunded",
        "days_since_delivery": 18,
        "warranty_days": 365,
    },
}

# In-memory idempotency store keyed by normalized order_id.
_REFUNDS: dict[str, dict] = {}
_REFUND_SEQ = 9000


def reset_refunds() -> None:
    """Clear in-memory refund state (for tests)."""
    global _REFUND_SEQ
    _REFUNDS.clear()
    _REFUND_SEQ = 9000


def _is_defect_reason(reason: str) -> bool:
    text = (reason or "").lower()
    return any(keyword in text for keyword in _DEFECT_KEYWORDS)


def _auto_approve_limit(customer_tier: str) -> float:
    tier = (customer_tier or "standard").strip().lower()
    return AUTO_APPROVE_LIMITS.get(tier, AUTO_APPROVE_LIMITS["standard"])


def _check_eligibility(order_id: str, reason: str, customer_tier: str = "standard") -> dict:
    """Evaluate Garimpo refund eligibility policy for an order."""
    normalized_id = order_id.strip().upper()
    tier = (customer_tier or "standard").strip().lower() or "standard"
    order = _ORDERS.get(normalized_id)
    if order is None:
        return {
            "eligible": False,
            "order_id": normalized_id,
            "reason": "order_not_found",
            "message": f"Order {normalized_id} was not found.",
        }

    if normalized_id in _REFUNDS or order["status"] == "refunded":
        return {
            "eligible": False,
            "order_id": normalized_id,
            "order_status": "refunded",
            "reason": "already_refunded",
            "message": f"Order {normalized_id} has already been refunded.",
        }

    if order["status"] == "shipped":
        return {
            "eligible": False,
            "order_id": normalized_id,
            "order_status": "shipped",
            "reason": "order_in_transit",
            "message": f"Order {normalized_id} is still in transit and must be delivered before requesting a refund.",
        }

    if order["status"] != "delivered":
        return {
            "eligible": False,
            "order_id": normalized_id,
            "order_status": order["status"],
            "reason": "invalid_status",
            "message": f"Order {normalized_id} has status '{order['status']}' and is not eligible for a refund.",
        }

    days = order["days_since_delivery"]
    warranty_days = order["warranty_days"]
    if days is not None and days > RETURN_WINDOW_DAYS:
        if _is_defect_reason(reason) and days <= warranty_days:
            policy_applied = "warranty_defect_exception"
        else:
            return {
                "eligible": False,
                "order_id": normalized_id,
                "order_status": "delivered",
                "days_since_delivery": days,
                "return_window_days": RETURN_WINDOW_DAYS,
                "reason": "outside_return_window",
                "message": (
                    f"Order {normalized_id} was delivered {days} days ago, outside the "
                    f"{RETURN_WINDOW_DAYS}-day return window."
                ),
            }
    else:
        policy_applied = "standard_30_day_window"

    limit = _auto_approve_limit(tier)
    amount = order["amount"]
    approval_path = "auto_approve" if amount <= limit else "supervisor_approval"
    return {
        "eligible": True,
        "order_id": normalized_id,
        "order_status": "delivered",
        "order_amount": amount,
        "currency": order["currency"],
        "days_since_delivery": days,
        "customer_tier": tier,
        "auto_approve_limit": limit,
        "approval_path": approval_path,
        "policy_applied": policy_applied,
        "reason": reason,
    }


def _initiate_refund(order_id: str, reason: str, amount: float, customer_tier: str = "standard") -> dict:
    """Initiate an idempotent refund subject to eligibility and tier approval thresholds."""
    global _REFUND_SEQ
    normalized_id = order_id.strip().upper()
    tier = (customer_tier or "standard").strip().lower() or "standard"

    if normalized_id in _REFUNDS:
        return {**_REFUNDS[normalized_id], "duplicate": True}

    if amount <= 0:
        return {
            "status": "denied",
            "order_id": normalized_id,
            "reason": "invalid_amount",
            "message": "Refund amount must be greater than zero.",
        }

    eligibility = _check_eligibility(normalized_id, reason, tier)
    if not eligibility["eligible"]:
        return {
            "status": "denied",
            "order_id": normalized_id,
            "reason": eligibility["reason"],
            "message": eligibility["message"],
        }

    order = _ORDERS[normalized_id]
    if amount > order["amount"]:
        return {
            "status": "denied",
            "order_id": normalized_id,
            "reason": "amount_exceeds_order_total",
            "message": f"Requested refund (${amount:.2f}) exceeds order total (${order['amount']:.2f}).",
        }

    limit = _auto_approve_limit(tier)
    if amount <= limit:
        status = "approved"
        approval_path = "auto_approve"
    else:
        status = "pending_approval"
        approval_path = "supervisor_approval"

    _REFUND_SEQ += 1
    refund_id = f"REF-2026-{_REFUND_SEQ}"
    record = {
        "refund_id": refund_id,
        "order_id": normalized_id,
        "status": status,
        "approval_path": approval_path,
        "amount": round(float(amount), 2),
        "currency": order["currency"],
        "reason": reason,
        "customer_tier": tier,
        "auto_approve_limit": limit,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    _REFUNDS[normalized_id] = record
    return {**record, "duplicate": False}


# ---------------------------------------------------------------------------
# FastMCP server
# ---------------------------------------------------------------------------

mcp = FastMCP(name="refunds")


@mcp.tool()
def check_refund_eligibility(order_id: str, reason: str, customer_tier: str = "standard") -> dict:
    """Check whether an order is eligible for a refund under Garimpo policy.

    Args:
        order_id: Order identifier (for example, ORD-2026-4102).
        reason: Customer-provided refund reason (for example, damaged item or changed mind).
        customer_tier: Customer loyalty tier (standard, gold, or platinum).

    Returns:
        Eligibility decision, applicable policy, and approval path (auto_approve or supervisor_approval).
    """
    with trace_tool(tracer, "check_refund_eligibility"):
        return _check_eligibility(order_id, reason, customer_tier)


@mcp.tool()
def initiate_refund(order_id: str, reason: str, amount: float, customer_tier: str = "standard") -> dict:
    """Initiate a refund for an eligible order with idempotency and tier approval checks.

    Args:
        order_id: Order identifier (for example, ORD-2026-4102).
        reason: Customer-provided refund reason.
        amount: Refund amount in USD.
        customer_tier: Customer loyalty tier (standard, gold, or platinum).

    Returns:
        Refund record with status (approved, pending_approval, or denied) and refund ID when created.
    """
    with trace_tool(tracer, "initiate_refund"):
        return _initiate_refund(order_id, reason, amount, customer_tier)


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
    sensitive_tools=("check_refund_eligibility", "initiate_refund"),
    user_verifier=verify_request,
)
