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
    from main import _check_eligibility, _initiate_refund, _starlette, app, reset_refunds


@pytest.fixture(autouse=True)
def _clean_refunds():
    reset_refunds()
    yield
    reset_refunds()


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
# Eligibility logic tests
# ---------------------------------------------------------------------------


def test_eligibility_auto_approve_within_window():
    result = _check_eligibility("ORD-2026-4102", "item arrived damaged", customer_tier="gold")
    assert result["eligible"] is True
    assert result["approval_path"] == "auto_approve"
    assert result["policy_applied"] == "standard_30_day_window"
    assert result["order_amount"] == 189.90
    assert result["auto_approve_limit"] == 500.0


def test_eligibility_outside_window_non_defect_denied():
    result = _check_eligibility("ORD-2026-3890", "changed my mind", customer_tier="gold")
    assert result["eligible"] is False
    assert result["reason"] == "outside_return_window"
    assert result["days_since_delivery"] == 48


def test_eligibility_outside_window_defect_within_warranty_allowed():
    result = _check_eligibility("ORD-2026-3890", "grinder burrs are defective under warranty", customer_tier="gold")
    assert result["eligible"] is True
    assert result["policy_applied"] == "warranty_defect_exception"
    assert result["approval_path"] == "auto_approve"


def test_eligibility_high_value_requires_supervisor_approval():
    result = _check_eligibility("ORD-2026-4155", "shutter mechanism jammed", customer_tier="platinum")
    assert result["eligible"] is True
    assert result["approval_path"] == "supervisor_approval"
    assert result["order_amount"] == 649.00
    assert result["auto_approve_limit"] == 500.0


def test_eligibility_shipped_in_transit_denied():
    result = _check_eligibility("ORD-2026-4201", "delayed shipment", customer_tier="standard")
    assert result["eligible"] is False
    assert result["reason"] == "order_in_transit"


def test_eligibility_already_refunded_denied():
    result = _check_eligibility("ORD-2026-3999", "duplicate request", customer_tier="standard")
    assert result["eligible"] is False
    assert result["reason"] == "already_refunded"


def test_eligibility_unknown_order_denied():
    result = _check_eligibility("ORD-9999-0000", "damaged")
    assert result["eligible"] is False
    assert result["reason"] == "order_not_found"


# ---------------------------------------------------------------------------
# Refund initiation & idempotency tests
# ---------------------------------------------------------------------------


def test_initiate_refund_auto_approved_and_idempotent():
    first = _initiate_refund("ORD-2026-4102", "warped vinyl sleeve and surface scratch", 189.90, customer_tier="gold")
    assert first["status"] == "approved"
    assert first["approval_path"] == "auto_approve"
    assert first["refund_id"] == "REF-2026-9001"
    assert first["duplicate"] is False

    second = _initiate_refund("ord-2026-4102", "warped vinyl sleeve and surface scratch", 189.90, customer_tier="gold")
    assert second["refund_id"] == first["refund_id"]
    assert second["status"] == "approved"
    assert second["duplicate"] is True

    # Eligibility now reports already_refunded
    elig = _check_eligibility("ORD-2026-4102", "damaged")
    assert elig["eligible"] is False
    assert elig["reason"] == "already_refunded"


def test_initiate_refund_pending_supervisor_approval():
    result = _initiate_refund("ORD-2026-4155", "jammed camera shutter", 649.00, customer_tier="platinum")
    assert result["status"] == "pending_approval"
    assert result["approval_path"] == "supervisor_approval"
    assert result["refund_id"].startswith("REF-2026-")
    assert result["duplicate"] is False


def test_initiate_refund_denied_for_ineligible_and_invalid_amounts():
    assert _initiate_refund("ORD-2026-4201", "delayed", 42.00)["status"] == "denied"
    assert _initiate_refund("ORD-2026-3999", "duplicate", 120.00)["reason"] == "already_refunded"
    assert _initiate_refund("ORD-2026-4102", "damaged", 0)["reason"] == "invalid_amount"
    assert _initiate_refund("ORD-2026-4102", "damaged", 999.99)["reason"] == "amount_exceeds_order_total"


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


def test_mcp_tool_call_initiate_refund():
    # Business-response test; the served CallerGuard boundary is exercised with signed tokens
    # in packages/esmeralda/tests/test_mcp_authz.py.
    with TestClient(app.app) as client:
        response = client.post(
            "/mcp",
            headers=_mcp_headers(),
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "initiate_refund",
                    "arguments": {
                        "order_id": "ORD-2026-4102",
                        "reason": "warped vinyl sleeve",
                        "amount": 189.90,
                        "customer_tier": "gold",
                    },
                },
            },
        )
        assert response.status_code == 200
        payload = json.loads(response.json()["result"]["content"][0]["text"])
        assert payload["status"] == "approved"
        assert payload["refund_id"] == "REF-2026-9001"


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
        # /health is exempt
        assert client.get("/health").status_code == 200

        # Missing auth -> 401 unverified
        unverified = client.post("/mcp", headers=_mcp_headers(), json=mcp_body)
        assert unverified.status_code == 401
        assert unverified.json()["reason"] == "unverified"

        # Unmapped caller -> 403 unmapped
        unmapped = client.post(
            "/mcp",
            headers={**_mcp_headers(), "Authorization": f"Bearer {_make_jwt('intruder@example.com')}"},
            json=mcp_body,
        )
        assert unmapped.status_code == 403
        assert unmapped.json()["reason"] == "unmapped"

        # Allowlisted caller -> 200 + X-Esmeralda-Billed-Team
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
