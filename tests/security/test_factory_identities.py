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
    assert "factory_hub_sa_id" in variables
    assert re.search(r'\bdefault\s*=\s*""', variables["factory_hub_sa_id"])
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
    assert 'var.factory_hub_sa_id != ""' in binding_body
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in binding_body
    assert "google_service_account.factory_role_sa[each.key].name" in binding_body
    # The member is the Terraform-managed hub account (factory_hub.tf), never a hand-built email string.
    assert 'member             = "serviceAccount:${google_service_account.factory_hub[0].email}"' in binding_body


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
def test_factory_catalog_parses_cleanly_and_follows_the_env_toggle(env: str):
    """catalog/teams/factory/ parses cleanly, declares per-role quotas; factory-llm is live only with scion on."""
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
    assert target["example"] is (not _scion_enabled(env))
    for _, (caller_name, _, _) in FACTORY_ROLES.items():
        grant = target["callers"][caller_name]
        assert grant["cost_centers"] == ["cc-platform-factory"]
        assert grant["quota"]["tokens_per_minute"] > 0
        assert grant["quota"]["requests_per_minute"] > 0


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


# ── integrations.scion toggle contract ────────────────────────────────────────

LIVE = REPO_ROOT / "infrastructure/live"
LIVE_ENVS = sorted(p.parent.name for p in LIVE.glob("*/env.yaml") if p.parent.name != "shared")
FACTORY_UNITS = (
    "layer-1-projects",
    "layer-2-networking",
    "layer-3-security",
    "layer-5-workloads/apigee/capabilities/llm-gateway",
)
TOGGLE = 'contains(try(local.env_vars.locals.integrations.enabled, []), "scion")'
GW_TOGGLE = 'contains(try(local.env.integrations.enabled, []), "scion")'


def _integrations_block(env: str) -> str:
    code = _strip_comments((LIVE / env / "env.yaml").read_text())
    match = re.search(r"^\s*integrations\s*=\s*\{", code, re.MULTILINE)
    assert match, f"{env}/env.yaml must declare an integrations block (dev and prd keep the same shape)"
    depth, i = 1, match.end()
    while depth and i < len(code):
        depth += {"{": 1, "}": -1}.get(code[i], 0)
        i += 1
    return code[match.end() : i - 1]


def _enabled_integrations(env: str) -> list[str]:
    match = re.search(r"\benabled\s*=\s*\[([^\]]*)\]", _integrations_block(env))
    assert match, f"{env}: integrations.enabled must be a list"
    return re.findall(r'"([a-z0-9-]+)"', match.group(1))


def _scion_enabled(env: str) -> bool:
    return "scion" in _enabled_integrations(env)


def _factory_llm_enabled_in_catalog_override(env: str) -> bool:
    """True when catalog/environments/<env>.yaml clears `example` on the factory-llm target."""
    override = catalog.resolve(REPO_ROOT, env).targets["factory-llm"]
    return override["example"] is False


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_integrations_block_shape_and_known_values(env: str):
    """integrations = { enabled = [...], scion = { runtime, subnet_cidr, hub, roles } } in every env."""
    block = _integrations_block(env)
    for name in _enabled_integrations(env):
        assert name in {"scion"}, f"{env}: unknown integration {name!r} in integrations.enabled"
    for key in ("runtime", "subnet_cidr", "hub", "roles", "network_tag", "service_account_id"):
        assert re.search(rf"\b{key}\s*=", block), f"{env}: integrations.scion.{key} missing"
    runtime = re.search(r'\bruntime\s*=\s*"([a-z]+)"', block).group(1)
    assert runtime in {"vm", "gke"}, f"{env}: integrations.scion.runtime must be vm or gke"
    roles = re.findall(r'"([a-z-]+)"', re.search(r"\broles\s*=\s*\[([^\]]*)\]", block).group(1))
    assert set(roles) <= set(FACTORY_ROLES), f"{env}: unknown factory roles {set(roles) - set(FACTORY_ROLES)}"
    if _scion_enabled(env):
        assert runtime == "vm", f"{env}: only runtime = vm is wired for the scion integration"
        hub_sa = re.search(r'\bservice_account_id\s*=\s*"([^"]*)"', block).group(1)
        assert hub_sa, f"{env}: scion needs integrations.scion.hub.service_account_id (hub SA account ID)"
        assert "@" not in hub_sa, f"{env}: hub.service_account_id is an account ID, not an email"


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_scion_integration_matches_catalog_factory_llm(env: str):
    """scion in integrations.enabled <=> catalog/environments/<env>.yaml enables factory-llm (example: false)."""
    assert _scion_enabled(env) == _factory_llm_enabled_in_catalog_override(env), (
        f"{env}: integrations.enabled has scion={_scion_enabled(env)} but the catalog factory-llm target has "
        f"example={not _factory_llm_enabled_in_catalog_override(env)}; set `factory-llm: {{ example: false }}` "
        f"in catalog/environments/{env}.yaml exactly when scion is enabled"
    )


