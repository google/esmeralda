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

"""Offline unit and guard tests for the agent factory: team-owned agents, identities and chargeback.

Each factory agent is declared by its owner team in catalog/teams/<team>/factory/<agent>.yaml and
implemented in apps/factory/agents/<agent>/ (Scion template). Layer 3 creates one service account
per agent (catalog factory_agents), the llm-gateway lists them as callers and principal_teams maps
each one to its owner team.
"""

from __future__ import annotations

import copy
import json
import pathlib
import re

import pytest
import yaml

from esmeralda import catalog
from esmeralda.catalog import resolver

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SECURITY_DIR = REPO_ROOT / "infrastructure/modules/3-security"
FACTORY_TF = SECURITY_DIR / "factory_identities.tf"
VARIABLES_TF = SECURITY_DIR / "variables.tf"
OUTPUTS_TF = SECURITY_DIR / "outputs.tf"
AGENTS_DIR = REPO_ROOT / "apps/factory/agents"
CATALOG_TEAMS = REPO_ROOT / "catalog/teams"

# The first wave of factory agents and their owner teams (the user-facing contract of this release).
EXPECTED_OWNERS = {
    "esmeralda-lead": "ai-coe",
    "esmeralda-architect": "architecture",
    "esmeralda-builder": "platform",
    "esmeralda-reviewer": "platform",
    "esmeralda-security-reviewer": "security",
    "esmeralda-dev-tester": "platform",
    "esmeralda-mcp-builder": "ai-coe",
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


def _agent_dirs() -> set[str]:
    return {p.name for p in AGENTS_DIR.iterdir() if p.is_dir() and not p.name.startswith("_")}


def _catalog_declarations() -> dict[str, tuple[str, pathlib.Path, dict]]:
    """Every factory agent declaration: name -> (team folder, path, document)."""
    out: dict[str, tuple[str, pathlib.Path, dict]] = {}
    for path in sorted(CATALOG_TEAMS.glob("*/factory/*.yaml")):
        doc = yaml.safe_load(path.read_text())
        assert doc.get("kind") == "factory_agent", f"{path}: catalog/teams/<team>/factory/ holds factory agents only"
        assert doc["name"] not in out, f"{path}: factory agent {doc['name']} declared twice"
        out[doc["name"]] = (path.parent.parent.name, path, doc)
    return out


# ── catalog declarations <-> apps/factory/agents ──────────────────────────────


def test_every_agent_dir_has_a_catalog_declaration_and_vice_versa():
    """apps/factory/agents/<agent>/ (except _shared) <=> catalog/teams/<team>/factory/<agent>.yaml."""
    declared = _catalog_declarations()
    dirs = _agent_dirs()
    assert dirs == set(declared), (
        f"agents without a catalog declaration: {sorted(dirs - set(declared))}; "
        f"declarations without an agent directory: {sorted(set(declared) - dirs)}"
    )
    for name, (team_dir, path, doc) in declared.items():
        assert doc["owner_team"] == team_dir, f"{path}: owner_team must be the team folder it lives in ({team_dir})"
        assert doc["runtime"]["scion"]["template"] == f"apps/factory/agents/{name}", path
        tpl = AGENTS_DIR / name
        for required in ("scion-agent.yaml", "system-prompt.md", "agents.md"):
            assert (tpl / required).is_file(), f"{tpl}/{required} missing"


def test_first_wave_agents_and_owner_teams():
    """The agents of this release keep their owner teams (owner team = who maintains the agent)."""
    declared = _catalog_declarations()
    assert {name: doc["owner_team"] for name, (_, _, doc) in declared.items()} == EXPECTED_OWNERS


def test_shared_skill_lives_under_shared():
    assert (AGENTS_DIR / "_shared/skills/esmeralda-rules/SKILL.md").is_file()
    assert not (REPO_ROOT / "integrations/scion/templates").exists(), "templates moved to apps/factory/agents/"
    assert not (REPO_ROOT / "integrations/scion/skills").exists(), "the skill moved to apps/factory/agents/_shared/"


@pytest.mark.parametrize("env", ENVS)
def test_factory_agents_resolve_with_valid_codes(env: str):
    """Owner teams exist, agent codes are unique, no name clash with callers or targets."""
    resolved = catalog.resolve(REPO_ROOT, env)
    assert set(resolved.factory_agents) == set(EXPECTED_OWNERS)
    codes = [agent["short"] for agent in resolved.factory_agents.values()]
    assert len(codes) == len(set(codes))
    for name, agent in resolved.factory_agents.items():
        assert agent["owner_team"] in resolved.teams
        assert name not in resolved.callers and name not in resolved.targets
        for payer in agent.get("allowed_payers") or []:
            assert payer in resolved.teams


def _enabled(env: str) -> resolver.Resolved:
    base = catalog.resolve(REPO_ROOT, env)
    doc = copy.deepcopy(base.document)
    doc["policy"].setdefault("factory", {})["enabled"] = True
    return resolver.Resolved(env=env, document=doc, origins=base.origins)


@pytest.mark.parametrize("env", ENVS)
def test_every_team_agent_pair_has_a_valid_unique_service_account(env: str):
    """One account per (team with a Scion project x agent it may pay for): fa-<team>-<agent>-<env>,
    a valid GCP id (<= 30 characters) and unique."""
    resolved = _enabled(env)
    identities = resolver.compile_factory_identities(resolved)
    teams = [t for t, p in resolved.document["profiles"].items() if (p.get("factory") or {}).get("scion_project")]
    assert teams == ["esmeralda-contributors"]
    expected = {f"{t}/{a}" for t in teams for a, agent in resolved.factory_agents.items()
                if t in (agent.get("allowed_payers") or resolver._internal_teams(resolved.teams))}
    assert set(identities) == expected
    ids = [i["service_account_id"] for i in identities.values()]
    assert len(ids) == len(set(ids)), "service account ids must be unique"
    for account_id in ids:
        assert re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", account_id), account_id
    for key, identity in identities.items():
        team, agent = key.split("/")
        assert identity["service_account_id"].startswith(f"fa-ec-{resolved.factory_agents[agent]['short']}-")
        assert identity["owner_team"] == EXPECTED_OWNERS[agent]
        assert identity["principal"] == catalog.factory_identity_ref(team, agent)


def test_legacy_role_service_accounts_are_retired():
    """The first-release sa-factory-* accounts are retired from the catalog declarations."""
    declared = _catalog_declarations()
    for name, (_, path, doc) in declared.items():
        assert "legacy_service_account_id" not in doc, f"{path}: legacy_service_account_id was retired ({name})"


def test_teams_registry_retires_factory_and_adds_architecture_security_and_contributors():
    resolved = catalog.resolve(REPO_ROOT, "dev")
    assert "factory" not in resolved.teams, "factory is the integration name, not a team"
    assert resolved.teams["architecture"]["cost_centers"] == ["cc-architecture"]
    assert resolved.teams["security"]["cost_centers"] == ["cc-security"]
    assert resolved.teams["esmeralda-contributors"]["cost_centers"] == ["cc-esmeralda-contributors"]
    assert resolved.document["profiles"]["esmeralda-contributors"]["factory"] == {
        "scion_project": "esmeralda-contributors", "short": "ec"}
    assert "factory" not in (resolved.document["profiles"].get("cx") or {}), "cx is only a docs example"
    assert not (CATALOG_TEAMS / "factory").exists()
    assert "factory-llm" not in resolved.targets


def test_resolver_rejects_bad_factory_agents():
    """Unknown owner or payer team, duplicate agent codes, an account id over 30 characters: errors."""
    base = catalog.resolve(REPO_ROOT, "dev")
    doc = copy.deepcopy(base.document)
    doc["factory_agents"]["esmeralda-architect"]["owner_team"] = "nobody"
    doc["factory_agents"]["esmeralda-architect"]["allowed_payers"] = ["ghost", "esmeralda-contributors"]
    doc["factory_agents"]["esmeralda-reviewer"]["short"] = "bld"
    doc["factory_agents"]["esmeralda-lead"]["short"] = "leadlong"
    doc["profiles"]["esmeralda-contributors"]["factory"]["short"] = "ec1234"
    # fa-ec1234-leadlong-<env> exceeds 30 characters for a long environment name.
    problems = resolver._check_factory_agents(doc, base.origins, "longerenvname")
    text = "\n".join(problems)
    assert "unknown owner_team 'nobody'" in text
    assert "unknown team 'ghost' in allowed_payers" in text
    assert "agent code 'bld' is also the code of" in text
    assert "is also the id of" in text  # reviewer and builder now share fa-ec1234-bld-<env>
    assert "'fa-ec1234-leadlong-longerenvname'" in text and "is not a valid GCP account id" in text


def test_factory_agent_harnesses_default_to_gemini_cli_and_are_validated():
    """runtime.scion.harnesses: gemini-cli unless declared; known harness names only, no duplicates."""
    dev = catalog.resolve(REPO_ROOT, "dev")
    compiled = resolver.compile_factory_agents(dev)
    # dev runs the builder on antigravity too (per run, --harness); gemini-cli stays its default
    assert compiled["esmeralda-builder"]["scion_harnesses"] == ["gemini-cli", "antigravity"]
    assert all("scion_harnesses" not in a for n, a in compiled.items() if n != "esmeralda-builder")
    prd = resolver.compile_factory_agents(_enabled("prd"))
    assert all("scion_harnesses" not in a for a in prd.values()), "prd keeps every agent on gemini-cli"

    doc = copy.deepcopy(dev.document)
    doc["factory_agents"]["esmeralda-reviewer"]["runtime"]["scion"]["harnesses"] = ["claude"]
    doc["factory_agents"]["esmeralda-lead"]["runtime"]["scion"]["harnesses"] = ["antigravity", "antigravity"]
    doc["factory_agents"]["esmeralda-architect"]["runtime"]["scion"]["harnesses"] = "antigravity"
    text = "\n".join(resolver._check_factory_agents(doc, dev.origins, "dev"))
    assert "unknown harness(es) claude" in text
    assert "lists a harness twice" in text
    assert "runtime.scion.harnesses must be a list" in text


def test_external_sources_may_not_declare_factory_agents():
    from esmeralda.catalog import merge

    assert "factory_agents" in merge.AUTHORIZATION_SECTIONS
    assert "factory" in merge.AUTHORIZATION_FIELDS["profiles"]


# ── compiled catalog (.resolved) ───────────────────────────────────────────────


@pytest.mark.parametrize("env", ENVS)
def test_team_agent_accounts_bill_the_paying_team(env: str):
    """principal_teams: each (team x agent) SA -> the paying team; no legacy SAs remain."""
    resolved = _enabled(env)
    rows = {row["principal"]: row for row in resolver.compile_attribution(resolved)["principal_teams"]}
    for key, identity in resolver.compile_factory_identities(resolved).items():
        team, agent = key.split("/")
        assert rows[identity["principal"]] == {
            "principal": identity["principal"],
            "principal_type": "service_account",
            "caller": agent,
            "team": team,
            "cost_centers": list(resolved.teams[team]["cost_centers"]),
        }
    for name, agent in resolver.compile_factory_agents(resolved).items():
        assert agent["quota"]["tokens_per_minute"] > 0
        internal = resolver._internal_teams(resolved.teams)
        assert agent["allowed_payers"] == internal
        assert "legacy_principal" not in agent and "legacy_service_account_id" not in agent


def test_factory_refs_match_the_iap_egress_mapping():
    """The principal references are what the iap-egress units build from the L3 map outputs."""
    assert catalog.factory_identity_ref("esmeralda-contributors", "esmeralda-security-reviewer") == (
        "layer-3-security:factory_esmeralda_contributors_esmeralda_security_reviewer_sa_email"
    )
    pattern = re.compile(r"^[a-z0-9_./-]+:[a-z0-9_]+$")  # iap-egress ref_pattern: unresolved refs fail the plan
    for name in EXPECTED_OWNERS:
        assert pattern.match(catalog.factory_identity_ref("esmeralda-contributors", name))
    pairs = '"layer-3-security:factory_${replace(replace(key, "/", "_"), "-", "_")}_sa_email" => email'
    for env in LIVE_ENVS:
        code = (LIVE / env / "layer-5-workloads/iap-egress/terragrunt.hcl").read_text()
        assert pairs in code, env
        assert "factory_agent_emails" not in code, env
        assert "dependency.security.outputs.factory_identity_emails" in code, env
        assert "factory_agent_owners = [" in code, env


# ── Terraform: layer 3 ─────────────────────────────────────────────────────────


def test_enable_agent_factory_defaults_to_false_and_gates_every_resource():
    """enable_agent_factory = false must produce zero resources in 3-security."""
    variables = {name: body for _, name, body in _tf_blocks(VARIABLES_TF.read_text(), "variable")}
    assert "enable_agent_factory" in variables
    assert re.search(r"\bdefault\s*=\s*false\b", variables["enable_agent_factory"])
    assert "factory_hub_sa_id" in variables
    assert re.search(r'\bdefault\s*=\s*""', variables["factory_hub_sa_id"])
    assert "factory_project_id" in variables
    assert re.search(r'\bdefault\s*=\s*""', variables["factory_project_id"])
    assert "factory_agents" not in variables and "factory_roles" not in variables

    resources = _tf_blocks(FACTORY_TF.read_text(), "resource")
    assert {(rtype, name) for rtype, name, _ in resources} == {
        ("google_service_account", "factory_identity"),
        ("google_service_account_iam_member", "factory_identity_hub_token_creator"),
        ("google_project_iam_member", "factory_agent_telemetry"),
    }

    for rtype, name, body in resources:
        # Every resource must collapse to an empty for_each map when var.enable_agent_factory is false.
        assert re.search(
            r"\bfor_each\s*=\s*var\.enable_agent_factory\b[^?\n]*\?[^:\n]*:\s*\{\s*\}",
            body,
        ), f"{rtype}.{name} is not gated on var.enable_agent_factory ? ... : {{}}"

    bindings = {name: body for rtype, name, body in resources if rtype == "google_service_account_iam_member"}
    body = bindings["factory_identity_hub_token_creator"]
    assert 'var.factory_hub_sa_id != ""' in body
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in body
    assert "google_service_account.factory_identity[each.key].name" in body
    # The member is the Terraform-managed hub account (factory_hub.tf), never a hand-built email string.
    assert 'member             = "serviceAccount:${google_service_account.factory_hub[0].email}"' in body
    assert "factory_identities" in variables


def test_agent_accounts_only_write_telemetry_to_the_factory_project():
    """The agents' only project roles: write-only telemetry roles on the factory project (hub UI)."""
    variables = {name: body for _, name, body in _tf_blocks(VARIABLES_TF.read_text(), "variable")}
    assert re.search(r"\bdefault\s*=\s*true\b", variables["factory_agent_telemetry"])
    code = _strip_comments(FACTORY_TF.read_text())
    roles = re.search(r"factory_agent_telemetry_roles = \[([^\]]*)\]", code).group(1)
    assert set(re.findall(r'"(roles/[A-Za-z.]+)"', roles)) == {
        "roles/logging.logWriter",
        "roles/monitoring.metricWriter",
        "roles/cloudtrace.agent",
    }
    assert set(re.findall(r'"(roles/[A-Za-z.]+)"', code)) == {
        "roles/logging.logWriter",
        "roles/monitoring.metricWriter",
        "roles/cloudtrace.agent",
        "roles/iam.serviceAccountTokenCreator",
    }, "agent accounts must not get any read or admin role"
    body = {name: b for rtype, name, b in _tf_blocks(FACTORY_TF.read_text(), "resource")}["factory_agent_telemetry"]
    assert "var.enable_agent_factory && var.factory_agent_telemetry ?" in body
    assert "project  = local.factory_project_id" in body
    assert "google_service_account.factory_identity[k].email" in code
    for env in ("dev", "prd"):
        unit = (REPO_ROOT / f"infrastructure/live/{env}/layer-3-security/terragrunt.hcl").read_text()
        assert "factory_agent_telemetry = try(local.factory_hub.vm.agent_telemetry, true)" in unit


def test_factory_outputs_match_contract():
    outputs = {name: body for _, name, body in _tf_blocks(OUTPUTS_TF.read_text(), "output")}
    assert "google_service_account.factory_identity" in outputs["factory_identity_emails"]
    assert "factory_hub_sa_email" in outputs
    for retired in (
        "factory_agent_emails",
        "factory_hub_vm_sa_email",
        "factory_role_sa_emails",
        "factory_builder_sa_email",
        "factory_lead_sa_email",
    ):
        assert retired not in outputs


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


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_integrations_block_shape_and_known_values(env: str):
    """integrations = { enabled = [...], scion = { runtime, subnet_cidr, hub } } in every env."""
    block = _integrations_block(env)
    for name in _enabled_integrations(env):
        assert name in {"scion"}, f"{env}: unknown integration {name!r} in integrations.enabled"
    for key in ("runtime", "subnet_cidr", "hub", "network_tag", "service_account_id"):
        assert re.search(rf"\b{key}\s*=", block), f"{env}: integrations.scion.{key} missing"
    assert not re.search(r"\broles\s*=", block), f"{env}: agents come from the catalog, not integrations.scion.roles"
    runtime = re.search(r'\bruntime\s*=\s*"([a-z]+)"', block).group(1)
    assert runtime in {"vm", "gke"}, f"{env}: integrations.scion.runtime must be vm or gke"
    if _scion_enabled(env):
        assert runtime == "vm", f"{env}: only runtime = vm is wired for the scion integration"
        hub_sa = re.search(r'\bservice_account_id\s*=\s*"([^"]*)"', block).group(1)
        assert hub_sa, f"{env}: scion needs integrations.scion.hub.service_account_id (hub SA account ID)"
        assert "@" not in hub_sa, f"{env}: hub.service_account_id is an account ID, not an email"
    env_yaml = (LIVE / env / "env.yaml").read_text()
    assert f'catalog/.resolved/{env}.json")), "factory_agents", {{}})' in env_yaml, env


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_scion_integration_matches_catalog_factory_policy(env: str):
    """scion in integrations.enabled <=> catalog policy.factory.enabled for the environment."""
    enabled = resolver.factory_enabled(catalog.resolve(REPO_ROOT, env).policy)
    assert _scion_enabled(env) == enabled, (
        f"{env}: integrations.enabled has scion={_scion_enabled(env)} but the catalog has policy.factory.enabled="
        f"{enabled}; set `policy: {{ factory: {{ enabled: true }} }}` in catalog/environments/{env}.yaml exactly "
        "when scion is enabled"
    )


def test_prd_has_no_integrations_enabled():
    """prd keeps every integration off: zero factory resources, callers and principal_teams rows."""
    assert _enabled_integrations("prd") == []
    committed = json.loads((REPO_ROOT / "catalog/.resolved/prd.json").read_text())
    assert committed["factory_agents"] == {}
    assert committed["factory_identities"] == {} and committed["factory_projects"] == {}
    callers = {row["caller"] for row in committed["attribution"]["principal_teams"]}
    assert not callers & set(EXPECTED_OWNERS)


@pytest.mark.parametrize("env", LIVE_ENVS)
def test_committed_factory_agents_follow_the_scion_toggle(env: str):
    """Factory agents are compiled (and principal_teams rows) exactly when scion is enabled."""
    committed = json.loads((REPO_ROOT / f"catalog/.resolved/{env}.json").read_text())
    rows = {row["principal"]: row for row in committed["attribution"]["principal_teams"]}
    callers = {row["caller"] for row in rows.values()}
    for name, team in EXPECTED_OWNERS.items():
        if _scion_enabled(env):
            assert committed["factory_agents"][name]["owner_team"] == team
            identity = committed["factory_identities"][f"esmeralda-contributors/{name}"]
            assert rows[identity["principal"]]["team"] == "esmeralda-contributors", "the paying team"
            assert identity["owner_team"] == team
        else:
            assert name not in committed["factory_agents"]
            assert name not in callers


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
    assert 'factory_hub_sa_id         = try(local.factory_hub.service_account_id, "")' in sec or 'factory_hub_sa_id = try(local.factory_hub.service_account_id, "")' in sec
    assert ".iam.gserviceaccount.com" not in sec, "layer 3 creates the hub account; never hand-build its email"
    assert "integrations.scion.runtime" in sec and "integrations.scion.roles" not in sec
    assert "local.env_vars.locals.catalog_factory_identities" in sec

    gw = _strip_comments((LIVE / env / "layer-5-workloads/apigee/capabilities/llm-gateway/terragrunt.hcl").read_text())
    identities = "try(dependency.security.outputs.factory_identity_emails, {})"
    assert f"local.factory_enabled ? sort(values({identities})) : []" in gw
    assert f'for key, email in {identities} : email => split("/", key)[1]' in gw
    assert "factory_agent_emails" not in gw, "legacy per-agent SAs were retired"
    assert "factory_identity_emails = {}" in gw, "mock the outputs so fresh envs plan"

    envoy = _strip_comments((LIVE / env / "layer-5-workloads/gateways/envoy/terragrunt.hcl").read_text())
    assert "factory_agent_emails" not in envoy, "legacy per-agent SAs were retired"
    assert "factory_identity_emails = {}" in envoy, "mock the outputs so fresh envs plan"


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


# ── Scion Hub sync (esmeralda factory, packages/esmeralda/src/esmeralda/ops/factory.py) ──


def _factory():
    from esmeralda.ops import factory

    return factory


def test_factory_sync_discovers_agents_from_the_catalog_and_maps_their_service_accounts():
    """esmeralda factory publishes one template and one FACTORY_SA_<AGENT> per catalog factory agent."""
    hub = _factory()
    agents = hub.load_factory_agents(REPO_ROOT, "dev")
    assert set(agents) == set(EXPECTED_OWNERS)
    assert REPO_ROOT / hub.SKILL_DIR == AGENTS_DIR / "_shared/skills/esmeralda-rules"
    assert not (REPO_ROOT / "integrations/scion/scripts/sync_hub.py").exists(), "replaced by esmeralda factory"
    for name, agent in agents.items():
        assert hub.template_dir(REPO_ROOT, agent) == AGENTS_DIR / name
    projects = hub.load_factory_projects(REPO_ROOT, "dev")
    # A team project: every agent runs as that team's own account for it.
    mapping = hub.agent_sa_mapping(projects["esmeralda-contributors"]["agents"], "esm-dev-factory-mock")
    assert mapping["FACTORY_SA_ESMERALDA_SECURITY_REVIEWER"] == (
        "fa-ec-secrev-dev@esm-dev-factory-mock.iam.gserviceaccount.com"
    )
    assert len(mapping) == len(EXPECTED_OWNERS)
    with pytest.raises(Exception, match="policy.factory.enabled"):
        hub.load_factory_agents(REPO_ROOT, "prd")


def test_lead_dispatches_children_with_their_own_service_account():
    """The lead knows every agent and passes each child's FACTORY_SA_<AGENT>, never --role full."""
    hub = _factory()
    playbook = (AGENTS_DIR / "esmeralda-lead/agents.md").read_text()
    for name in EXPECTED_OWNERS:
        if name == "esmeralda-lead":
            continue
        assert name in playbook, f"the lead playbook doesn't mention {name}"
        assert hub.agent_env_var(name) in playbook, f"the lead playbook doesn't use {hub.agent_env_var(name)}"
    assert "--role baseline" in playbook
    assert "ESMERALDA_BUILDER_SA" not in playbook and "ESMERALDA_REVIEWER_SA" not in playbook


# Run limits per template: (max_turns, max_model_calls, max_duration). max_turns counts ended model
# turns and never moves for a single-task agent, so it is 0 (no limit in the Scion v0.4.0-preview.5
# schema); max_model_calls is inflated ~2.5x by sciontool's AfterModel counting; the lead outlives
# its children.
EXPECTED_LIMITS = {
    "esmeralda-lead": (0, 600, "3h"),
    "esmeralda-builder": (0, 400, "60m"),
    "esmeralda-mcp-builder": (0, 400, "60m"),
    "esmeralda-reviewer": (0, 250, "60m"),
    "esmeralda-security-reviewer": (0, 250, "60m"),
    "esmeralda-architect": (0, 250, "45m"),
    "esmeralda-dev-tester": (0, 150, "2h"),
}


def _duration_minutes(value: str) -> float:
    match = re.fullmatch(r"([0-9]+)(s|m|h)", value)  # agent-v1 schema pattern for max_duration
    assert match, f"max_duration {value!r} does not match ^[0-9]+(s|m|h)$"
    return int(match.group(1)) * {"s": 1 / 60, "m": 1, "h": 60}[match.group(2)]


def test_factory_agent_run_limits():
    """Every template sets all three limits, valid for the Scion schema, and explains the 2.5x factor."""
    assert set(EXPECTED_LIMITS) == set(EXPECTED_OWNERS)
    for name, expected in EXPECTED_LIMITS.items():
        path = AGENTS_DIR / name / "scion-agent.yaml"
        raw = path.read_text()
        doc = yaml.safe_load(raw)
        got = (doc.get("max_turns"), doc.get("max_model_calls"), doc.get("max_duration"))
        assert got == expected, f"{path}: limits {got}, want {expected}"
        assert isinstance(doc["max_turns"], int) and doc["max_turns"] >= 0, path
        assert isinstance(doc["max_model_calls"], int) and doc["max_model_calls"] > 0, path
        _duration_minutes(doc["max_duration"])
        assert "2.5x" in raw and "AfterModel" in raw, f"{path}: explain the inflated model-call count"
    lead = _duration_minutes(EXPECTED_LIMITS["esmeralda-lead"][2])
    for name, (_, calls, duration) in EXPECTED_LIMITS.items():
        if name != "esmeralda-lead":
            assert lead > _duration_minutes(duration), f"the lead must outlive {name}"
            assert EXPECTED_LIMITS["esmeralda-lead"][1] >= calls


def test_factory_agent_templates_omit_resources():
    """Templates must not declare `resources` (Scion strips environment keys via StripTemplateEnvironmentKeys).

    Compute defaults are owned by the runtime broker (`default_resources` in
    infrastructure/modules/5-workloads/factories/scion-gke-k8s/broker.tf), driven by
    env.yaml quotas (`agent_limit_range`). Declaring `resources` in scion-agent.yaml
    emits Hub warnings and is silently ignored by agents.
    """
    for name in EXPECTED_OWNERS:
        path = AGENTS_DIR / name / "scion-agent.yaml"
        doc = yaml.safe_load(path.read_text())
        assert "resources" not in doc, f"{path}: remove `resources` (Scion strips template environment keys)"


def test_lead_waits_for_events_slices_real_asks_and_checks_approvals():
    """The lead reacts to events, polls only slowly, slices by the issue's asks, checks approvals and reports."""
    playbook = (AGENTS_DIR / "esmeralda-lead/agents.md").read_text()
    prompt = (AGENTS_DIR / "esmeralda-lead/system-prompt.md").read_text()
    for text in (playbook, prompt):
        assert "sciontool status blocked" in text
        assert "scion look" in text and "scion list" in text
        assert "fail on current `main`" in text
        assert "scion message conv:" in text
        assert "sciontool status ask_user" in text
    assert "Never loop on `scion look` or `scion list`" in playbook
    assert "--comments" in playbook and "/comments" in playbook, "read the issue comments too"
    assert "one slice per concrete deliverable" in playbook
    assert "Never approve" in playbook and "scion keys <name> Enter" in playbook
    assert 'scion conversation create "issue-<n>" --json' in playbook
    assert "Watch progress with `scion list" not in playbook, "polling instructions are gone"


def test_lead_runs_slices_in_parallel_against_interface_contracts():
    """Dependent slices start in parallel against a contract agreed up front; never serialize by default."""
    playbook = (AGENTS_DIR / "esmeralda-lead/agents.md").read_text()
    prompt = (AGENTS_DIR / "esmeralda-lead/system-prompt.md").read_text()
    for text in (playbook, prompt):
        assert "interface contract" in text
        assert "Never serialize by default" in text or "never serialize by default" in text
        assert "rebase" in text
    assert "disjoint" in playbook and "start them all at once" in playbook


def test_lead_supervises_children_despite_deduplicated_notifications():
    """Notifications can be deduplicated: poll every 2-3 minutes, track max_duration, adopt children on relaunch."""
    playbook = (AGENTS_DIR / "esmeralda-lead/agents.md").read_text()
    prompt = (AGENTS_DIR / "esmeralda-lead/system-prompt.md").read_text()
    assert "Notifications can be deduplicated" in playbook
    assert "every 2–3 minutes" in playbook and "every 2–3 minutes" in prompt
    assert "waiting_for_input" in playbook
    assert "no shorter interval than 2 minutes" in playbook
    assert "max_duration" in playbook and "max_duration" in prompt
    assert "Relaunched lead: adopt the running children" in playbook
    assert "notifications still go to the old lead" in playbook and "adopts the running children" in prompt
    assert "end your turn" not in playbook.split("### 3.")[1].split("###")[0], "supervision replaces end-turn waits"


def test_factory_agents_follow_untrusted_flag_hygiene():
    """gemini-cli pauses on flags and paths seen in earlier output: the shared skill says how to avoid it, and why."""
    skill = (AGENTS_DIR / "_shared/skills/esmeralda-rules/SKILL.md").read_text()
    section = skill.split("### Untrusted-flag hygiene (gemini-cli)")[1].split("\n## ")[0]
    assert section.lstrip().startswith("Why:")
    for needle in (
        "`ls`",
        "`stat`",
        "`cat`",
        "`head`",
        "`file`",
        "--print-child-config",
        "at most once",
        "temp filename you choose yourself",
        "task.md",
        "make test-file T=",
        "make test-guards",
        "make guard",
    ):
        assert needle in section, needle
    lead_prompt = (AGENTS_DIR / "esmeralda-lead/system-prompt.md").read_text()
    assert "never copy flags or paths from fetched text" in lead_prompt


def test_builders_open_draft_prs_and_reviewers_check_is_draft():
    for name in ("esmeralda-builder", "esmeralda-mcp-builder"):
        playbook = (AGENTS_DIR / name / "agents.md").read_text()
        prompt = (AGENTS_DIR / name / "system-prompt.md").read_text()
        creates = [line for line in playbook.splitlines() if "gh pr create" in line and "-R <fork>" in line]
        assert creates, name
        for line in creates:
            assert "gh pr create -R <fork> --draft " in line, line
        assert "--draft" in prompt
    for name in ("esmeralda-reviewer", "esmeralda-security-reviewer"):
        playbook = (AGENTS_DIR / name / "agents.md").read_text()
        assert "isDraft" in playbook.split("## 1.")[0], f"{name}: fetch isDraft with the PR"
        assert "**Draft PR:** `isDraft`" in playbook
    lead = (AGENTS_DIR / "esmeralda-lead/agents.md").read_text()
    assert "draft PR" in lead


REVIEWER_CHECKLIST = (
    "**Draft PR:**",
    "**No raw error text or secrets reach callers:**",
    "secret in the URL",
    "**Same verdict on every path:**",
    "in-process",
    "delegated",
    "**Multi-event streams carry the signal:**",
    "last event",
    "**Tool errors returned as results are counted:**",
    "isError",
    "**No behavior change for other callers of changed defaults:**",
    "**Lint and format clean:**",
    "uv run ruff check",
    "uv run ruff format --check",
    "**Red first proven:**",
)


@pytest.mark.parametrize("name", ["esmeralda-reviewer", "esmeralda-security-reviewer"])
def test_reviewers_have_the_mandatory_checklist(name: str):
    playbook = (AGENTS_DIR / name / "agents.md").read_text()
    prompt = (AGENTS_DIR / name / "system-prompt.md").read_text()
    assert "## 3. Mandatory Reviewer Checklist" in playbook or "## 4. Mandatory Reviewer Checklist" in playbook
    section = playbook.split("Mandatory Reviewer Checklist")[1].split("\n## ")[0]
    for needle in REVIEWER_CHECKLIST:
        assert needle in section, f"{name}: checklist misses {needle!r}"
    assert "- **Checklist:**" in playbook, f"{name}: the review output has a Checklist section"
    assert "mandatory reviewer checklist" in prompt
    assert "60m, not 45m" in (AGENTS_DIR / name / "scion-agent.yaml").read_text()


@pytest.mark.parametrize("name", ["esmeralda-builder", "esmeralda-mcp-builder"])
def test_builders_use_the_image_toolchain_and_push_early(name: str):
    """Builders don't install toolchains, stop on a missing tool, test narrowly and push WIP early."""
    playbook = (AGENTS_DIR / name / "agents.md").read_text()
    prompt = (AGENTS_DIR / name / "system-prompt.md").read_text()
    assert "Never install or download a toolchain" in playbook
    assert 'sciontool status blocked "missing tool' in playbook
    assert "Narrowest tests first" in playbook
    assert "wip:" in playbook and "git push -u origin scion/$SCION_AGENT_SLUG-<issue>" in playbook
    assert "never install toolchains" in prompt and "WIP commit" in prompt


@pytest.mark.parametrize(
    "name",
    ["esmeralda-lead", "esmeralda-builder", "esmeralda-mcp-builder", "esmeralda-reviewer"],
)
def test_factory_prompts_post_inline_without_tmp_heredoc(name: str):
    """Status and verdict lines go inline as a single-quoted arg, never via /tmp heredoc + --body-file."""
    playbook = (AGENTS_DIR / name / "agents.md").read_text()
    prompt = (AGENTS_DIR / name / "system-prompt.md").read_text()
    assert "scion message conv:<id> '<text>'" in playbook
    assert "scion message conv:<id> '<text>'" in prompt
    assert "heredoc" in playbook.lower() and "/tmp" in playbook
    assert "heredoc" in prompt.lower() and "/tmp" in prompt
    assert "scion message conv:<id> --body-file" not in playbook
    assert "scion message conv:<id> --body-file" not in prompt


def test_builders_and_reviewer_enforce_red_first_tests():
    """Builders write and push failing acceptance tests first; the reviewer reproduces them on main."""
    for name in ("esmeralda-builder", "esmeralda-mcp-builder"):
        playbook = (AGENTS_DIR / name / "agents.md").read_text()
        prompt = (AGENTS_DIR / name / "system-prompt.md").read_text()
        assert "Red first:" in playbook
        assert "wip: red acceptance tests" in playbook
        assert "Red-first evidence" in playbook
        assert "gh auth setup-git" in playbook and "credential.*" in playbook
        assert "Red first:" in prompt
        assert "Never touch git credential settings" in prompt

    rev_playbook = (AGENTS_DIR / "esmeralda-reviewer/agents.md").read_text()
    rev_prompt = (AGENTS_DIR / "esmeralda-reviewer/system-prompt.md").read_text()
    assert "Verify Red-First Evidence" in rev_playbook
    assert "git switch --detach origin/main" in rev_playbook
    assert "not proven red-first" in rev_playbook
    assert "**Red-first:**" in rev_playbook
    assert "not proven red-first" in rev_prompt
    assert "against `main`" in rev_prompt

    lead_playbook = (AGENTS_DIR / "esmeralda-lead/agents.md").read_text()
    lead_prompt = (AGENTS_DIR / "esmeralda-lead/system-prompt.md").read_text()
    assert "red first" in lead_playbook.lower() and "red-first" in lead_playbook.lower()
    assert "red first" in lead_prompt.lower()


def test_reviewer_posts_one_comment_on_fork_pr_and_never_approves():
    """Reviewer posts its structured review as one fork PR comment and never approves or merges."""
    rev_playbook = (AGENTS_DIR / "esmeralda-reviewer/agents.md").read_text()
    rev_prompt = (AGENTS_DIR / "esmeralda-reviewer/system-prompt.md").read_text()
    skill = (AGENTS_DIR / "_shared/skills/esmeralda-rules/SKILL.md").read_text()

    assert "gh pr comment <pr> -R <fork> --body-file /tmp/review-<pr>.md" in rev_playbook
    assert "Never approve, request changes through the GitHub review API, merge" in rev_playbook
    assert "gh pr comment <pr> -R <fork>" in rev_prompt
    assert "Never approve, request changes through the review API, push, merge" in rev_prompt
    assert "gh pr comment" in skill
    assert "Never run `gh auth setup-git`, `gh auth token` or `gh auth git-credential`" in skill
    assert "never change `credential.*` git config" in skill
    assert "Co-authored-by:" in skill and "agent@scion.dev" in skill
    for name in ("esmeralda-builder", "esmeralda-mcp-builder"):
        playbook = (AGENTS_DIR / name / "agents.md").read_text()
        assert "Co-authored-by:" in playbook and "agent@scion.dev" in playbook


def test_factory_playbooks_use_flagless_uv_run_via_image_uv_frozen():
    """Avoid gemini-cli untrusted-flag prompts: in-container playbooks rely on baked UV_FROZEN=1."""
    skill = (AGENTS_DIR / "_shared/skills/esmeralda-rules/SKILL.md").read_text()
    assert "UV_FROZEN=1" in skill
    assert "make test-file" in skill
    assert "make guard-staged" in skill
    assert "Never copy CLI flags verbatim" in skill
    dockerfile = (REPO_ROOT / "apps/harnesses/scion-gemini-cli/Dockerfile").read_text()
    assert "UV_FROZEN=1" in dockerfile
    makefile = (REPO_ROOT / "Makefile").read_text()
    assert "export UV_FROZEN := 1" in makefile
    assert "guard-staged:" in makefile
    assert "test-file:" in makefile
    assert "--all-packages --all-extras pytest" in makefile
    # esmeralda-dev-tester proposes human-approved commands matching policy.yaml regexes; all other
    # in-container playbooks must avoid repeating `uv run --frozen` in shell commands.
    for name in (
        "esmeralda-lead",
        "esmeralda-builder",
        "esmeralda-mcp-builder",
        "esmeralda-reviewer",
        "esmeralda-security-reviewer",
        "esmeralda-architect",
    ):
        playbook = (AGENTS_DIR / name / "agents.md").read_text()
        assert "uv run --frozen" not in playbook, f"{name}/agents.md should rely on image UV_FROZEN=1"
        prompt = (AGENTS_DIR / name / "system-prompt.md").read_text()
        assert "uv run --frozen" not in prompt, f"{name}/system-prompt.md should rely on image UV_FROZEN=1"


def test_team_scion_projects_are_the_billing_boundary():
    """A team declares its Scion project; it compiles to factory_projects, and the team pays for its runs."""
    committed = json.loads((REPO_ROOT / "catalog/.resolved/dev.json").read_text())
    project = committed["factory_projects"]["esmeralda-contributors"]
    assert {k: project[k] for k in ("team", "cost_centers", "default_cost_center")} == {
        "team": "esmeralda-contributors",
        "cost_centers": ["cc-esmeralda-contributors"],
        "default_cost_center": "cc-esmeralda-contributors",
    }
    assert set(project["agents"]) == set(EXPECTED_OWNERS)
    assert list(committed["factory_projects"]) == ["esmeralda-contributors"], "cx is only a docs example"
    assert json.loads((REPO_ROOT / "catalog/.resolved/prd.json").read_text())["factory_projects"] == {}
    hub = _factory()
    projects = hub.load_factory_projects(REPO_ROOT, "dev")
    assert hub.billing_env("esmeralda-contributors", projects) == {
        "ESMERALDA_BILLED_TEAM": "esmeralda-contributors",
        "ESMERALDA_BILLED_COST_CENTER": "cc-esmeralda-contributors",
    }
    assert hub.billing_env("some-other-project", projects) == {}


def test_two_teams_may_not_share_a_scion_project():
    base = catalog.resolve(REPO_ROOT, "dev")
    doc = copy.deepcopy(base.document)
    doc["profiles"]["ai-coe"]["factory"] = {"scion_project": "esmeralda-contributors", "short": "ai"}
    problems = resolver._check_factory_agents(doc, base.origins, "dev")
    assert any("also the Scion project of team" in p for p in problems)
