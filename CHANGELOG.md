# Changelog

## Unreleased

### MCP Authorization

- Sample MCP tools now enforce catalog-defined end-user authorization before dispatch,
  independently of the optional caller-attribution rollout. Operators must configure their
  allowed user domains and frontend OAuth client ID audiences. Empty lists deny user tokens.
- Removed `esmeralda.mcp_authz.decode_jwt_claims`. Decoding an unsigned payload is not
  authentication; use `verify_request` or `UserTokenVerifier` for cryptographic verification.
- Removed the `AUTHZ_MOCK_USER` authentication bypass. Local development uses a real user
  credential; offline tests sign synthetic tokens with a local test key.
- Removed SPIFFE-header validation from the end-user guard. `X-Agent-Spiffe-Id` is not proof
  of workload identity. Workload admission remains in `esmeralda.attribution.CallerGuard`,
  based on the platform-verified identity and catalog allowlist. The legacy
  `VerifiedCaller.agent_spiffe_id` field remains for compatibility and is always `None`.
- `esmeralda verify` accepts `--user-token` / `ESMERALDA_USER_TOKEN` and an explicit,
  dev-only `--gcloud-user-token` fallback. Partner discovery remains available, but
  `user_required` tools deny a partner request without verified end-user identity.
