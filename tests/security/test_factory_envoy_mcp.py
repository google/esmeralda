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

"""Offline contract and security guards for Factory -> Envoy MCP bridge wiring (#301).

Covers:
  - Envoy live units (dev/prd parity): factory VM GSAs (`factory_identity_emails`) and GKE SPIFFE
    principals (`factory_gke_identity_principals`) wired into `invoker_service_accounts`
    (`roles/run.invoker`, gated on MCP-only Envoy routing) and `caller_teams`, with zero `prd`
    changes when `scion` is disabled.
  - Envoy Terraform module (`gateways/envoy` + `config`): `caller_teams` validation accepts
    `principal://...` SPIFFE principals, `invokers` binding preserves `principal://` verbatim and
    prefixes emails with `serviceAccount:`, and MCP targets keep `audience = ""` so the caller's
    ID token reaches the upstream Cloud Run MCP server and `CallerGuard` unchanged.
  - Fail-closed `CallerGuard` (ASGI): uncatalogued factory VM GSAs and GKE SPIFFE tokens receive
    HTTP `403`, cost-center mismatches receive `403`, and catalog-authorized callers pass with
    `200` and `X-Esmeralda-Billed-Team`.
  - MCP localhost proxy (`integrations/scion/mcp/mcp_oidc_proxy.py`): SPIFFE `agent-identity` mode
    parity with `llm_gateway_proxy.py` (rejects `ESMERALDA_IMPERSONATE_SA`, bypasses `HTTP_PROXY`,
    fails closed on non-SPIFFE or bound tokens).
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import pathlib
import re
import sys
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
LIVE = REPO_ROOT / "infrastructure/live"
ENVOY_MOD = REPO_ROOT / "infrastructure/modules/5-workloads/gateways/envoy"
ENVOY_CONFIG_MOD = ENVOY_MOD / "config"
MCP_PROXY_PATH = REPO_ROOT / "integrations/scion/mcp/mcp_oidc_proxy.py"
CALLER_GUARD_PATH = REPO_ROOT / "apps/services/_template/caller_guard.py"

FACTORY_GSA = "fa-ec-bld-dev@example-factory.iam.gserviceaccount.com"
FACTORY_SPIFFE_SUB = (
    "spiffe://agents.global.org-1234567890.system.id.goog/resources/container/projects/999999/"
    "locations/us-central1-c/clusters/gke-scion-factory-dev/ns/scion-agents/sa/fa-ec-bld-dev"
)
FACTORY_SPIFFE_PRINCIPAL = "principal://" + FACTORY_SPIFFE_SUB.removeprefix("spiffe://")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _load_module(name: str, path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_jwt(claims: dict[str, Any]) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{payload}.synthetic-signature"


async def _call_asgi(
    app: Any, headers: list[tuple[bytes, bytes]], path: str = "/mcp"
) -> tuple[int, dict[str, str], bytes]:
    status = 0
    resp_headers: dict[str, str] = {}
    body_chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"{}", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            resp_headers.update(
                {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in message.get("headers", [])}
            )
        elif message["type"] == "http.response.body":
            body_chunks.append(message.get("body", b""))

    scope = {"type": "http", "method": "POST", "path": path, "headers": headers}
    await app(scope, receive, send)
    return status, resp_headers, b"".join(body_chunks)


# ── Envoy live units & Terraform module wiring ────────────────────────────────


def test_envoy_live_units_have_dev_prd_parity():
    dev = (LIVE / "dev/layer-5-workloads/gateways/envoy/terragrunt.hcl").read_text()
    prd = (LIVE / "prd/layer-5-workloads/gateways/envoy/terragrunt.hcl").read_text()
    assert dev.splitlines()[1:] == prd.splitlines()[1:]


@pytest.mark.parametrize("env", ["dev", "prd"])
def test_envoy_live_unit_wires_factory_gsa_and_gke_spiffe_invokers_and_caller_teams(env: str):
    code = _strip_comments((LIVE / env / "layer-5-workloads/gateways/envoy/terragrunt.hcl").read_text())

    # Gated on scion + gke.enabled, and Envoy invokers gated strictly on MCP-only routing (zero agent hosts).
    assert 'factory_enabled     = contains(try(local.env_vars.locals.integrations.enabled, []), "scion")' in code
    assert (
        "factory_gke_enabled = local.factory_enabled && "
        "try(local.env_vars.locals.integrations.scion.gke.enabled, false)"
    ) in code
    assert (
        "factory_mcp_invokers_enabled = local.factory_enabled && "
        "length(local.envoy_mcp_hosts) > 0 && length(local.envoy_agent_hosts) == 0"
    ) in code

    # Mock outputs cover both VM GSAs and GKE SPIFFE principals so fresh plans succeed.
    assert "factory_identity_emails = {}" in code
    assert "factory_gke_identity_principals = {}" in code

    # invoker_service_accounts includes catalog callers + gated VM GSAs + gated GKE SPIFFE principals.
    invokers = code.split("invoker_service_accounts", 1)[1].split("\n\n", 1)[0]
    assert "local.envoy_callers" in invokers
    assert (
        "local.factory_mcp_invokers_enabled ? "
        "sort(values(try(dependency.security.outputs.factory_identity_emails, {}))) : []"
    ) in invokers
    assert (
        "local.factory_mcp_invokers_enabled && local.factory_gke_enabled ? "
        "sort(values(try(dependency.security.outputs.factory_gke_identity_principals, {}))) : []"
    ) in invokers

    # caller_teams merges VM GSAs (lowercased) and GKE SPIFFE principals (case preserved).
    caller_teams = code.split("caller_teams = merge(", 1)[1]
    assert "dependency.security.outputs.factory_identity_emails" in caller_teams
    assert "dependency.security.outputs.factory_gke_identity_principals" in caller_teams
    assert "lower(lookup({" in caller_teams
    assert (
        "for key, spiffe_principal in try(dependency.security.outputs.factory_gke_identity_principals, {})"
    ) in caller_teams

    # MCP targets forward the caller's own ID token unchanged (audience = "").
    assert (
        'audience = entry.kind == "mcp" ? "" : '
        '"https://${local.env_vars.locals.region}-aiplatform.googleapis.com"'
    ) in code


def test_prd_env_keeps_scion_and_envoy_disabled_for_zero_prd_changes():
    repo_guards = _load_module("_repo_guards_envoy_mcp", REPO_ROOT / "tests/guards/test_repo_guards.py")
    prd = repo_guards.load_env_locals(LIVE / "prd/env.yaml")
    assert prd["integrations"]["enabled"] == []
    assert prd["integrations"]["scion"]["gke"]["enabled"] is False
    assert prd["gateways"]["enabled"] == []
    assert prd["gateways"]["host_rules"] == {}

    dev = repo_guards.load_env_locals(LIVE / "dev/env.yaml")
    assert "scion" in dev["integrations"]["enabled"]
    assert dev["integrations"]["scion"]["gke"]["enabled"] is True
    assert "envoy" in dev["gateways"]["enabled"]
    assert all(
        target in {"knowledge-base", "orders", "customers", "refunds", "notifications"}
        for target, backend in dev["gateways"]["host_rules"].items()
        if backend == "envoy"
    )


def test_envoy_module_supports_spiffe_principals_in_invokers_caller_teams_and_usage_lua():
    envoy_main = _strip_comments((ENVOY_MOD / "main.tf").read_text())
    assert 'role     = "roles/run.invoker"' in envoy_main
    assert (
        'startswith(m, "serviceAccount:") || startswith(m, "principal://") || startswith(m, "principalSet://")'
    ) in envoy_main
    assert "token_validated_by_cloud_run_iam = true" in envoy_main

    config_vars = _strip_comments((ENVOY_CONFIG_MOD / "variables.tf").read_text())
    match = re.search(r'can\(regex\("((?:\\.|[^"\\])+)",\s*principal\)\)', config_vars)
    assert match is not None, "caller_teams principal validation regex missing"
    pattern = re.compile(json.loads('"' + match.group(1) + '"'))
    assert pattern.fullmatch(FACTORY_GSA), "VM GSA email must pass caller_teams validation"
    assert pattern.fullmatch(FACTORY_SPIFFE_PRINCIPAL), "GKE SPIFFE principal:// must pass caller_teams validation"
    for bad in ("a,b", "a=b", "a|b", "a b", 'a"b', "a\\b"):
        assert not pattern.fullmatch(bad), f"caller_teams validation must reject {bad!r}"

    usage_lua = (ENVOY_CONFIG_MOD / "usage.lua").read_text()
    assert 'if result:sub(1, 9) == "spiffe://" then result = "principal://" .. result:sub(10) end' in usage_lua
    assert 'entry:match("^(.+)=([^=/]*)/([^=/]*)/([^=/]*)$")' in usage_lua


# ── Fail-closed CallerGuard behavior for uncatalogued vs authorized callers ──


@pytest.mark.parametrize(
    "claims",
    [
        {"email": FACTORY_GSA, "email_verified": True, "sub": "1122334455"},
        {"sub": FACTORY_SPIFFE_SUB},
    ],
    ids=["uncatalogued-vm-gsa", "uncatalogued-gke-spiffe"],
)
def test_caller_guard_rejects_uncatalogued_factory_callers_with_403(claims: dict[str, Any]):
    """Any factory agent (VM GSA or GKE SPIFFE) not listed for the target MCP in the catalog gets HTTP 403."""
    cg = _load_module("_caller_guard_factory_mcp", CALLER_GUARD_PATH)
    allowlist = cg.Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "token_validated_by": "cloud_run_iam",
            "callers": [
                {
                    "principal": "sa-test-vm@example.iam.gserviceaccount.com",
                    "caller": "test-vm",
                    "team": "platform",
                    "cost_centers": ["cc-platform"],
                }
            ],
        }
    )

    called = False

    async def inner(_scope: dict[str, Any], _receive: Any, send: Any) -> None:
        nonlocal called
        called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    guard = cg.CallerGuard(inner, allowlist=allowlist)
    status, _headers, body = asyncio.run(
        _call_asgi(guard, [(b"authorization", f"Bearer {_make_jwt(claims)}".encode())])
    )
    assert status == 403
    assert json.loads(body) == {"error": "caller not allowed", "reason": "unmapped"}
    assert called is False


@pytest.mark.parametrize(
    ("principal", "claims"),
    [
        (FACTORY_GSA, {"email": FACTORY_GSA, "email_verified": True, "sub": "1122334455"}),
        (FACTORY_SPIFFE_PRINCIPAL, {"sub": FACTORY_SPIFFE_SUB}),
    ],
    ids=["authorized-vm-gsa", "authorized-gke-spiffe"],
)
def test_caller_guard_accepts_catalog_authorized_factory_callers_and_enforces_cost_center(
    principal: str, claims: dict[str, Any]
):
    """Catalog-authorized factory identities pass CallerGuard and reject forged cost centers."""
    cg = _load_module("_caller_guard_factory_mcp_auth", CALLER_GUARD_PATH)
    allowlist = cg.Allowlist.from_mapping(
        {
            "policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"},
            "token_validated_by": "cloud_run_iam",
            "callers": [
                {
                    "principal": principal,
                    "caller": "esmeralda-builder",
                    "team": "esmeralda-contributors",
                    "cost_centers": ["cc-esmeralda-contributors"],
                }
            ],
        }
    )

    async def inner(_scope: dict[str, Any], _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b'{"ok":true}'})

    guard = cg.CallerGuard(inner, allowlist=allowlist)
    bearer = f"Bearer {_make_jwt(claims)}".encode()

    ok_status, ok_headers, _ = asyncio.run(
        _call_asgi(
            guard,
            [(b"authorization", bearer), (b"x-esmeralda-cost-center", b"cc-esmeralda-contributors")],
        )
    )
    assert ok_status == 200
    assert ok_headers["x-esmeralda-billed-team"] == "esmeralda-contributors"

    bad_status, _, bad_body = asyncio.run(
        _call_asgi(
            guard,
            [(b"authorization", bearer), (b"x-esmeralda-cost-center", b"cc-cx-br")],
        )
    )
    assert bad_status == 403
    assert json.loads(bad_body) == {"error": "caller not allowed", "reason": "declared_mismatch"}


# ── MCP proxy SPIFFE parity contract ──────────────────────────────────────────


def test_mcp_oidc_proxy_spiffe_parity_contract():
    source = MCP_PROXY_PATH.read_text(encoding="utf-8")
    for required in (
        "ESMERALDA_ID_TOKEN_MODE",
        "ESMERALDA_IMPERSONATE_SA",
        "ID_TOKEN_MODE_AGENT_IDENTITY",
        "validate_agent_identity_token",
        "fetch_agent_identity_id_token",
        "urllib.request.ProxyHandler({})",
    ):
        assert required in source, f"mcp_oidc_proxy.py missing {required!r}"
