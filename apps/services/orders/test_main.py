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

from __future__ import annotations

import base64
import inspect
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from starlette.testclient import TestClient

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

import otel_setup  # noqa: E402
from caller_guard import Allowlist, CallerGuard  # noqa: E402

# Patch telemetry before importing main to avoid GCP API calls during testing.
with patch("otel_setup.init_telemetry", return_value=MagicMock()):
    import main  # noqa: E402
    from main import _get_order, _get_shipment_status, _list_customer_orders, app  # noqa: E402

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _stripped_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"Bearer {header}.{payload}.SIGNATURE_REMOVED_BY_GOOGLE"


# ---------------------------------------------------------------------------
# Order & shipment helper tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("order_id", "customer_id", "expected_status", "expected_total"),
    [
        ("ORD-2026-4102", "CUST-1001", "delivered", 189.90),
        ("ORD-2026-3890", "CUST-1001", "delivered", 74.50),
        ("ORD-2026-4155", "CUST-1002", "delivered", 649.00),
        ("ORD-2026-4201", "CUST-1003", "shipped", 42.00),
        ("ORD-2026-3999", "CUST-1004", "refunded", 120.00),
    ],
)
def test_get_order_all_five_fixtures(order_id, customer_id, expected_status, expected_total):
    result = _get_order(order_id)
    assert result["status"] == "success"
    order = result["order"]
    assert order["order_id"] == order_id
    assert order["customer_id"] == customer_id
    assert order["status"] == expected_status
    assert order["total"] == expected_total
    assert order["currency"] == "USD"


def test_get_order_case_insensitive():
    result = _get_order("  ord-2026-4102 ")
    assert result["status"] == "success"
    assert result["order"]["order_id"] == "ORD-2026-4102"


def test_get_order_not_found():
    result = _get_order("ORD-9999-0000")
    assert result["status"] == "error"
    assert "not found" in result["error"].lower()


def test_list_customer_orders_sorted_newest_first():
    result = _list_customer_orders("CUST-1001")
    assert result["status"] == "success"
    assert result["total_orders"] == 2
    assert [o["order_id"] for o in result["orders"]] == ["ORD-2026-4102", "ORD-2026-3890"]


def test_list_customer_orders_unknown_customer():
    result = _list_customer_orders("CUST-9999")
    assert result["status"] == "success"
    assert result["total_orders"] == 0
    assert result["orders"] == []


def test_get_shipment_status_delayed_in_transit():
    result = _get_shipment_status("ORD-2026-4201")
    assert result["status"] == "success"
    shipment = result["shipment"]
    assert shipment["order_id"] == "ORD-2026-4201"
    assert shipment["tracking_code"] == "TRK-994012"
    assert shipment["delayed"] is True
    assert shipment["delay_days"] == 2


def test_get_shipment_status_not_found():
    result = _get_shipment_status("ORD-DOES-NOT-EXIST")
    assert result["status"] == "error"


# ---------------------------------------------------------------------------
# HTTP /health, MCP protocol, tools.json parity, and CallerGuard
# ---------------------------------------------------------------------------


def test_health_endpoint():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_mcp_tools_list_and_call():
    # Business-response test; the served CallerGuard boundary is exercised with signed tokens
    # in packages/esmeralda/tests/test_mcp_authz.py.
    with TestClient(main.app.app) as client:
        list_resp = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert tool_names == {"get_order", "list_customer_orders", "get_shipment_status"}

        call_resp = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_order", "arguments": {"order_id": "ORD-2026-4155"}},
            },
        )
        assert call_resp.status_code == 200
        payload = json.loads(call_resp.json()["result"]["content"][0]["text"])
        assert payload["status"] == "success"
        assert payload["order"]["total"] == 649.00


def test_tools_json_matches_tool_signatures():
    spec = json.loads((Path(__file__).parent / "tools.json").read_text())
    by_name = {t["name"]: t for t in spec["tools"]}
    assert set(by_name) == {"get_order", "list_customer_orders", "get_shipment_status"}
    assert set(by_name["get_order"]["inputSchema"]["properties"]) == set(inspect.signature(_get_order).parameters)
    assert set(by_name["list_customer_orders"]["inputSchema"]["properties"]) == set(
        inspect.signature(_list_customer_orders).parameters
    )
    assert set(by_name["get_shipment_status"]["inputSchema"]["properties"]) == set(
        inspect.signature(_get_shipment_status).parameters
    )


def test_caller_guard_allow_and_deny():
    assert isinstance(main.app, CallerGuard)
    allowlist = Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "callers": [
                {
                    "principal": "sa-order-ops@example.iam.gserviceaccount.com",
                    "caller": "order-ops-specialist",
                    "team": "ai-coe",
                    "cost_centers": ["cc-ai-coe"],
                }
            ],
        }
    )
    guarded = CallerGuard(main.app.app, allowlist)
    with TestClient(guarded) as client:
        assert client.get("/health").status_code == 200
        assert client.post("/mcp", headers=MCP_HEADERS, json={}).status_code == 401
        denied = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": _stripped_jwt("sa-support@example.iam.gserviceaccount.com")},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert denied.status_code == 403
        allowed = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": _stripped_jwt("sa-order-ops@example.iam.gserviceaccount.com")},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert allowed.status_code == 200
        assert allowed.headers.get("x-esmeralda-billed-team") == "ai-coe"


# ---------------------------------------------------------------------------
# OTLP export target (otel_setup._exporter_kwargs)
# ---------------------------------------------------------------------------


def _no_google_credentials():
    raise AssertionError("a collector endpoint must not mint Google credentials")


@pytest.mark.parametrize("value", [None, "", "  "])
def test_exporter_without_endpoint_uses_google_telemetry_api(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    else:
        monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", value)
    creds = object()
    monkeypatch.setattr(otel_setup, "_get_channel_credentials", lambda: creds)
    assert otel_setup._exporter_kwargs() == {"endpoint": "telemetry.googleapis.com:443", "credentials": creds}


def test_exporter_uses_plaintext_collector_endpoint(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://otel-collector.example:4317")
    monkeypatch.setattr(otel_setup, "_get_channel_credentials", _no_google_credentials)
    assert otel_setup._exporter_kwargs() == {"endpoint": "http://otel-collector.example:4317", "insecure": True}


def test_exporter_uses_tls_collector_endpoint(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "https://otel-collector.example:4317")
    monkeypatch.setattr(otel_setup, "_get_channel_credentials", _no_google_credentials)
    assert otel_setup._exporter_kwargs() == {"endpoint": "https://otel-collector.example:4317", "insecure": False}


def test_exporters_accept_the_collector_arguments(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    kwargs = otel_setup._exporter_kwargs()
    OTLPSpanExporter(**kwargs).shutdown()
    OTLPMetricExporter(**kwargs).shutdown()
