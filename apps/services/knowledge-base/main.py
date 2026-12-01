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

"""Garimpo Knowledge Base MCP server (read-only policies and FAQs)."""

from __future__ import annotations

import re

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from caller_guard import CallerGuard
from otel_setup import init_telemetry, trace_tool

tracer = init_telemetry()

# ---------------------------------------------------------------------------
# Synthetic Garimpo policy catalog
# ---------------------------------------------------------------------------

_POLICIES: dict[str, dict] = {
    "POL-RETURNS": {
        "policy_id": "POL-RETURNS",
        "category": "returns",
        "title": "Garimpo 30-Day Return & Condition-Mismatch Policy",
        "effective_date": "2026-01-01",
        "summary": (
            "Curated secondhand and vintage items can be returned within 30 days of delivery in the "
            "same condition received. Items arriving damaged or not matching their listed condition grade "
            "receive a prepaid return label and full refund."
        ),
        "keywords": [
            "return",
            "returns",
            "window",
            "30-day",
            "damaged",
            "defective",
            "condition",
            "mismatch",
            "vintage",
            "secondhand",
            "exchange",
            "label",
        ],
        "rules": [
            "Standard return window is 30 calendar days from the delivery date.",
            (
                "Items must be returned in the same condition and packaging received unless reported "
                "damaged in transit or mismatched against the listing's curated condition grade."
            ),
            (
                "Damaged, defective, or condition-mismatched items reported within 30 days qualify for a "
                "prepaid return shipping label and full refund."
            ),
            (
                "Orders delivered more than 30 days ago are outside the standard return window; "
                "see POL-WARRANTY for functional defects on restored mechanical and analog gear."
            ),
        ],
        "content": (
            "Garimpo, a curated online secondhand and vintage store, accepts returns within 30 calendar "
            "days of delivery. If a piece arrives damaged in transit, defective, or below its listed "
            "condition grade, customers are eligible for a full refund or store credit at no return "
            "shipping cost. Items past the 30-day delivery window are not eligible for standard returns, "
            "though restored analog cameras, audio gear, and mechanical pieces may be covered under our "
            "1-year restoration warranty (POL-WARRANTY)."
        ),
    },
    "POL-REFUNDS": {
        "policy_id": "POL-REFUNDS",
        "category": "refunds",
        "title": "Refund Eligibility & Approval Thresholds",
        "effective_date": "2026-01-01",
        "summary": (
            "Delivered orders within 30 days are eligible for refunds. Auto-approval applies up to "
            "$250 (standard) or $500 (gold/platinum); higher amounts require supervisor approval."
        ),
        "keywords": [
            "refund",
            "refunds",
            "eligibility",
            "approval",
            "threshold",
            "supervisor",
            "duplicate",
            "idempotent",
            "payout",
        ],
        "rules": [
            "Order must be delivered and within 30 calendar days of delivery (unless escalated under warranty).",
            "Orders currently in transit (shipped) cannot be refunded until delivered or confirmed lost.",
            "Duplicate refund requests for an already-refunded order are automatically denied.",
            "Auto-approval threshold: up to $250 USD for standard tier; up to $500 USD for gold and platinum tiers.",
            "Refunds exceeding the customer's tier threshold are routed to supervisor approval (1-2 business days).",
            "Approved refunds post to the original payment method within 3-5 business days.",
        ],
        "content": (
            "Refunds are issued to the original payment method once eligibility is verified. "
            "Instant auto-approval is available for refunds up to $250 for standard members and up to $500 "
            "for gold and platinum members. Refunds above those thresholds enter supervisor review and are "
            "typically resolved within 1-2 business days. In-transit shipments must be delivered before a "
            "refund can be initiated, and each order can only be refunded once."
        ),
    },
    "POL-WARRANTY": {
        "policy_id": "POL-WARRANTY",
        "category": "warranty",
        "title": "1-Year Limited Vintage & Restored Goods Warranty",
        "effective_date": "2026-01-01",
        "summary": (
            "Restored vintage electronics, analog cameras, and mechanical pieces include a 1-year limited "
            "warranty covering functional and restoration defects after the 30-day return window."
        ),
        "keywords": [
            "warranty",
            "defect",
            "defective",
            "repair",
            "replacement",
            "vintage",
            "restored",
            "analog",
            "mechanical",
            "year",
        ],
        "rules": [
            (
                "Covers restored vintage electronics, analog cameras, audio gear, typewriters, and "
                "mechanical kitchenware for 12 months from delivery."
            ),
            (
                "Applies to functional and restoration defects only; excludes normal vintage patina "
                "disclosed in the listing, accidental damage, liquid spills, or misuse."
            ),
            "Remedy is specialist repair, equivalent replacement, or store credit at Garimpo's discretion.",
            "Proof of purchase (order ID) is required to open a warranty claim.",
        ],
        "content": (
            "All Garimpo restored vintage electronics, analog cameras, and mechanical pieces are backed "
            "by a 1-year limited warranty from the date of delivery. If a functional defect occurs after "
            "the 30-day return window has closed, customers may open a warranty claim with their order ID "
            "for specialist repair, an equivalent replacement, or store credit."
        ),
    },
    "POL-SHIPPING": {
        "policy_id": "POL-SHIPPING",
        "category": "shipping",
        "title": "Shipping Methods, Tracking & Delay Handling",
        "effective_date": "2026-01-01",
        "summary": (
            "Standard shipping takes 3-5 business days (free for gold/platinum). Expedited takes 1-2 days. "
            "Tracking is provided on dispatch; delayed packages qualify for carrier trace."
        ),
        "keywords": ["shipping", "delivery", "tracking", "carrier", "delay", "delayed", "transit", "eta", "expedited"],
        "rules": [
            "Standard shipping: 3-5 business days ($6.99 for standard tier, free for gold and platinum members).",
            "Expedited shipping: 1-2 business days ($14.99 across all tiers).",
            "A carrier tracking number is generated as soon as the order leaves the fulfillment center.",
            "If a shipment is delayed by 2 or more days past its original ETA, support can open a carrier trace.",
            (
                "Packages still in transit are not eligible for immediate refund until delivered "
                "or declared lost after 7 business days past ETA."
            ),
        ],
        "content": (
            "Garimpo ships via regional carrier partners with full scan tracking. Gold and platinum "
            "members enjoy complimentary standard shipping. If a shipment is delayed due to weather or carrier "
            "disruption, customers can track live scan updates using their order ID or tracking code."
        ),
    },
    "POL-PRIVACY": {
        "policy_id": "POL-PRIVACY",
        "category": "privacy",
        "title": "Customer Data Privacy & Access Policy",
        "effective_date": "2026-01-01",
        "summary": (
            "Customer profile data is accessed only with verified user context and least-privilege controls. "
            "Support systems never store full payment card numbers or government IDs."
        ),
        "keywords": ["privacy", "data", "pii", "security", "account", "deletion", "export", "token", "gdpr"],
        "rules": [
            "Customer profile lookups require delegated user context and authorized service identity.",
            "Support systems store only name, email, membership tier, region, and order history.",
            "Full payment card numbers and government identification numbers are never stored in support tools.",
            "Customers may request an account data export or account deletion through support.",
        ],
        "content": (
            "Garimpo protects customer personal information with strict least-privilege access controls. "
            "Customer profile data is isolated behind authenticated customer services and is only shared "
            "with authorized support workflows handling the customer's active request."
        ),
    },
    "POL-CANCELLATION": {
        "policy_id": "POL-CANCELLATION",
        "category": "cancellation",
        "title": "Order Cancellation Policy",
        "effective_date": "2026-01-01",
        "summary": (
            "Orders in processing status can be cancelled immediately. Shipped orders cannot be cancelled "
            "and must follow the standard return process after delivery."
        ),
        "keywords": ["cancel", "cancellation", "processing", "shipped", "stop", "order"],
        "rules": [
            "Orders in 'processing' status can be cancelled immediately with no fee.",
            "Once an order moves to 'shipped' status, it can no longer be cancelled in transit.",
            "Customers who no longer want a shipped order may return it within 30 days of delivery under POL-RETURNS.",
        ],
        "content": (
            "Customers can cancel an order at no charge as long as it is still in 'processing' status. "
            "Once the carrier has picked up the parcel and the order status is 'shipped', cancellation is "
            "no longer possible; the customer may instead initiate a return after delivery."
        ),
    },
}

