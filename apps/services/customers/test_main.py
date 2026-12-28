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
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

_SERVICE_DIR = str(Path(__file__).resolve().parent)
if _SERVICE_DIR not in sys.path:
    sys.path.insert(0, _SERVICE_DIR)

import otel_setup  # noqa: E402
from caller_guard import Allowlist, CallerGuard  # noqa: E402

# Patch telemetry before importing main to avoid GCP API calls during testing.
with patch("otel_setup.init_telemetry", return_value=MagicMock()):
    import main  # noqa: E402
    from main import (  # noqa: E402
        USER_CREDENTIAL_HEADER,
        UserContextMiddleware,
        _get_customer,
        _lookup_customer_by_email,
        app,
    )

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
SYNTHETIC_TOKEN = "synthetic-user-token-7c2e"  # not a real credential


def _stripped_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"Bearer {header}.{payload}.SIGNATURE_REMOVED_BY_GOOGLE"


def _probe_client() -> tuple[TestClient, list]:
    seen: list = []

    async def probe(request):
        seen.append(request.scope["state"].get("user_context"))
        return JSONResponse({"status": "ok"})

    return TestClient(UserContextMiddleware(Starlette(routes=[Route("/probe", probe)]))), seen


# ---------------------------------------------------------------------------
# UserContextMiddleware tests
# ---------------------------------------------------------------------------


def test_user_context_logged_without_its_value(caplog, capsys):
    client, seen = _probe_client()
    with caplog.at_level("DEBUG"):
        assert client.get("/probe", headers={USER_CREDENTIAL_HEADER: SYNTHETIC_TOKEN}).status_code == 200
    assert seen == [True]
    assert "User context received" in caplog.text
    out = capsys.readouterr()
    assert SYNTHETIC_TOKEN not in caplog.text + out.out + out.err
    assert all(SYNTHETIC_TOKEN not in str(r.args) for r in caplog.records)


def test_no_user_context_without_the_header(caplog):
    client, seen = _probe_client()
    with caplog.at_level("DEBUG"):
        assert client.get("/probe", headers={"X-Other-Header": "x"}).status_code == 200
    assert seen == [False]
    assert "User context received" not in caplog.text


# ---------------------------------------------------------------------------
# Customer helper tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("customer_id", "name", "email", "tier", "region"),
    [
        ("CUST-1001", "Camila Rocha", "camila.rocha@example.com", "gold", "BR"),
        ("CUST-1002", "Mateo Alvarez", "mateo.alvarez@example.com", "platinum", "MX"),
        ("CUST-1003", "Priya Nair", "priya.nair@example.com", "standard", "US"),
        ("CUST-1004", "Lucas Meyer", "lucas.meyer@example.com", "standard", "DE"),
    ],
)
def test_get_customer_all_four_fixtures(customer_id, name, email, tier, region):
    result = _get_customer(customer_id)
    assert result["status"] == "success"
    customer = result["customer"]
    assert customer["customer_id"] == customer_id
    assert customer["name"] == name
    assert customer["email"] == email
    assert customer["tier"] == tier
    assert customer["region"] == region
    assert customer["member_since"]
    assert customer["user_context_present"] is False
    assert result["metadata"]["user_context_verified"] is False


def test_get_customer_case_insensitive():
    result = _get_customer(" cust-1001 ")
    assert result["status"] == "success"
    assert result["customer"]["name"] == "Camila Rocha"


def test_get_customer_not_found():
    result = _get_customer("CUST-9999")
    assert result["status"] == "error"
    assert "not found" in result["error"].lower()


def test_lookup_customer_by_email():
    result = _lookup_customer_by_email("MATEO.ALVAREZ@EXAMPLE.COM")
    assert result["status"] == "success"
    assert result["customer"]["customer_id"] == "CUST-1002"
    assert result["customer"]["tier"] == "platinum"


def test_lookup_customer_by_email_not_found():
    result = _lookup_customer_by_email("nobody@example.com")
    assert result["status"] == "error"


# ---------------------------------------------------------------------------
# HTTP /health, MCP protocol with UserContextMiddleware, tools.json, CallerGuard
# ---------------------------------------------------------------------------


def test_health_endpoint():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_mcp_tool_reflects_user_context_header(caplog, capsys):
    # Middleware propagation test; the served CallerGuard boundary is exercised with signed tokens
    # in packages/esmeralda/tests/test_mcp_authz.py.
    with TestClient(main.app.app) as client:
        # Without user context header
        resp_without = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_customer", "arguments": {"customer_id": "CUST-1001"}},
            },
        )
        assert resp_without.status_code == 200
        data_without = json.loads(resp_without.json()["result"]["content"][0]["text"])
        assert data_without["customer"]["user_context_present"] is False
        assert data_without["metadata"]["user_context_verified"] is False

        # With user context header
        with caplog.at_level("DEBUG"):
            resp_with = client.post(
                "/mcp",
                headers={**MCP_HEADERS, USER_CREDENTIAL_HEADER: SYNTHETIC_TOKEN},
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "lookup_customer_by_email",
                        "arguments": {"email": "camila.rocha@example.com"},
                    },
                },
            )
        assert resp_with.status_code == 200
        data_with = json.loads(resp_with.json()["result"]["content"][0]["text"])
        assert data_with["customer"]["customer_id"] == "CUST-1001"
        assert data_with["customer"]["user_context_present"] is True
        assert data_with["metadata"]["user_context_verified"] is True
        out = capsys.readouterr()
        assert SYNTHETIC_TOKEN not in caplog.text + out.out + out.err


def test_tools_json_matches_tool_signatures():
    spec = json.loads((Path(__file__).parent / "tools.json").read_text())
    by_name = {t["name"]: t for t in spec["tools"]}
    assert set(by_name) == {"get_customer", "lookup_customer_by_email"}
    assert set(by_name["get_customer"]["inputSchema"]["properties"]) == set(
        inspect.signature(_get_customer).parameters
    )
    assert set(by_name["lookup_customer_by_email"]["inputSchema"]["properties"]) == set(
        inspect.signature(_lookup_customer_by_email).parameters
    )


def test_caller_guard_allow_and_deny():
    assert isinstance(main.app, CallerGuard)
    assert isinstance(main.app.app, UserContextMiddleware)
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
