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

"""Garimpo Orders MCP server (order lookup, listing, and shipment tracking)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from caller_guard import CallerGuard
from mcp_authz import verify_request
from otel_setup import init_telemetry, trace_tool

tracer = init_telemetry()

# ---------------------------------------------------------------------------
# Synthetic Garimpo order fixtures
# ---------------------------------------------------------------------------


def _iso_date_offset(days_offset: int) -> str:
    """Return an ISO-8601 date string offset from today (UTC)."""
    return (datetime.now(timezone.utc).date() + timedelta(days=days_offset)).isoformat()


def _orders_catalog() -> dict[str, dict]:
    """Build synthetic Garimpo orders with dates anchored relative to today."""
    return {
        "ORD-2026-4102": {
            "order_id": "ORD-2026-4102",
            "customer_id": "CUST-1001",
            "items": [
                {
                    "sku": "SKU-VNL-900",
                    "name": "Vintage 1974 Vinyl LP — Emerald Edition (Collector Pressing)",
                    "quantity": 1,
                    "unit_price": 189.90,
                }
            ],
            "total": 189.90,
            "currency": "USD",
            "status": "delivered",
            "order_date": _iso_date_offset(-7),
            "delivered_date": _iso_date_offset(-4),
            "days_since_delivery": 4,
            "notes": "Customer reported warped sleeve and minor surface scratch upon delivery.",
            "shipment": {
                "carrier": "Garimpo Express",
                "tracking_code": "TRK-882104",
                "shipment_status": "delivered",
                "last_scan_location": "Sao Paulo Distribution Center, BR",
                "estimated_delivery_date": _iso_date_offset(-4),
                "delivered_date": _iso_date_offset(-4),
                "delayed": False,
                "delay_days": 0,
            },
        },
        "ORD-2026-3890": {
            "order_id": "ORD-2026-3890",
            "customer_id": "CUST-1001",
            "items": [
                {
                    "sku": "SKU-KIT-204",
                    "name": "Vintage Brass Coffee Grinder",
                    "quantity": 1,
                    "unit_price": 74.50,
                }
            ],
            "total": 74.50,
            "currency": "USD",
            "status": "delivered",
            "order_date": _iso_date_offset(-52),
            "delivered_date": _iso_date_offset(-48),
            "days_since_delivery": 48,
            "shipment": {
                "carrier": "Garimpo Express",
                "tracking_code": "TRK-771045",
                "shipment_status": "delivered",
                "last_scan_location": "Sao Paulo Distribution Center, BR",
                "estimated_delivery_date": _iso_date_offset(-48),
                "delivered_date": _iso_date_offset(-48),
                "delayed": False,
                "delay_days": 0,
            },
        },
        "ORD-2026-4155": {
            "order_id": "ORD-2026-4155",
            "customer_id": "CUST-1002",
            "items": [
                {
                    "sku": "SKU-CAM-400",
                    "name": "1970s Analog Film Camera (Collector Grade)",
                    "quantity": 1,
                    "unit_price": 649.00,
                }
            ],
            "total": 649.00,
            "currency": "USD",
            "status": "delivered",
            "order_date": _iso_date_offset(-9),
            "delivered_date": _iso_date_offset(-5),
            "days_since_delivery": 5,
            "shipment": {
                "carrier": "Apex Freight",
                "tracking_code": "TRK-901522",
                "shipment_status": "delivered",
                "last_scan_location": "Mexico City Hub, MX",
                "estimated_delivery_date": _iso_date_offset(-5),
                "delivered_date": _iso_date_offset(-5),
                "delayed": False,
                "delay_days": 0,
            },
        },
        "ORD-2026-4201": {
            "order_id": "ORD-2026-4201",
            "customer_id": "CUST-1003",
            "items": [
                {
                    "sku": "SKU-BAG-118",
                    "name": "Vintage Denim Tote Bag",
                    "quantity": 1,
                    "unit_price": 42.00,
                }
            ],
            "total": 42.00,
            "currency": "USD",
            "status": "shipped",
            "order_date": _iso_date_offset(-6),
            "delivered_date": None,
            "days_since_delivery": None,
            "shipment": {
                "carrier": "Pacific Parcel",
                "tracking_code": "TRK-994012",
                "shipment_status": "in_transit_delayed",
                "last_scan_location": "Denver Regional Facility, US",
                "estimated_delivery_date": _iso_date_offset(2),
                "delivered_date": None,
                "delayed": True,
                "delay_days": 2,
                "delay_reason": "Weather disruption at regional sorting hub",
            },
        },
        "ORD-2026-3999": {
            "order_id": "ORD-2026-3999",
            "customer_id": "CUST-1004",
            "items": [
                {
                    "sku": "SKU-TYP-310",
                    "name": "Restored Mechanical Typewriter",
                    "quantity": 1,
                    "unit_price": 120.00,
                }
            ],
            "total": 120.00,
            "currency": "USD",
            "status": "refunded",
            "order_date": _iso_date_offset(-35),
            "delivered_date": _iso_date_offset(-30),
            "days_since_delivery": 30,
            "refund_id": "REF-2026-9001",
            "shipment": {
                "carrier": "EuroPost",
                "tracking_code": "TRK-663890",
                "shipment_status": "delivered",
                "last_scan_location": "Berlin Logistics Center, DE",
                "estimated_delivery_date": _iso_date_offset(-30),
                "delivered_date": _iso_date_offset(-30),
                "delayed": False,
                "delay_days": 0,
            },
        },
    }


def _get_order(order_id: str) -> dict:
    """Return full order details for an order ID."""
    key = order_id.strip().upper()
    order = _orders_catalog().get(key)
    if order:
        return {"status": "success", "order": order}
    return {"status": "error", "error": f"Order '{order_id}' not found."}


def _list_customer_orders(customer_id: str) -> dict:
    """Return all orders for a customer, sorted newest first."""
    cid = customer_id.strip().upper()
    matches = [order for order in _orders_catalog().values() if order["customer_id"] == cid]
    matches.sort(key=lambda o: (o["order_date"], o["order_id"]), reverse=True)
    return {
        "status": "success",
        "customer_id": cid,
        "orders": matches,
        "total_orders": len(matches),
    }


def _get_shipment_status(order_id: str) -> dict:
    """Return carrier tracking details and delay status for an order."""
    key = order_id.strip().upper()
    order = _orders_catalog().get(key)
    if not order:
        return {"status": "error", "error": f"Order '{order_id}' not found."}
    return {
        "status": "success",
        "shipment": {
            "order_id": order["order_id"],
            "order_status": order["status"],
            **order["shipment"],
        },
    }


# ---------------------------------------------------------------------------
# FastMCP server
# ---------------------------------------------------------------------------

mcp = FastMCP(name="orders")


@mcp.tool()
def get_order(order_id: str) -> dict:
    """Look up full details for a Garimpo order by order ID.

    Args:
        order_id: The unique order identifier (e.g. 'ORD-2026-4102').

    Returns:
        Dictionary with customer ID, items, total, status, dates, and carrier tracking summary.
    """
    with trace_tool(tracer, "get_order"):
        return _get_order(order_id)


@mcp.tool()
def list_customer_orders(customer_id: str) -> dict:
    """List all Garimpo orders for a customer, sorted newest first.

    Args:
        customer_id: The customer identifier (e.g. 'CUST-1001').

    Returns:
        Dictionary with the customer's orders sorted newest first and total count.
    """
    with trace_tool(tracer, "list_customer_orders"):
        return _list_customer_orders(customer_id)


@mcp.tool()
def get_shipment_status(order_id: str) -> dict:
    """Get carrier tracking, last scan location, ETA, and delay status for an order.

    Args:
        order_id: The unique order identifier (e.g. 'ORD-2026-4201').

    Returns:
        Dictionary with carrier name, tracking code, last scan location, ETA, and delay indicator.
    """
    with trace_tool(tracer, "get_shipment_status"):
        return _get_shipment_status(order_id)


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
    sensitive_tools=("get_order", "list_customer_orders", "get_shipment_status"),
    user_verifier=verify_request,
)
