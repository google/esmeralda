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

"""Credentials on the upstream hop (H1, H6; UC8, UC9).

* MCP targets (no audience, as the live units configure them): the caller's own token goes through
  unchanged, so the MCP's Cloud Run IAM and caller guard see the real caller, not Envoy.
* Agent targets (Agent Runtime): the caller's token is replaced by the gateway's access token.
* Targets with a Cloud Run audience (bring-your-own upstreams): the gateway's own ID token for that
  audience, fetched once.
"""

from fakes import FakeMetadataServer, bearer, jwt_claims

MCP_HOST = "legacy-dms.esmeralda.internal"
EMAIL_HOST = "corporate-email.esmeralda.internal"


def test_mcp_upstream_receives_the_caller_token_unchanged(gateway, mcp_upstream, metadata):
    before = sum(metadata.id_calls.values())

    gateway.post(MCP_HOST, "/mcp", json={}, headers={"Authorization": "Bearer caller-id-token"})

    assert bearer(mcp_upstream.last) == "caller-id-token"
    assert sum(metadata.id_calls.values()) == before, "Envoy minted its own ID token for an MCP target"


def test_mcp_upstream_receives_the_serverless_authorization_header_unchanged(gateway, mcp_upstream):
    """Cloud Run validates X-Serverless-Authorization first; it reaches the MCP as the caller sent it."""
    gateway.post(
        MCP_HOST,
        "/mcp",
        json={},
        headers={"X-Serverless-Authorization": "Bearer caller-id-token", "Authorization": "Bearer other"},
    )

    assert mcp_upstream.last.header_values("x-serverless-authorization") == ["Bearer caller-id-token"]
    assert bearer(mcp_upstream.last) == "other"


def test_mcp_upstream_without_caller_token_gets_none(gateway, mcp_upstream):
    """No gateway token is added: a call without a credential stays without one (Cloud Run rejects it)."""
    gateway.post(MCP_HOST, "/mcp", json={})

    assert mcp_upstream.last.header_values("authorization") == []


SPECIALIST_HOST = "ai-coe-mortgage-specialist.esmeralda.internal"


def test_specialist_upstream_receives_access_token(gateway, specialist_upstream):
    gateway.get(SPECIALIST_HOST, "/v1/card", headers={"Authorization": "Bearer caller-id-token"})

    assert bearer(specialist_upstream.last) == FakeMetadataServer.ACCESS_TOKEN


def test_caller_authorization_is_replaced_on_agent_hosts(gateway, specialist_upstream):
    """Agent Runtime takes access tokens only: the caller's ID token never reaches it."""
    gateway.get(SPECIALIST_HOST, "/v1/card", headers={"Authorization": "Bearer caller-id-token"})

    assert "caller-id-token" not in specialist_upstream.last.headers["authorization"]


def test_caller_tokens_never_travel_next_to_the_gateway_token(gateway, specialist_upstream):
    """Even two caller Authorization headers leave exactly one header, holding only the gateway's token."""
    callers = [("Authorization", "Bearer caller-a"), ("Authorization", "Bearer caller-b")]

    assert gateway.raw("GET", SPECIALIST_HOST, "/v1/card", headers=callers).status == 200

    assert bearer(specialist_upstream.last) == FakeMetadataServer.ACCESS_TOKEN
    assert not [value for _, value in specialist_upstream.last.header_lines if "caller-" in value]


def test_access_tokens_are_cached(gateway, specialist_upstream, metadata):
    gateway.get(SPECIALIST_HOST, "/v1/card")  # warm the cache
    before = metadata.access_calls
    assert before >= 1, "the access-token path was never exercised"

    for _ in range(20):
        assert gateway.get(SPECIALIST_HOST, "/v1/card").status_code == 200

    assert metadata.access_calls == before


# Targets with a Cloud Run audience: the module's ID-token path.


def test_audience_target_receives_id_token_for_its_audience(id_token_gateway, mcp_upstream):
    id_token_gateway.post(MCP_HOST, "/mcp", json={}, headers={"Authorization": "Bearer caller-id-token"})

    token = bearer(mcp_upstream.last)
    assert token != "caller-id-token"
    assert jwt_claims(token)["aud"] == mcp_upstream.url


def test_each_audience_target_gets_a_token_for_its_own_audience(id_token_gateway, mcp_upstream, upstreams):
    email = upstreams["corporate-email"]
    email.reset()

    id_token_gateway.post(MCP_HOST, "/mcp", json={})
    id_token_gateway.post(EMAIL_HOST, "/mcp", json={})

    assert jwt_claims(bearer(mcp_upstream.last))["aud"] == mcp_upstream.url
    assert jwt_claims(bearer(email.last))["aud"] == email.url


def test_id_tokens_are_cached_per_audience(id_token_gateway, mcp_upstream, metadata):
    id_token_gateway.post(MCP_HOST, "/mcp", json={})  # warm the cache
    before = metadata.id_calls[mcp_upstream.url]
    assert before >= 1, "the ID-token path was never exercised"

    for _ in range(20):
        assert id_token_gateway.post(MCP_HOST, "/mcp", json={}).status_code == 200

    assert metadata.id_calls[mcp_upstream.url] == before
    assert metadata.unexpected == []