_WILDCARD_CATEGORIES = {"", "all", "any", "*"}


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _search_policies(query: str, category: str = "") -> dict:
    """Search Garimpo support policies by keyword and optional category."""
    norm_category = category.strip().lower()
    tokens = _tokenize(query)

    candidates = []
    for policy in _POLICIES.values():
        if norm_category not in _WILDCARD_CATEGORIES and policy["category"].lower() != norm_category:
            continue
        if not tokens:
            candidates.append((1, policy))
            continue

        haystack = " ".join(
            [
                policy["policy_id"],
                policy["category"],
                policy["title"],
                policy["summary"],
                " ".join(policy["keywords"]),
                policy["content"],
            ]
        ).lower()
        score = sum(1 for tok in tokens if tok in haystack)
        if score > 0:
            candidates.append((score, policy))

    candidates.sort(key=lambda item: (-item[0], item[1]["policy_id"]))
    results = [
        {
            "policy_id": p["policy_id"],
            "category": p["category"],
            "title": p["title"],
            "summary": p["summary"],
            "effective_date": p["effective_date"],
        }
        for _, p in candidates
    ]
    return {
        "status": "success",
        "query": query,
        "category": category,
        "results": results,
        "total_results": len(results),
    }


def _get_policy(policy_id: str) -> dict:
    """Retrieve a full Garimpo policy document by ID."""
    key = policy_id.strip().upper()
    policy = _POLICIES.get(key)
    if policy:
        return {"status": "success", "policy": policy}
    return {
        "status": "error",
        "error": f"Policy '{policy_id}' not found.",
    }


# ---------------------------------------------------------------------------
# FastMCP server
# ---------------------------------------------------------------------------

mcp = FastMCP(name="knowledge-base")


@mcp.tool()
def search_policies(query: str, category: str = "") -> dict:
    """Search Garimpo support policies and FAQs by keyword and optional category.

    Args:
        query: Search keywords (e.g. 'return window', 'refund threshold', 'shipping delay').
        category: Optional policy category filter ('returns', 'refunds', 'warranty',
            'shipping', 'privacy', 'cancellation'). Leave empty to search all categories.

    Returns:
        Dictionary with matching policy summaries and total count.
    """
    with trace_tool(tracer, "search_policies"):
        return _search_policies(query, category)


@mcp.tool()
def get_policy(policy_id: str) -> dict:
    """Fetch the full text and rules of a Garimpo policy by its ID.

    Args:
        policy_id: Policy identifier (e.g. 'POL-RETURNS', 'POL-REFUNDS', 'POL-WARRANTY',
            'POL-SHIPPING', 'POL-PRIVACY', 'POL-CANCELLATION').

    Returns:
        Dictionary with the full policy details and rules.
    """
    with trace_tool(tracer, "get_policy"):
        return _get_policy(policy_id)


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
app = CallerGuard(_starlette)
