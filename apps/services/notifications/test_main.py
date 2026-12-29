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

import base64
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from starlette.testclient import TestClient

import otel_setup
from caller_guard import Allowlist, CallerGuard

# Patch telemetry before importing main to avoid GCP API calls during testing.
with patch("otel_setup.init_telemetry", return_value=MagicMock()):
    from main import (
        _create_support_ticket_note,
        _list_notifications,
        _send_customer_update,
        _starlette,
        app,
        reset_notifications,
    )


@pytest.fixture(autouse=True)
def _clean_notifications():
    reset_notifications()
    yield
    reset_notifications()


def _make_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256"}).encode()).decode().rstrip("=")
    claims = json.dumps({"email": email, "email_verified": True}).encode()
    payload = base64.urlsafe_b64encode(claims).decode().rstrip("=")
    return f"{header}.{payload}.sig"


def _mcp_headers() -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }


# ---------------------------------------------------------------------------
# Notification & ticket note logic tests
# ---------------------------------------------------------------------------


def test_send_customer_update_and_list():
    receipt = _send_customer_update(
        "cust-1001",
        "Refund Approved",
        "Your refund REF-2026-9001 for ORD-2026-4102 has been approved.",
    )
    assert receipt["status"] == "sent"
    assert receipt["notification_id"] == "NTF-1001"
    assert receipt["customer_id"] == "CUST-1001"
    assert receipt["channel"] == "email"

    sms_receipt = _send_customer_update(
        "CUST-1001",
        "SMS Update",
        "Refund processed.",
        channel="sms",
    )
    assert sms_receipt["notification_id"] == "NTF-1002"
    assert sms_receipt["channel"] == "sms"

    _send_customer_update("CUST-1002", "Other", "Other customer update", channel="push")

    listing = _list_notifications("cust-1001")
    assert listing["customer_id"] == "CUST-1001"
    assert listing["count"] == 2
    assert [n["notification_id"] for n in listing["notifications"]] == ["NTF-1001", "NTF-1002"]


def test_send_customer_update_validation():
    bad_channel = _send_customer_update("CUST-1001", "Subject", "Body", channel="fax")
    assert bad_channel["status"] == "error"
    assert "Unsupported channel" in bad_channel["error"]

    empty_customer = _send_customer_update("   ", "Subject", "Body")
    assert empty_customer["status"] == "error"


def test_list_notifications_empty():
    listing = _list_notifications("CUST-9999")
    assert listing == {"customer_id": "CUST-9999", "count": 0, "notifications": []}


def test_create_support_ticket_note():
    note = _create_support_ticket_note(
        "ord-2026-4102",
        "Approved instant refund for warped vinyl LP sleeve.",
        category="refunds",
    )
    assert note["status"] == "recorded"
    assert note["ticket_note_id"] == "TKT-2001"
    assert note["order_id"] == "ORD-2026-4102"
    assert note["category"] == "refunds"

    empty_order = _create_support_ticket_note("  ", "Summary")
    assert empty_order["status"] == "error"


# ---------------------------------------------------------------------------
# HTTP / MCP endpoint & tools.json tests
# ---------------------------------------------------------------------------


def test_health_endpoint():
    with TestClient(app) as client:
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}


def test_mcp_tools_list_matches_tools_json():
    tools_spec = json.loads((Path(__file__).parent / "tools.json").read_text())
    expected_names = {tool["name"] for tool in tools_spec["tools"]}
    with TestClient(app) as client:
        response = client.post(
            "/mcp",
            headers=_mcp_headers(),
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert response.status_code == 200
        tools = response.json()["result"]["tools"]
        assert {t["name"] for t in tools} == expected_names


def test_mcp_tool_call_send_and_list():
    # Business-response test; the served CallerGuard boundary is exercised with signed tokens
    # in packages/esmeralda/tests/test_mcp_authz.py.
    with TestClient(app.app) as client:
        send_resp = client.post(
            "/mcp",
            headers=_mcp_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "send_customer_update",
                    "arguments": {
                        "customer_id": "CUST-1001",
                        "subject": "Order Update",
                        "message": "Your refund is on the way.",
                    },
                },
            },
        )
        assert send_resp.status_code == 200
        sent = json.loads(send_resp.json()["result"]["content"][0]["text"])
        assert sent["notification_id"] == "NTF-1001"

        list_resp = client.post(
            "/mcp",
            headers=_mcp_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "list_notifications",
                    "arguments": {"customer_id": "CUST-1001"},
                },
            },
        )
        assert list_resp.status_code == 200
        listed = json.loads(list_resp.json()["result"]["content"][0]["text"])
        assert listed["count"] == 1


# ---------------------------------------------------------------------------
# CallerGuard allow / deny tests
# ---------------------------------------------------------------------------


def test_caller_guard_allow_and_deny():
    allowlist = Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "token_validated_by": "cloud_run_iam",
            "callers": [
                {
                    "principal": "order-ops@example.iam.gserviceaccount.com",
                    "caller": "order-ops-specialist",
                    "team": "ai-coe",
                    "cost_centers": ["cc-ai-coe"],
                }
            ],
        }
    )
    guarded = CallerGuard(_starlette, allowlist=allowlist)
    mcp_body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}

    with TestClient(guarded) as client:
        assert client.get("/health").status_code == 200

        unverified = client.post("/mcp", headers=_mcp_headers(), json=mcp_body)
        assert unverified.status_code == 401
        assert unverified.json()["reason"] == "unverified"

        unmapped = client.post(
            "/mcp",
            headers={**_mcp_headers(), "Authorization": f"Bearer {_make_jwt('intruder@example.com')}"},
            json=mcp_body,
        )
        assert unmapped.status_code == 403
        assert unmapped.json()["reason"] == "unmapped"

        allowed = client.post(
            "/mcp",
            headers={
                **_mcp_headers(),
                "Authorization": f"Bearer {_make_jwt('order-ops@example.iam.gserviceaccount.com')}",
            },
            json=mcp_body,
        )
        assert allowed.status_code == 200
        assert allowed.headers["x-esmeralda-billed-team"] == "ai-coe"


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
