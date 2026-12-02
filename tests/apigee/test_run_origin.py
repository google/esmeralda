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

"""Agent factory run origin at the llm-gateway (JS-Validate-Run-Origin): the payer comes from the
verified caller's catalog team, declared run headers are checked, stripped, and recorded."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from apigee_harness import render_message_template, run_apigee_js

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLE = REPO_ROOT / "apps" / "apigee" / "proxies" / "llm-gateway" / "apiproxy"
VALIDATE_JS = BUNDLE / "resources" / "jsc" / "validate-run-origin.js"
USAGE_JS = BUNDLE / "resources" / "jsc" / "usage-context.js"
MODULE = REPO_ROOT / "infrastructure" / "modules" / "5-workloads" / "apigee" / "capabilities" / "llm-gateway"

FACTORY_SA = "fa-ec-bld-dev@example-factory.iam.gserviceaccount.com"
OTHER_SA = "fa-ec-lead-dev@example-factory.iam.gserviceaccount.com"
CALLER_TEAMS = (
    f"{OTHER_SA}=esmeralda-contributors/cc-esmeralda-contributors/ai-coe,"
    f"{FACTORY_SA}=esmeralda-contributors/cc-esmeralda-contributors|cc-ec-research/platform"
)
ROOT = "0b6f3c1e-2d4a-4c1b-9f6e-7a8b9c0d1e2f"
RUN_HEADERS = {
    "Billed-Team": "esmeralda-contributors",
    "Cost-Center": "cc-ec-research",
    "Scion-Project": "5c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f",
    "Origin": "trigger:github",
    "Initiated-By": "camila.rocha@example.com",
    "Root-Run": ROOT,
    "Run": "launch-7f3a",
    "Parent-Run": ROOT,
    "Agent": "esmeralda-builder",
    "Issue": "150",
}


def _validate(mode: str | None = "flag", headers: dict[str, str] | None = None, **flow: Any) -> dict[str, Any]:
    state: dict[str, Any] = {
        "llmgw.caller.principal": FACTORY_SA,
        "llmgw.caller.workload": "esmeralda-builder",
        "llmgw.caller_teams": CALLER_TEAMS,
        "llmgw.denied.reason": "",
    }
    if mode is not None:
        state["llmgw.run_origin_mode"] = mode
    for name, value in (RUN_HEADERS if headers is None else headers).items():
        state[f"request.header.X-Esmeralda-{name}"] = value
    state.update(flow)
    return run_apigee_js(VALIDATE_JS, {k: v for k, v in state.items() if v is not None})


def _fragment(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    raw = state[f"usage.{name}_fields"]
    if not raw:
        return None
    assert raw.endswith(",")
    return json.loads("{" + raw[:-1] + "}")[name]


def test_valid_run_is_catalog_checked_and_recorded() -> None:
    state = _validate()
    assert state["llmgw.denied.reason"] == ""
    assert state["llmgw.caller.team"] == "esmeralda-contributors"
    assert state["llmgw.caller.owner_team"] == "platform"
    assert _fragment(state, "billing") == {
        "team": "esmeralda-contributors",
        "cost_center": "cc-ec-research",
        "cost_center_defaulted": False,
        "status": "catalog_checked",
        "source": "principal",
    }
    assert _fragment(state, "run") == {
        "origin": "trigger:github",
        "initiated_by": "camila.rocha@example.com",
        "root_run": ROOT,
        "run": "launch-7f3a",
        "parent_run": ROOT,
        "agent": "esmeralda-builder",
        "issue": "150",
        "scion_project": "5c1d2e3f-4a5b-6c7d-8e9f-0a1b2c3d4e5f",
    }
    assert state["llmgw.run.conversation"] == "launch-7f3a"


def test_missing_cost_center_uses_the_team_default() -> None:
    headers = {k: v for k, v in RUN_HEADERS.items() if k != "Cost-Center"}
    billing = _fragment(_validate(headers=headers), "billing")
    assert billing["cost_center"] == "cc-esmeralda-contributors"
    assert billing["cost_center_defaulted"] is True
    assert billing["status"] == "catalog_checked"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"Billed-Team": None}, "payer_missing"),
        ({"Billed-Team": "cx"}, "payer_mismatch"),
        ({"Billed-Team": "CX Team"}, "attribution_malformed"),
        ({"Cost-Center": "cc-cx-br"}, "cost_center_invalid"),
        ({"Origin": "phone"}, "attribution_malformed"),
        ({"Run": "bad run id"}, "attribution_malformed"),
        ({"Initiated-By": "evil\u0007bell"}, "attribution_malformed"),
        ({"Run": None, "Root-Run": None}, "run_missing"),
        ({"Agent": "esmeralda-lead"}, "agent_mismatch"),
    ],
)
def test_flag_mode_allows_and_marks_mismatches(change: dict[str, str | None], reason: str) -> None:
    headers = {k: v for k, v in {**RUN_HEADERS, **change}.items() if v is not None}
    state = _validate(headers=headers)
    assert state["llmgw.denied.reason"] == ""
    billing = _fragment(state, "billing")
    # The payer is the verified caller's team whatever the header says.
    assert billing["team"] == "esmeralda-contributors"
    assert billing["status"] == "rejected_would_be"
    assert billing["reason"] == reason
    # Malformed values are never recorded.
    run = _fragment(state, "run") or {}
    for name, value in change.items():
        if value is not None and reason == "attribution_malformed":
            assert value not in run.values()


def test_flag_mode_tolerates_a_caller_that_sends_no_headers() -> None:
    state = _validate(headers={})
    assert state["llmgw.denied.reason"] == ""
    billing = _fragment(state, "billing")
    assert billing["status"] == "rejected_would_be" and billing["reason"] == "payer_missing"
    assert billing["cost_center_defaulted"] is True
    assert _fragment(state, "run") is None
    assert state["llmgw.run.conversation"] == ""


def test_enforce_mode_rejects_a_forged_payer() -> None:
    state = _validate(mode="enforce", headers={**RUN_HEADERS, "Billed-Team": "cx"})
    assert state["llmgw.denied.reason"] == "run_origin_rejected"
    assert state["llmgw.run_origin.reason"] == "payer_mismatch"
    assert _fragment(state, "billing")["status"] == "rejected"


def test_enforce_mode_allows_a_valid_run() -> None:
    state = _validate(mode="enforce")
    assert state["llmgw.denied.reason"] == ""
    assert _fragment(state, "billing")["status"] == "catalog_checked"


def test_enforce_mode_keeps_an_earlier_denial() -> None:
    state = _validate(mode="enforce", headers={}, **{"llmgw.denied.reason": "target_not_allowed"})
    assert state["llmgw.denied.reason"] == "target_not_allowed"


@pytest.mark.parametrize("mode", [None, "off", "OFF?", ""])
def test_off_mode_checks_nothing_but_still_names_the_verified_team(mode: str | None) -> None:
    state = _validate(mode=mode, headers={**RUN_HEADERS, "Billed-Team": "cx"})
    assert state["llmgw.denied.reason"] == ""
    assert state["usage.billing_fields"] == "" and state["usage.run_fields"] == ""
    assert state["llmgw.caller.team"] == "esmeralda-contributors"


@pytest.mark.parametrize(
    "flow",
    [
        {"llmgw.caller.principal": "sa-test-vm@example-project.iam.gserviceaccount.com"},
        {"llmgw.caller.principal": ""},
        {"llmgw.caller_teams": "none"},
        {"llmgw.caller_teams": None},
    ],
)
def test_callers_outside_the_factory_are_exempt(flow: dict[str, Any]) -> None:
    state = _validate(mode="enforce", headers={"Billed-Team": "forged"}, **flow)
    assert state["llmgw.denied.reason"] == ""
    assert state["llmgw.run_origin.status"] == "exempt"
    assert state["usage.billing_fields"] == "" and state["usage.run_fields"] == ""
    assert state["llmgw.caller.team"] == ""


def test_a_principal_must_match_exactly() -> None:
    state = _validate(**{"llmgw.caller.principal": "x" + FACTORY_SA})
    assert state["llmgw.run_origin.status"] == "exempt"


def test_hostile_header_values_cannot_break_the_record() -> None:
    state = _validate(headers={**RUN_HEADERS, "Initiated-By": 'a"},"billing":{"team":"cx'})
    run = _fragment(state, "run")
    assert run["initiated_by"] == 'a"},"billing":{"team":"cx'
    assert _fragment(state, "billing")["team"] == "esmeralda-contributors"


# ---- the usage record --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def validator() -> jsonschema.Draft202012Validator:
    schema = json.loads((REPO_ROOT / "contracts" / "usage-event.schema.json").read_text(encoding="utf-8"))
    return jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())


def _record(state: dict[str, Any], policy: str = "JS-Usage-Context", **flow: Any) -> dict[str, Any]:
    root = ET.parse(BUNDLE / "policies" / f"{policy}.xml").getroot()
    props = {p.attrib["name"]: (p.text or "").strip() for p in root.findall("./Properties/Property")}
    base = {
        "apiproxy.name": "llm-gateway",
        "organization.name": "org",
        "request.verb": "POST",
        "client.received.start.timestamp": 1_793_000_000_000,
        "system.timestamp": 1_793_000_000_500,
        "llm.request.model": "gemini-3.7-flash",
        "llm.promptTokenCount": 120.0,
        "llm.candidatesTokenCount": 30.0,
        "response.status.code": 200,
        **state,
        **flow,
    }
    usage = run_apigee_js(USAGE_JS, base, props)
    message = ET.parse(BUNDLE / "policies" / "ML-interaction.xml").getroot().find("./CloudLogging/Message")
    return json.loads(render_message_template(message.text or "", usage))


def test_usage_record_carries_billing_run_caller_team_and_conversation(validator) -> None:
    record = _record(_validate())
    validator.validate(record)
    assert record["caller"] == {"principal": FACTORY_SA, "team": "esmeralda-contributors", "verified": True}
    assert record["workload"]["name"] == "esmeralda-builder"
    assert record["workload"]["team"] == "platform"
    assert record["billing"]["status"] == "catalog_checked"
    assert record["run"]["root_run"] == ROOT
    assert record["gen_ai"]["conversation.id"] == "launch-7f3a"


def test_flagged_and_rejected_records_validate(validator) -> None:
    flagged = _record(_validate(headers={"Billed-Team": "cx"}))
    validator.validate(flagged)
    assert flagged["billing"]["status"] == "rejected_would_be"
    assert "run" not in flagged
    rejected_state = _validate(mode="enforce", headers={"Billed-Team": "cx"})
    rejected = _record(
        rejected_state,
        policy="JS-Usage-Context-Fault",
        **{"error.status.code": 403, "fault.name": "RaiseFault", "response.status.code": None},
    )
    validator.validate(rejected)
    assert rejected["billing"]["status"] == "rejected" and rejected["status"] == "error"


def test_record_of_a_call_rejected_before_validation_is_still_valid(validator) -> None:
    """A fault before JS-Validate-Run-Origin (bad token) leaves the billing / run fragments unset."""
    record = _record({}, policy="JS-Usage-Context-Fault", **{"error.status.code": 401, "fault.name": "InvalidToken"})
    validator.validate(record)
    assert "billing" not in record and "run" not in record


def test_exempt_caller_record_is_unchanged(validator) -> None:
    record = _record(_validate(**{"llmgw.caller.principal": "sa-test-vm@example-project.iam.gserviceaccount.com"}))
    validator.validate(record)
    assert record["caller"] == {"principal": "sa-test-vm@example-project.iam.gserviceaccount.com", "verified": True}
    assert "billing" not in record and "run" not in record and "conversation.id" not in record["gen_ai"]


# ---- bundle wiring -----------------------------------------------------------------------------


def _steps() -> list[tuple[str, str]]:
    proxy = ET.parse(BUNDLE / "proxies" / "default.xml").getroot()
    return [
        ((s.findtext("Name") or "").strip(), (s.findtext("Condition") or "").strip())
        for s in proxy.findall("./PreFlow/Request/Step")
    ]


def test_preflow_validates_after_authorization_and_rejects_before_quota() -> None:
    names = [name for name, _ in _steps()]
    assert names.index("JS-Authorize-LLM-Call") < names.index("JS-Validate-Run-Origin") < names.index("JS-Usage-Context")
    assert names.index("RF-Run-Origin-Rejected") < names.index("LTQ-enforce") < names.index("AM-Strip-Caller-Credentials")
    assert dict(_steps())["RF-Run-Origin-Rejected"] == 'llmgw.denied.reason = "run_origin_rejected"'
    rf = ET.parse(BUNDLE / "policies" / "RF-Run-Origin-Rejected.xml").getroot()
    assert (rf.findtext("./FaultResponse/Set/StatusCode") or "").strip() == "403"


def test_run_headers_never_reach_vertex() -> None:
    strip = ET.parse(BUNDLE / "policies" / "AM-Strip-Caller-Credentials.xml").getroot()
    removed = {h.attrib["name"].lower() for h in strip.findall("./Remove/Headers/Header")}
    assert {f"x-esmeralda-{name.lower()}" for name in RUN_HEADERS} <= removed
    # Every X-Esmeralda header the validator reads is stripped.
    read = set(re.findall(r"\['[a-z_]+', '([A-Z][A-Za-z-]+)'", VALIDATE_JS.read_text())) | {"Billed-Team", "Cost-Center"}
    assert {f"x-esmeralda-{name.lower()}" for name in read} <= removed


def test_kvm_delivers_caller_teams_and_mode() -> None:
    kvm = ET.parse(BUNDLE / "policies" / "KVM-Get-LLM-Gateway-Config.xml").getroot()
    gets = {g.attrib["assignTo"]: (g.findtext("./Key/Parameter") or "").strip() for g in kvm.findall("Get")}
    assert gets["llmgw.caller_teams"] == "caller_teams"
    assert gets["llmgw.run_origin_mode"] == "run_origin_mode"
    main_tf = (MODULE / "main.tf").read_text()
    assert re.search(r"caller_teams\s+=\s+length\(local\.caller_team_entries\)", main_tf)
    assert re.search(r"run_origin_mode\s+=\s+var\.run_origin_mode", main_tf)
    variables = (MODULE / "variables.tf").read_text()
    assert 'default     = "off"' in variables[variables.index('variable "run_origin_mode"') :]


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_units_read_the_mode_from_env_yaml(env: str) -> None:
    unit = (
        REPO_ROOT / "infrastructure" / "live" / env / "layer-5-workloads" / "apigee" / "capabilities" / "llm-gateway"
    ) / "terragrunt.hcl"
    text = unit.read_text()
    assert 'try(local.env.attribution.run_origin, "off")' in text
    assert "catalog_attribution.principal_teams" in text
    env_yaml = (REPO_ROOT / "infrastructure" / "live" / env / "env.yaml").read_text()
    expected = {"dev": "flag", "prd": "off"}[env]
    assert re.search(rf'^\s+run_origin\s+=\s+"{expected}"', env_yaml, re.MULTILINE)
