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
    from main import _get_policy, _search_policies, app  # noqa: E402

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _stripped_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return f"Bearer {header}.{payload}.SIGNATURE_REMOVED_BY_GOOGLE"


# ---------------------------------------------------------------------------
# Policy helper tests
# ---------------------------------------------------------------------------


def test_search_policies_by_keyword():
    result = _search_policies("return window")
    assert result["status"] == "success"
    assert result["total_results"] >= 1
    ids = [p["policy_id"] for p in result["results"]]
    assert "POL-RETURNS" in ids


def test_search_policies_with_category_filter():
    result = _search_policies("threshold", category="refunds")
    assert result["status"] == "success"
    assert result["total_results"] == 1
    assert result["results"][0]["policy_id"] == "POL-REFUNDS"


def test_search_policies_unknown_category_returns_empty():
    result = _search_policies("return", category="nonexistent")
    assert result["status"] == "success"
    assert result["total_results"] == 0
    assert result["results"] == []


def test_search_policies_empty_query_lists_all_six():
    result = _search_policies("")
    assert result["status"] == "success"
    assert result["total_results"] == 6
    ids = {p["policy_id"] for p in result["results"]}
    assert ids == {
        "POL-RETURNS",
        "POL-REFUNDS",
        "POL-WARRANTY",
        "POL-SHIPPING",
        "POL-PRIVACY",
        "POL-CANCELLATION",
    }


@pytest.mark.parametrize(
    "policy_id",
    ["POL-RETURNS", "POL-REFUNDS", "POL-WARRANTY", "POL-SHIPPING", "POL-PRIVACY", "POL-CANCELLATION"],
)
def test_get_policy_all_six(policy_id):
    result = _get_policy(policy_id)
    assert result["status"] == "success"
    assert result["policy"]["policy_id"] == policy_id
    assert result["policy"]["rules"]
    assert result["policy"]["content"]


def test_get_policy_case_insensitive():
    result = _get_policy("  pol-warranty ")
    assert result["status"] == "success"
    assert result["policy"]["policy_id"] == "POL-WARRANTY"


def test_get_policy_not_found():
    result = _get_policy("POL-UNKNOWN")
    assert result["status"] == "error"
    assert "not found" in result["error"].lower()


# ---------------------------------------------------------------------------
# HTTP /health, MCP protocol, tools.json parity, and CallerGuard
# ---------------------------------------------------------------------------


def test_health_endpoint():
    with TestClient(app) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_mcp_tools_list_and_call():
    with TestClient(app) as client:
        list_resp = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert tool_names == {"search_policies", "get_policy"}

        call_resp = client.post(
            "/mcp",
            headers=MCP_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_policy", "arguments": {"policy_id": "POL-RETURNS"}},
            },
        )
        assert call_resp.status_code == 200
        payload = json.loads(call_resp.json()["result"]["content"][0]["text"])
        assert payload["status"] == "success"
        assert payload["policy"]["policy_id"] == "POL-RETURNS"


def test_tools_json_matches_tool_signatures():
    spec = json.loads((Path(__file__).parent / "tools.json").read_text())
    by_name = {t["name"]: t for t in spec["tools"]}
    assert set(by_name) == {"search_policies", "get_policy"}
    assert set(by_name["search_policies"]["inputSchema"]["properties"]) == set(
        inspect.signature(_search_policies).parameters
    )
    assert set(by_name["get_policy"]["inputSchema"]["properties"]) == set(inspect.signature(_get_policy).parameters)


def test_caller_guard_allow_and_deny():
    assert isinstance(main.app, CallerGuard)
    allowlist = Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "callers": [
                {
                    "principal": "sa-support@example.iam.gserviceaccount.com",
                    "caller": "support-assistant",
                    "team": "cx",
                    "cost_centers": ["cc-cx"],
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
            headers={**MCP_HEADERS, "Authorization": _stripped_jwt("intruder@example.iam.gserviceaccount.com")},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert denied.status_code == 403
        allowed = client.post(
            "/mcp",
            headers={**MCP_HEADERS, "Authorization": _stripped_jwt("sa-support@example.iam.gserviceaccount.com")},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert allowed.status_code == 200
        assert allowed.headers.get("x-esmeralda-billed-team") == "cx"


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
