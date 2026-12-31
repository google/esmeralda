# Copyright 2026 Google LLC
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at https://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software distributed under the
# License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND.

"""Signed-token validation and real MCP dispatch, using only locally generated keys and fake data."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import crypt, jwt
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.testclient import TestClient

from esmeralda import attribution, mcp_authz

REPO = Path(__file__).resolve().parents[3]
AUDIENCE = "https://tools.example.org"
AGENT = "agent@example.iam.gserviceaccount.com"


@pytest.fixture(scope="module")
def keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                               serialization.NoEncryption())
    public = private.public_key().public_bytes(serialization.Encoding.PEM,
                                               serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return crypt.RSASigner.from_string(pem, key_id="test-key"), {"test-key": public}


@pytest.fixture
def sign(keys):
    def make(**overrides):
        claims = {"iss": "https://accounts.google.com", "sub": "synthetic-user", "email": "user@example.org",
                  "email_verified": True, "aud": AUDIENCE, "iat": int(time.time()) - 5,
                  "exp": int(time.time()) + 600, **overrides}
        return jwt.encode(keys[0], claims).decode()
    return make


@pytest.fixture
def verifier(keys):
    return mcp_authz.UserTokenVerifier(allowed_audiences=[AUDIENCE], allowed_domains=["example.org"], certs=keys[1])


@pytest.mark.parametrize("override", [
    {"iss": "https://attacker.example"}, {"exp": 1}, {"exp": None}, {"iat": 99999999999},
    {"aud": "wrong-audience"}, {"aud": None}, {"email_verified": False}, {"email_verified": 1},
    {"email": "user@other.org"}, {"email": "agent@example.iam.gserviceaccount.com"},
    {"sub": ""}, {"email": None}, {"exp": True}, {"nbf": 99999999999}, {"email_verified": "true"},
])
def test_rejects_signed_but_unauthorized_claims(sign, verifier, override):
    with pytest.raises(mcp_authz.AuthorizationError):
        verifier.verify(sign(**override))


def test_accepts_signature_and_never_trusts_a_forged_payload(sign, verifier):
    token = sign()
    assert verifier.verify(token)["sub"] == "synthetic-user"
    head, body, _ = token.split(".")
    for forged in (f"{head}.{body}.Zm9yZ2Vk", "opaque", "a.b.c"):
        with pytest.raises(mcp_authz.AuthorizationError) as error:
            verifier.verify(forged)
        assert forged not in str(error.value)


def test_empty_domain_or_audience_configuration_fails_closed(keys, sign):
    for audiences, domains in (([AUDIENCE], []), ([], ["example.org"]), ([AUDIENCE], ["@", "*"])):
        guard = mcp_authz.UserTokenVerifier(allowed_audiences=audiences, allowed_domains=domains, certs=keys[1])
        with pytest.raises(mcp_authz.AuthorizationError):
            guard.verify(sign())


def test_inline_certificates_work_without_egress_or_an_image_bundled_certificate(keys, sign, monkeypatch):
    monkeypatch.setenv(mcp_authz.CERTS_JSON_ENV, json.dumps(keys[1]))
    monkeypatch.delenv(mcp_authz.CERTS_FILE_ENV, raising=False)
    monkeypatch.setenv(mcp_authz.ALLOWED_AUDIENCES_ENV, AUDIENCE)
    monkeypatch.setenv(mcp_authz.ALLOWED_DOMAINS_ENV, "example.org")
    monkeypatch.setattr(mcp_authz, "urlopen", Mock(side_effect=AssertionError("No egress permitted")))
    assert mcp_authz.verify_request({"X-User-Token": sign()}, enforce=True).email == "user@example.org"
    monkeypatch.setenv(mcp_authz.CERTS_JSON_ENV, "invalid-json")
    with pytest.raises(mcp_authz.AuthorizationError) as error:
        mcp_authz.verify_request({"X-User-Token": sign()}, enforce=True)
    assert error.value.status_code == 503


def test_token_algorithm_and_key_id_cannot_choose_an_untrusted_key(keys, sign, verifier):
    import base64
    header, payload, signature = sign().split(".")
    for data in ({"alg": "none", "kid": "test-key"}, {"alg": "HS256", "kid": "test-key"},
                 {"alg": "RS256", "kid": "unknown", "jku": "https://attacker.example/keys"}):
        forged = base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
        with pytest.raises(mcp_authz.AuthorizationError):
            verifier.verify(f"{forged}.{payload}.{signature}")


def test_no_mock_or_opaque_token_bypass(monkeypatch, verifier):
    monkeypatch.setenv("AUTHZ_MOCK_USER", "user@example.org")
    with pytest.raises(mcp_authz.AuthorizationError):
        mcp_authz.verify_request({}, enforce=True, verifier=verifier)
    assert mcp_authz.verify_request({}, enforce=False, verifier=verifier).user_identity is None
    with pytest.raises(mcp_authz.AuthorizationError):
        mcp_authz.verify_request({"X-User-Token": "opaque"}, enforce=False, verifier=verifier)


@pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
def test_existing_enforcement_environment_values_still_require_a_user(value, monkeypatch):
    monkeypatch.setenv(mcp_authz.ENFORCE_ENV, value)
    with pytest.raises(mcp_authz.AuthorizationError):
        mcp_authz.verify_request({})


def test_configured_and_legacy_headers_are_verified(sign, verifier, monkeypatch):
    token = sign()
    monkeypatch.setenv("USER_CREDENTIAL_HEADER", "X-Custom-User")
    for name in ("X-Custom-User", "X-User-Token", "User-Auth-Token"):
        assert mcp_authz.verify_request({name: token}, enforce=True, verifier=verifier).email == "user@example.org"
    with pytest.raises(mcp_authz.AuthorizationError):
        mcp_authz.verify_request({"X-User-Token": token, "User-Auth-Token": "different"}, verifier=verifier)


def test_repeated_headers_cannot_shadow_a_user_credential(sign, verifier):
    token = sign()
    identical = [("X-User-Token", token), ("x-user-token", "Bearer " + token)]
    assert mcp_authz.verify_request(identical, verifier=verifier).email == "user@example.org"
    with pytest.raises(mcp_authz.AuthorizationError):
        mcp_authz.verify_request([("X-User-Token", token), ("x-user-token", "forged")], verifier=verifier)


def test_google_certificate_cache_and_failure_after_expiry(keys, sign, monkeypatch):
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(keys[1]).encode()
    response.headers = {"Cache-Control": "public, max-age=3600"}
    fetch = Mock(return_value=response)
    monkeypatch.setattr(mcp_authz, "urlopen", fetch)
    guard = mcp_authz.UserTokenVerifier(allowed_audiences=[AUDIENCE], allowed_domains=["example.org"])
    guard.verify(sign())
    guard.verify(sign())
    assert fetch.call_count == 1
    guard._certs_until = 0
    fetch.side_effect = OSError("offline")
    with pytest.raises(mcp_authz.AuthorizationError) as error:
        guard.verify(sign())
    assert error.value.status_code == 503
    with pytest.raises(mcp_authz.AuthorizationError):
        guard.verify(sign())
    assert fetch.call_count == 2  # an outage cannot queue another timeout for each waiting request


def test_access_introspection_is_opt_in_hash_cached_and_expires(monkeypatch, verifier):
    verifier.allow_access_tokens = True
    raw = {"expires_in": 600, "audience": AUDIENCE, "user_id": "synthetic-user",
           "email": "user@example.org", "verified_email": True}
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read.return_value = json.dumps(raw).encode()
    fetch = Mock(return_value=response)
    monkeypatch.setattr(mcp_authz, "urlopen", fetch)
    token = "synthetic-access-token"
    verifier.verify(token)
    verifier.verify(token)
    assert fetch.call_count == 1
    assert token not in repr(verifier._access)
    key = next(iter(verifier._access))
    verifier._access[key] = (0, verifier._access[key][1])
    fetch.side_effect = OSError("unreachable")
    with pytest.raises(mcp_authz.AuthorizationError):
        verifier.verify(token)


def _workload_token(email=AGENT, *, subject=None):
    # The existing caller guard trusts this marker only after platform authentication.
    import base64
    claims = {"sub": subject} if subject is not None else {"email": email}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"Bearer e30.{body}.{attribution.STRIPPED_SIGNATURE}"


def _allowlist():
    return attribution.Allowlist.from_mapping({"callers": [{"principal": AGENT, "caller": "agent", "team": "ai"}]})


def _call(client, tool, arguments=None, token=None, agent=AGENT):
    headers = {"Authorization": _workload_token(agent), "Accept": "application/json, text/event-stream"}
    if token:
        headers["X-User-Token"] = token
    return client.post("/mcp", headers=headers,
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": tool, "arguments": arguments or {}}})


def test_authorization_modes_and_catalog_caller_boundary(verifier, sign):
    seen = []
    async def dispatch(request):
        seen.append(request.scope["state"].get("esmeralda.user"))
        return JSONResponse({"ok": True})
    app = Starlette(routes=[Route("/mcp", dispatch, methods=["POST"])])
    guard = attribution.CallerGuard(app, _allowlist(), sensitive_tools=["sensitive"],
        tool_authorization={"required": {"mode": "user_required"}, "optional": {"mode": "user_optional"},
                            "workload": {"mode": "workload"}},
        user_verifier=partial(mcp_authz.verify_request, verifier=verifier))
    with TestClient(guard) as client:
        assert _call(client, "required").status_code == 401
        assert _call(client, "required", token=sign()).status_code == 200
        assert _call(client, "optional").status_code == 200
        assert _call(client, "optional", token="forged").status_code == 401
        assert _call(client, "workload").status_code == 200
        assert _call(client, "workload", agent="stranger@example.org").status_code == 403
        assert _call(client, "sensitive", token=sign()).status_code == 403
        assert _call(client, "unknown", token=sign()).status_code == 403
        assert client.post("/mcp", content="[]", headers={"Authorization": _workload_token()}).status_code == 400
    assert len(seen) == 3


@pytest.mark.parametrize("prefix", ["principal://", "spiffe://"])
def test_native_agent_identity_does_not_replace_required_user_identity(prefix, verifier, sign):
    path = ("agents.global.org-0000000000.system.id.goog/resources/aiplatform/projects/000000000000/"
            "locations/us-central1/reasoningEngines/synthetic-agent")
    executed = []
    async def dispatch(request):
        executed.append(request.scope["state"].get("esmeralda.user"))
        return JSONResponse({"ok": True})
    allowlist = attribution.Allowlist.from_mapping({"callers": [
        {"principal": "principal://" + path, "caller": "synthetic-agent", "team": "ai"},
    ]})
    guard = attribution.CallerGuard(Starlette(routes=[Route("/mcp", dispatch, methods=["POST"])]),
        allowlist, tool_authorization={"read": {"mode": "user_required"}, "search": {"mode": "workload"}},
        user_verifier=partial(mcp_authz.verify_request, verifier=verifier))
    with TestClient(guard) as client:
        def call(tool, *, user=None, subject=prefix + path):
            headers = {"Authorization": _workload_token(subject=subject)}
            if user:
                headers["X-User-Token"] = user
            return client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1,
                "method": "tools/call", "params": {"name": tool}})
        assert call("read").status_code == 401
        assert call("read", user=sign(email=AGENT)).status_code == 403
        assert executed == []
        assert call("read", user=sign()).status_code == 200
        assert call("read", user=sign(), subject=prefix + path + "-unlisted").status_code == 403
        assert call("search").status_code == 200
    assert len(executed) == 2
    assert executed[0].email == "user@example.org"
    assert executed[1] is None


@pytest.mark.parametrize("mounted", [False, True])
def test_mount_prefix_cannot_bypass_tool_authorization(mounted, verifier, sign):
    executed = []
    async def dispatch(request):
        executed.append(request.scope["state"]["esmeralda.user"].email)
        return JSONResponse({"ok": True})
    inner = Starlette(routes=[Route("/mcp", dispatch, methods=["POST"])])
    guard = attribution.CallerGuard(inner, _allowlist(), tool_authorization={"read": {"mode": "user_required"}},
                                   user_verifier=partial(mcp_authz.verify_request, verifier=verifier))
    app = Starlette(routes=[Mount("/tools", app=guard)]) if mounted else guard
    path = "/tools/mcp" if mounted else "/mcp"
    client = TestClient(app, root_path="" if mounted else "/tools")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read"}}
    headers = {"Authorization": _workload_token()}
    assert client.post(path, json=body, headers=headers).status_code == 401
    assert executed == []
    response = client.post(path, json=body, headers={**headers, "X-User-Token": sign()})
    assert response.status_code == 200, response.text
    assert executed == ["user@example.org"]


@pytest.fixture
def caller_guard_enabled():
    return True


def _load_service(name, monkeypatch, tmp_path, keys, caller_guard_enabled):
    path = REPO / "apps/services" / name
    certs = tmp_path / "certs.json"
    certs.write_text(json.dumps(keys[1]))
    monkeypatch.setenv(mcp_authz.CERTS_FILE_ENV, str(certs))
    monkeypatch.delenv(mcp_authz.CERTS_JSON_ENV, raising=False)
    monkeypatch.setenv(mcp_authz.ALLOWED_DOMAINS_ENV, "example.org")
    monkeypatch.setenv(mcp_authz.ALLOWED_AUDIENCES_ENV, AUDIENCE)
    import yaml
    source = yaml.safe_load((REPO / "catalog/teams/ai-coe/mcp" / f"{name}.yaml").read_text())
    monkeypatch.setenv(attribution.TOOL_AUTHORIZATION_ENV, json.dumps(source["tool_authorization"]))
    if caller_guard_enabled:
        monkeypatch.setenv(attribution.ALLOWLIST_ENV, json.dumps({"callers": [{"principal": AGENT, "team": "ai"}]}))
    else:
        monkeypatch.delenv(attribution.ALLOWLIST_ENV, raising=False)
    monkeypatch.syspath_prepend(str(path))
    for module in ("caller_guard", "mcp_authz"):
        monkeypatch.delitem(sys.modules, module, raising=False)
    monkeypatch.setitem(sys.modules, "otel_setup", SimpleNamespace(init_telemetry=lambda: Mock(),
        trace_tool=lambda *a, **kw: nullcontext(), trace_endpoint=lambda *a, **kw: nullcontext()))
    spec = importlib.util.spec_from_file_location(f"authz_service_{name.replace('-', '_')}", path / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return name, module


@pytest.fixture(params=["orders", "customers", "refunds", "notifications"])
def sensitive_service(request, monkeypatch, tmp_path, keys, caller_guard_enabled):
    return _load_service(request.param, monkeypatch, tmp_path, keys, caller_guard_enabled)


@pytest.fixture(params=["orders", "customers", "refunds", "notifications", "knowledge-base"])
def service(request, monkeypatch, tmp_path, keys, caller_guard_enabled):
    return _load_service(request.param, monkeypatch, tmp_path, keys, caller_guard_enabled)


@pytest.mark.parametrize("case", ["missing", "forged", "expired", "audience", "service_account", "valid"])
@pytest.mark.parametrize("caller_guard_enabled", [True, False])
def test_real_sensitive_tools_enforce_before_dispatch(sensitive_service, sign, case, caplog, monkeypatch):
    name, module = sensitive_service
    tools = {
        "orders": ("get_order", {"order_id": "ORD-2026-4102"}),
        "customers": ("get_customer", {"customer_id": "CUST-1001"}),
        "refunds": ("check_refund_eligibility", {"order_id": "ORD-2026-4102", "reason": "damaged"}),
        "notifications": ("send_customer_update", {
            "customer_id": "CUST-1001", "subject": "Synthetic", "message": "Test",
        }),
    }
    forged = sign().rsplit(".", 1)[0] + ".Zm9yZ2Vk"
    token = {"missing": None, "forged": forged, "expired": sign(exp=1),
             "audience": sign(aud="wrong"), "service_account": sign(email=AGENT), "valid": sign()}[case]
    helper = {
        "orders": "_get_order",
        "customers": "_get_customer",
        "refunds": "_check_eligibility",
        "notifications": "_send_customer_update",
    }[name]
    dispatch = Mock(wraps=getattr(module, helper))
    monkeypatch.setattr(module, helper, dispatch)
    with TestClient(module.app) as client:
        response = _call(client, *tools[name], token=token)
    if case == "valid":
        assert response.status_code == 200, response.text
        assert response.json()["result"].get("isError") is not True
        assert dispatch.call_count == 1
    else:
        assert response.status_code in (401, 403), response.text
        dispatch.assert_not_called()
    if token:
        assert token not in response.text and token not in caplog.text


@pytest.mark.parametrize("caller_guard_enabled", [True, False])
def test_real_discovery_and_workload_tool_stay_available(service):
    name, module = service
    with TestClient(module.app) as client:
        response = client.post("/mcp", headers={"Authorization": _workload_token(),
                                                "Accept": "application/json, text/event-stream"},
                               json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 200, response.text
        assert response.json()["result"]["tools"]
        assert {tool["name"] for tool in response.json()["result"]["tools"]} == set(module.app.tool_authorization)
        if name == "knowledge-base":
            response = _call(client, "search_policies", {"query": "return"})
            assert response.status_code == 200, response.text
            assert response.json()["result"].get("isError") is not True


def test_unknown_mode_flag_rollout_and_missing_configuration_cannot_authorize(verifier, sign, monkeypatch):
    async def forbidden_app(scope, receive, send):
        pytest.fail("Unauthorized request reached the application")
    rules = {"sensitive": {"mode": "unknown"}, "workload": {"mode": "workload"}}
    allowlist = attribution.Allowlist.from_mapping({"policy": {"unmapped_caller": "flag"}})
    guard = attribution.CallerGuard(forbidden_app, allowlist, tool_authorization=rules,
                                   sensitive_tools=["sensitive"],
                                   user_verifier=partial(mcp_authz.verify_request, verifier=verifier))
    client = TestClient(guard)
    assert _call(client, "sensitive", token=sign()).status_code == 403
    assert _call(client, "workload").status_code == 403
    monkeypatch.delenv(attribution.ALLOWLIST_ENV, raising=False)
    monkeypatch.delenv(attribution.TOOL_AUTHORIZATION_ENV, raising=False)
    client = TestClient(attribution.CallerGuard(forbidden_app, sensitive_tools=["sensitive"]))
    assert _call(client, "sensitive", token=sign()).status_code == 403


def test_user_identity_is_isolated_between_concurrent_requests(sign, verifier):
    seen = []
    async def app(scope, receive, send):
        await asyncio.sleep(0)
        seen.append(scope["state"]["esmeralda.user"].email)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
    guard = attribution.CallerGuard(app, _allowlist(), tool_authorization={"read": {"mode": "user_required"}},
                                   user_verifier=partial(mcp_authz.verify_request, verifier=verifier))
    async def request(email):
        scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": [
            (b"authorization", _workload_token().encode()), (b"x-user-token", sign(email=email).encode())]}
        async def receive():
            return {"type": "http.request", "body": json.dumps({"method": "tools/call",
                    "params": {"name": "read"}}).encode()}
        async def send(message):
            pass
        await guard(scope, receive, send)
        assert scope["state"]["esmeralda.user"].email == email
        assert attribution.current() is None
    async def concurrent():
        await asyncio.gather(*(request(f"user{i}@example.org") for i in range(20)))
    asyncio.run(concurrent())
    assert sorted(seen) == sorted(f"user{i}@example.org" for i in range(20))


def test_oversized_and_batched_mcp_requests_never_dispatch(verifier):
    async def forbidden(scope, receive, send):
        pytest.fail("Invalid request reached tool execution")
    app = attribution.CallerGuard(forbidden, _allowlist(), tool_authorization={"read": {"mode": "user_required"}},
                                  user_verifier=partial(mcp_authz.verify_request, verifier=verifier))
    # No lifespan handling is needed by this raw ASGI test application.
    client = TestClient(app)
    headers = {"Authorization": _workload_token()}
    assert client.post("/mcp", headers=headers, content=b"x" * (attribution.MAX_MCP_BODY + 1)).status_code == 413
    assert client.post("/mcp", headers=headers, json=[{"method": "tools/call"}]).status_code == 400
