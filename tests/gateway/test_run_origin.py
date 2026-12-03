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

"""Agent factory run origin on the Envoy MCP path (usage.lua), in a real envoy: the payer comes from
the verified caller's catalog team, the declared run headers are checked, stripped and recorded."""

import json
from pathlib import Path

import jsonschema
import pytest
from test_usage import request_record, token

FACTORY_SA = "fa-ec-bld-dev@example-factory.iam.gserviceaccount.com"
FACTORY_GKE_SPIFFE_SUB = (
    "spiffe://agents.global.org-1234567890.system.id.goog/resources/container/projects/999999/"
    "locations/us-central1-c/clusters/gke-scion-factory-dev/ns/scion-agents/sa/fa-ec-bld-dev"
)
FACTORY_GKE_PRINCIPAL = "principal://" + FACTORY_GKE_SPIFFE_SUB.removeprefix("spiffe://")
OUTSIDER = "sa-test-vm@example-project.iam.gserviceaccount.com"
CALLER_TEAMS = {
    FACTORY_SA: {
        "team": "esmeralda-contributors",
        "cost_centers": ["cc-esmeralda-contributors", "cc-ec-research"],
        "owner_team": "platform",
    },
    FACTORY_GKE_PRINCIPAL: {
        "team": "esmeralda-contributors",
        "cost_centers": ["cc-esmeralda-contributors", "cc-ec-research"],
        "owner_team": "platform",
    },
}
ROOT = "0b6f3c1e-2d4a-4c1b-9f6e-7a8b9c0d1e2f"
RUN_HEADERS = {
    "X-Esmeralda-Billed-Team": "esmeralda-contributors",
    "X-Esmeralda-Cost-Center": "cc-ec-research",
    "X-Esmeralda-Scion-Project": "5c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f",
    "X-Esmeralda-Origin": "ui",
    "X-Esmeralda-Initiated-By": "camila.rocha@example.com",
    "X-Esmeralda-Root-Run": ROOT,
    "X-Esmeralda-Run": "launch-7f3a",
    "X-Esmeralda-Parent-Run": ROOT,
    "X-Esmeralda-Agent": "esmeralda-builder",
    "X-Esmeralda-Issue": "150",
}
STRIPPED = [name.lower() for name in RUN_HEADERS if name != "X-Esmeralda-Cost-Center"]


@pytest.fixture(scope="module")
def validator():
    schema = json.loads((Path(__file__).resolve().parents[2] / "contracts/usage-event.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())


def _gateway(start_variant, mode):
    return start_variant(
        f"run-origin-{mode}", token_validated_by_cloud_run_iam=True, caller_teams=CALLER_TEAMS, run_origin_mode=mode
    )


@pytest.fixture(scope="module")
def flag_gateway(start_variant):
    return _gateway(start_variant, "flag")


@pytest.fixture(scope="module")
def enforce_gateway(start_variant):
    return _gateway(start_variant, "enforce")


@pytest.fixture(scope="module")
def off_gateway(start_variant):
    return _gateway(start_variant, "off")


def _headers(principal=FACTORY_SA, **changes):
    headers = {"Authorization": "Bearer " + token({"email": principal}), **RUN_HEADERS}
    for name, value in changes.items():
        header = "X-Esmeralda-" + name.replace("_", "-")
        if value is None:
            headers.pop(header, None)
        else:
            headers[header] = value
    return headers


def test_valid_run_is_recorded_and_stripped(flag_gateway, mcp_upstream, validator):
    response, record = request_record(flag_gateway, validator, headers=_headers())
    assert response.status_code == 200
    assert record["caller"] == {"principal": FACTORY_SA, "team": "esmeralda-contributors", "verified": True}
    assert record["billing"] == {
        "team": "esmeralda-contributors",
        "cost_center": "cc-ec-research",
        "cost_center_defaulted": False,
        "status": "catalog_checked",
        "source": "principal",
    }
    assert record["run"] == {
        "origin": "ui",
        "initiated_by": "camila.rocha@example.com",
        "root_run": ROOT,
        "run": "launch-7f3a",
        "parent_run": ROOT,
        "agent": "esmeralda-builder",
        "issue": "150",
        "scion_project": "5c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f",
    }
    upstream_headers = mcp_upstream.last.headers
    assert not [name for name in STRIPPED if name in upstream_headers]
    # The MCP server's caller guard still checks the declared cost centre.
    assert upstream_headers["x-esmeralda-cost-center"] == "cc-ec-research"


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"Billed-Team": "cx"}, "payer_mismatch"),
        ({"Billed-Team": None}, "payer_missing"),
        ({"Cost-Center": "cc-cx-br"}, "cost_center_invalid"),
        ({"Origin": "phone"}, "attribution_malformed"),
        ({"Run": None, "Root-Run": None}, "run_missing"),
    ],
)
def test_flag_mode_allows_and_marks_mismatches(flag_gateway, mcp_upstream, validator, changes, reason):
    response, record = request_record(flag_gateway, validator, headers=_headers(**changes))
    assert response.status_code == 200
    assert record["billing"]["team"] == "esmeralda-contributors"  # never the declared payer
    assert record["billing"]["status"] == "rejected_would_be"
    assert record["billing"]["reason"] == reason
    assert "phone" not in json.dumps(record)


