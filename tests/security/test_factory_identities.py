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

"""Offline unit and guard tests for Scion agent factory identities and FinOps chargeback."""

from __future__ import annotations

import copy
import json
import pathlib
import re

import pytest

from esmeralda import catalog
from esmeralda.catalog import resolver

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SECURITY_DIR = REPO_ROOT / "infrastructure/modules/3-security"
FACTORY_TF = SECURITY_DIR / "factory_identities.tf"
VARIABLES_TF = SECURITY_DIR / "variables.tf"
OUTPUTS_TF = SECURITY_DIR / "outputs.tf"

FACTORY_ROLES = {
    "builder": ("esmeralda-builder", "sa-factory-builder", "factory_builder_sa_email"),
    "reviewer": ("esmeralda-reviewer", "sa-factory-reviewer", "factory_reviewer_sa_email"),
    "lead": ("esmeralda-lead", "sa-factory-lead", "factory_lead_sa_email"),
    "dev-tester": ("esmeralda-dev-tester", "sa-factory-dev-tester", "factory_dev_tester_sa_email"),
}
ENVS = ("dev", "prd")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _tf_blocks(text: str, kind: str) -> list[tuple[str, str, str]]:
    """Return (type, name, body) for every brace-balanced resource/variable/output block."""
    clean = _strip_comments(text)
    if kind == "resource":
        pattern = re.compile(r'resource\s+"([^"]+)"\s+"([^"]+)"\s*\{')
    else:
        pattern = re.compile(rf'{kind}\s+"([^"]+)"\s*\{{')
    found: list[tuple[str, str, str]] = []
    for match in pattern.finditer(clean):
        depth, i = 1, match.end()
        while depth and i < len(clean):
            depth += {"{": 1, "}": -1}.get(clean[i], 0)
            i += 1
        if kind == "resource":
            found.append((match.group(1), match.group(2), clean[match.end() : i - 1]))
        else:
            found.append((kind, match.group(1), clean[match.end() : i - 1]))
    return found


def test_enable_agent_factory_defaults_to_false_and_gates_every_resource():
    """enable_agent_factory = false must produce zero resources in 3-security."""
    variables = {name: body for _, name, body in _tf_blocks(VARIABLES_TF.read_text(), "variable")}
    assert "enable_agent_factory" in variables
    assert re.search(r"\bdefault\s*=\s*false\b", variables["enable_agent_factory"])
    assert "factory_hub_sa_email" in variables
    assert re.search(r'\bdefault\s*=\s*""', variables["factory_hub_sa_email"])
    assert "factory_project_id" in variables
    assert re.search(r'\bdefault\s*=\s*""', variables["factory_project_id"])

    resources = _tf_blocks(FACTORY_TF.read_text(), "resource")
    assert {(rtype, name) for rtype, name, _ in resources} == {
        ("google_service_account", "factory_role_sa"),
        ("google_service_account_iam_member", "factory_hub_token_creator"),
    }

    for rtype, name, body in resources:
        # Every resource must collapse to an empty for_each map when var.enable_agent_factory is false.
        assert re.search(
            r"\bfor_each\s*=\s*var\.enable_agent_factory\b[^?\n]*\?[^:\n]*:\s*\{\s*\}",
            body,
        ), f"{rtype}.{name} is not gated on var.enable_agent_factory ? ... : {{}}"

    (_, _, binding_body), = [r for r in resources if r[0] == "google_service_account_iam_member"]
    assert 'var.factory_hub_sa_email != ""' in binding_body
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in binding_body
    assert "google_service_account.factory_role_sa[each.key].name" in binding_body
    assert 'member             = "serviceAccount:${var.factory_hub_sa_email}"' in binding_body


def test_factory_role_account_ids_and_outputs_match_contract():
    """All 4 factory roles have valid GCP account IDs (<= 30 chars) and clean outputs."""
    tf_text = _strip_comments(FACTORY_TF.read_text())
    outputs = {name: body for _, name, body in _tf_blocks(OUTPUTS_TF.read_text(), "output")}

    assert "factory_role_sa_emails" in outputs
    assert "google_service_account.factory_role_sa" in outputs["factory_role_sa_emails"]

    for role, (_, account_prefix, output_name) in FACTORY_ROLES.items():
        assert f'account_id   = "{account_prefix}-${{var.environment}}"' in tf_text
        for env in ("dev", "prd", "prod"):
            assert len(f"{account_prefix}-{env}") <= 30, f"{account_prefix}-{env} exceeds GCP 30-char limit"
        assert output_name in outputs, f"missing layer-3-security output {output_name}"
        assert f'try(google_service_account.factory_role_sa["{role}"].email, null)' in outputs[output_name]


@pytest.mark.parametrize("env", ENVS)
def test_factory_catalog_parses_cleanly_with_zero_default_diff(env: str):
    """catalog/teams/factory/ parses cleanly, declares per-role quotas, and leaves dev/prd .resolved unchanged."""
    resolved = catalog.resolve(REPO_ROOT, env)

    assert "factory" in resolved.teams
    assert resolved.teams["factory"]["cost_centers"] == ["cc-platform-factory"]
    assert "factory" in resolved.document["profiles"]
    assert resolved.document["profiles"]["factory"]["team"] == "factory"

    security_outputs = {name for _, name, _ in _tf_blocks(OUTPUTS_TF.read_text(), "output")}
    for _, (caller_name, _, output_name) in FACTORY_ROLES.items():
        assert caller_name in resolved.callers, f"missing factory caller {caller_name}"
        caller = resolved.callers[caller_name]
        assert caller["team"] == "factory"
        assert caller["agent_gateway"] is False
        assert caller["identity"] == {
            "type": "service_account",
            "ref": f"layer-3-security:{output_name}",
        }
        assert output_name in security_outputs

    assert "factory-llm" in resolved.targets
    target = resolved.targets["factory-llm"]
    assert target["owner_team"] == "factory"
    assert target["example"] is True
    for _, (caller_name, _, _) in FACTORY_ROLES.items():
        grant = target["callers"][caller_name]
        assert grant["cost_centers"] == ["cc-platform-factory"]
        assert grant["quota"]["tokens_per_minute"] > 0
        assert grant["quota"]["requests_per_minute"] > 0

    # Zero diff on committed dev/prd .resolved files while enable_agent_factory is off.
    committed = json.loads((REPO_ROOT / f"catalog/.resolved/{env}.json").read_text())
    principals = {row["caller"] for row in committed["attribution"]["principal_teams"]}
    for _, (caller_name, _, _) in FACTORY_ROLES.items():
        assert caller_name not in principals


@pytest.mark.parametrize("env", ENVS)
def test_factory_callers_map_to_principal_teams_chargeback_when_enabled(env: str):
    """Enabling factory-llm compiles all 4 factory role SAs into principal_teams under team factory."""
    base = catalog.resolve(REPO_ROOT, env)
    doc = copy.deepcopy(base.document)
    doc["targets"]["factory-llm"]["example"] = False
    enabled = resolver.Resolved(env=env, document=doc, origins=base.origins)

    attribution = resolver.compile_attribution(enabled)
    by_caller = {row["caller"]: row for row in attribution["principal_teams"]}

    for _, (caller_name, _, output_name) in FACTORY_ROLES.items():
        assert caller_name in by_caller, f"{caller_name} missing from compiled principal_teams"
        row = by_caller[caller_name]
        assert row == {
            "principal": f"layer-3-security:{output_name}",
            "principal_type": "service_account",
            "caller": caller_name,
            "team": "factory",
            "cost_centers": ["cc-platform-factory"],
        }