def test_prd_has_no_integrations_enabled():
    """prd keeps every integration off: zero factory resources, callers and principal_teams rows."""
    assert _enabled_integrations("prd") == []


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_committed_principal_teams_follow_the_scion_toggle(env: str):
    """Factory role SAs are principal_teams rows (team factory) exactly when scion is enabled."""
    committed = json.loads((REPO_ROOT / f"catalog/.resolved/{env}.json").read_text())
    by_caller = {row["caller"]: row for row in committed["attribution"]["principal_teams"]}
    assert "factory-llm" not in committed.get("external_targets", {}), "factory-llm registers no Agent Registry entry"
    for _, (caller_name, _, output_name) in FACTORY_ROLES.items():
        if _scion_enabled(env):
            assert by_caller.get(caller_name) == {
                "principal": f"layer-3-security:{output_name}",
                "principal_type": "service_account",
                "caller": caller_name,
                "team": "factory",
                "cost_centers": ["cc-platform-factory"],
            }
        else:
            assert caller_name not in by_caller


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_factory_units_derive_the_toggle_from_integrations(env: str):
    """Layers 1-3 and llm-gateway read the same toggle; no unit hardcodes it or a factory identity."""
    for unit in FACTORY_UNITS:
        code = _strip_comments((LIVE / env / unit / "terragrunt.hcl").read_text())
        assert "agent_factory" not in code.replace("enable_agent_factory", ""), f"{env}/{unit}: old agent_factory key"
        assert TOGGLE in code or GW_TOGGLE in code, f"{env}/{unit}: must derive the toggle from integrations.enabled"
        for literal in ("sa-factory-", "scion-hub", "esm-dev-factory", "esm-prd-factory"):
            assert literal not in code, f"{env}/{unit}: no literal factory identities or project IDs ({literal!r})"
        assert "factory_agent_sa" not in code, f"{env}/{unit}: the shared sandbox SA was retired"

    sec = _strip_comments((LIVE / env / "layer-3-security/terragrunt.hcl").read_text())
    assert "try(local.env_vars.locals.integrations.scion.hub, {})" in sec
    assert 'factory_hub_sa_id    = try(local.factory_hub.service_account_id, "")' in sec
    assert ".iam.gserviceaccount.com" not in sec, "layer 3 creates the hub account; never hand-build its email"
    assert "integrations.scion.roles" in sec and "integrations.scion.runtime" in sec

    gw = _strip_comments((LIVE / env / "layer-5-workloads/apigee/capabilities/llm-gateway/terragrunt.hcl").read_text())
    assert "local.factory_enabled ? sort(values(try(dependency.security.outputs.factory_role_sa_emails, {}))) : []" in gw
    assert 'email => "esmeralda-${role}"' in gw
    assert "factory_role_sa_emails = {}" in gw, "mock factory_role_sa_emails so fresh envs plan"


def test_role_workload_names_are_the_catalog_callers():
    """llm-gateway records esmeralda-<role> as the workload: it must be the role's catalog caller name."""
    for role, (caller_name, _, _) in FACTORY_ROLES.items():
        assert caller_name == f"esmeralda-{role}"


def test_retired_sandbox_identity_is_gone_and_runtime_is_validated():
    """The shared sandbox SA is not declared anywhere; runtime accepts vm|gke and fails gke at plan."""
    for path in (FACTORY_TF, OUTPUTS_TF, SECURITY_DIR / "main.tf"):
        assert "factory_agent_sa" not in path.read_text(), path
    gke_message = "is not wired yet"
    for module in ("1-projects", "2-networking", "3-security"):
        mod = REPO_ROOT / "infrastructure/modules" / module
        variables = {name: body for _, name, body in _tf_blocks((mod / "variables.tf").read_text(), "variable")}
        assert "factory_runtime" in variables, module
        assert 'contains(["vm", "gke"], var.factory_runtime)' in variables["factory_runtime"], module
        assert re.search(r'\bdefault\s*=\s*"vm"', variables["factory_runtime"]), module
        code = "".join(p.read_text() for p in mod.glob("*.tf"))
        assert 'condition     = var.factory_runtime == "vm"' in code and gke_message in code, module


def test_llm_gateway_module_merges_caller_workloads():
    """The llm-gateway module accepts non-agent caller_workloads and merges them into the KVM entry."""
    mod = REPO_ROOT / "infrastructure/modules/5-workloads/apigee/capabilities/llm-gateway"
    variables = {name: body for _, name, body in _tf_blocks((mod / "variables.tf").read_text(), "variable")}
    assert "caller_workloads" in variables
    assert re.search(r"\bdefault\s*=\s*\{\s*\}", variables["caller_workloads"])
    main = (mod / "main.tf").read_text()
    assert "[for principal, name in var.caller_workloads : \"${principal}=${name}\"]" in main
    assert "join(\",\", sort(local.caller_workload_pairs))" in main