def test_flag_mode_tolerates_a_caller_without_run_headers(flag_gateway, mcp_upstream, validator):
    headers = {"Authorization": "Bearer " + token({"email": FACTORY_SA})}
    response, record = request_record(flag_gateway, validator, headers=headers)
    assert response.status_code == 200
    assert record["billing"]["reason"] == "payer_missing"
    assert record["billing"]["cost_center"] == "cc-esmeralda-contributors"
    assert record["billing"]["cost_center_defaulted"] is True
    assert "run" not in record


def test_enforce_mode_rejects_a_forged_payer(enforce_gateway, mcp_upstream, validator):
    mcp_upstream.reset()
    response, record = request_record(enforce_gateway, validator, headers=_headers(Billed_Team="cx"))
    assert response.status_code == record["http"]["response.status_code"] == 403
    assert response.json() == {"error": "run_origin_rejected", "reason": "payer_mismatch"}
    assert record["billing"]["status"] == "rejected"
    assert not mcp_upstream.requests


def test_enforce_mode_allows_a_valid_run(enforce_gateway, mcp_upstream, validator):
    response, record = request_record(enforce_gateway, validator, headers=_headers())
    assert response.status_code == 200
    assert record["billing"]["status"] == "catalog_checked"


def test_callers_outside_the_factory_are_exempt(enforce_gateway, mcp_upstream, validator):
    response, record = request_record(
        enforce_gateway, validator, headers=_headers(principal=OUTSIDER, Billed_Team="forged")
    )
    assert response.status_code == 200
    assert record["caller"] == {"principal": OUTSIDER, "verified": True}
    assert "billing" not in record and "run" not in record
    # Run headers are stripped for every caller.
    assert "x-esmeralda-billed-team" not in mcp_upstream.last.headers


def test_off_mode_checks_nothing_but_names_the_verified_team(off_gateway, mcp_upstream, validator):
    response, record = request_record(off_gateway, validator, headers=_headers(Billed_Team="cx"))
    assert response.status_code == 200
    assert record["caller"]["team"] == "esmeralda-contributors"
    assert "billing" not in record and "run" not in record


def test_unverified_callers_are_never_checked(start_variant, mcp_upstream, validator):
    """Without the Cloud Run IAM trust boundary there is no verified caller, so nothing to check."""
    gateway = start_variant("run-origin-local", caller_teams=CALLER_TEAMS, run_origin_mode="enforce")
    response, record = request_record(gateway, validator, headers=_headers(Billed_Team="cx"))
    assert response.status_code == 200
    assert record["caller"] == {"verified": False}
    assert "billing" not in record


def test_gke_spiffe_factory_caller_valid_run_and_forged_payer_rejected(enforce_gateway, mcp_upstream, validator):
    """GKE SPIFFE principals (spiffe:// -> principal://) get run-origin enforcement and token forwarding."""
    spiffe_bearer = "Bearer " + token({"sub": FACTORY_GKE_SPIFFE_SUB})
    valid_headers = {"Authorization": spiffe_bearer, **RUN_HEADERS}
    response, record = request_record(enforce_gateway, validator, headers=valid_headers)
    assert response.status_code == 200
    assert record["caller"] == {"principal": FACTORY_GKE_PRINCIPAL, "team": "esmeralda-contributors", "verified": True}
    assert record["billing"]["team"] == "esmeralda-contributors"
    assert record["billing"]["status"] == "catalog_checked"
    assert record["billing"]["cost_center"] == "cc-ec-research"
    assert record["run"]["root_run"] == ROOT
    # Original SPIFFE bearer token and cost center pass unchanged to the upstream MCP (CallerGuard).
    assert mcp_upstream.last.headers["authorization"] == spiffe_bearer
    assert mcp_upstream.last.headers["x-esmeralda-cost-center"] == "cc-ec-research"
    assert not [name for name in STRIPPED if name in mcp_upstream.last.headers]

    # Forged billed team is rejected fail-closed with 403 before reaching the upstream MCP.
    mcp_upstream.reset()
    forged_headers = {**valid_headers, "X-Esmeralda-Billed-Team": "cx"}
    denied, denied_record = request_record(enforce_gateway, validator, headers=forged_headers)
    assert denied.status_code == denied_record["http"]["response.status_code"] == 403
    assert denied.json() == {"error": "run_origin_rejected", "reason": "payer_mismatch"}
    assert denied_record["caller"]["principal"] == FACTORY_GKE_PRINCIPAL
    assert denied_record["billing"]["status"] == "rejected"
    assert not mcp_upstream.requests
