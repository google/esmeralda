# packages/esmeralda/AGENTS.md

Local rules for the `esmeralda` runtime library. The root `AGENTS.md` still applies. User docs:
`docs/src/4-esmeralda-library/` (`guide.md`, `reference.md`); keep them in sync with any API change.

## API surface

Every agent image depends on this package, so treat these as public API (change them only with
care, and update both agents and the docs in the same PR):

| Surface | Module | Purpose |
|---|---|---|
| `prepare()`, `finalize()` | `lifecycle.py` | Process lifecycle; `prepare()` must run before the agent creates its clients |
| `create_app(root_agent, *, name="agent", plugins=())` | `app.py` | ADK `App` with `EsmeraldaTelemetryPlugin` first; routes Gemini models through the model gateway when configured |
| `models.route_models(agent)`, `models.gemini(name)` | `models.py` | Model egress through `ESMERALDA_MODEL_GATEWAY_URL` (unbound ID token for the runtime identity, plus `traceparent`); no-op when unset |
| `EsmeraldaTelemetryPlugin` | `plugin.py` | Caller context and telemetry per request |
| `mcp.toolset(url, prefix=...)`, `mcp.headers_for(...)` | `mcp.py` | MCP toolset with ID token, the delegated user credential (opt-in per host, see `user_credential`), `X-Agent-Spiffe-Id`, `X-API-Key`, and W3C `traceparent` / `tracestate` |
| `user_credential.outgoing_headers(...)`, `user_credential.redact(...)` | `user_credential.py` | Which hosts receive the user credential (`ESMERALDA_USER_CREDENTIAL_TARGETS`) and redaction; the credential never enters telemetry |
| `auth_manager.resolve_user_token(ctx, ...)`, `auth_manager.DelegatedContext`, `auth_manager.spiffe_id()` | `auth_manager.py` | Agent Identity Auth Manager client (3LO/2LO delegation & SPIFFE identity) |
| `mcp_authz.verify_request(headers, ...)` | `mcp_authz.py` | Cryptographic end-user token verification with cached or offline Google certificates; vendored byte-identical into MCP services |
| `attribution.CallerGuard`, `attribution.decide`, `attribution.current()` | `attribution.py` | Catalog caller guard: platform-verified caller → catalog caller → team, deny/flag unknown callers. Standard library only: MCP servers vendor it byte-identical as `apps/services/*/caller_guard.py` (copy it over after every change; a guard test checks) |
| `a2a.remote_agent(name, url=..., description=...)` | `a2a.py` | `RemoteA2aAgent` pinned to the gateway URL, card from `<url>/v1/card`, with W3C `traceparent` / `tracestate` propagation in headers and A2A metadata |
| `auth.id_token(audience)`, `auth.access_token()`, `auth.token_kind(url)`, `auth.bearer_token(url)` | `auth.py` | Cached ID and OAuth2 access tokens (plus `*_async`) for the runtime identity (the agent's own Agent Identity on Agent Runtime); ID tokens are always requested unbound (`bind_id_token=False`, so they survive the Agent Gateway), access tokens keep the library default; impersonates `SERVICE_ACCOUNT_EMAIL` only when that deprecated opt-in is set; skipped for local URLs |
| `context.user_token(ctx)`, `context.CallerContext`, `context.caller_span_context(ctx)` | `context.py` | End-user token, caller identity, and A2A W3C trace context propagation |
| `esmeralda run -- <cmd>` / `serve` / `query` | `cli.py` (+ `certs.py`, `serve.py`, `query.py`) | Container entrypoint (installs the Agent Gateway root CA), server from `agent.yaml`, one client for ADK and A2A |
| `esmeralda query --local-mcp`, `esmeralda serve --local-mcp`, `python -m esmeralda.local_mcp` | `local_mcp.py` | Development only (lazy-imported by the CLI, never by agent images): the list of local MCP servers and ports; starts them on 127.0.0.1 for a query or while `serve` runs (`make serve`), or until Ctrl+C for `make run-mcp-local`, and always stops what it started |
| `esmeralda mcp` / `status` / `doctor` / `units` / `plan` / `apply` / `deploy` / `destroy` / `build` / `lock` / `release` / `verify` / `logs` / `contracts` / `guard` / `state` / `factory` | `cli.py` + `ops/` (`deploy.py`, `build.py`, `release.py`, `lock.py`, `state.py`, `factory.py` + `factory_bootstrap.py` + `factory_debug.py` + `factory_reconcile.py` + `scion_hub.py`) | Read-only MCP server (`mcp`) and first-class platform operations CLI (`--json` + human formatters, destroy guard on `apply` and on every unit of `deploy`, image builds and the running-image check, `uv.lock` regeneration in Cloud Build and its offline check, release promotion, sensitive content `guard`, remote GCS Terraform `state` status & safe backup-first migration, agent factory Scion hub bootstrap/drift/sync/start/reconcile and read-only agent debugging: logs/look/conversations/inspect); the Make deploy/build/lock/release targets are aliases of these commands |
| `AgentConfig` | `config.py` | Parsed `agent.yaml` (`framework`, `env`, `local_env`, `agent_card`) |

The top-level `esmeralda` namespace exports only `prepare`, `finalize`, `create_app` and
`EsmeraldaTelemetryPlugin`; import the rest from their modules (`from esmeralda import mcp, a2a`).

## Rules

- Keep it generic: no agent-, team- or environment-specific values (project IDs, hostnames other than defaults documented as examples).
- Dependencies are declared in `pyproject.toml`; any change needs `make lock` and a committed `uv.lock`. The wheel is built into each agent image by `esmeralda build <agent>` (`make build-<agent>`) and installed with `--no-deps`, so every runtime dependency must also be in the agents' locked set.
- Python ≥ 3.12, ruff settings from the root `pyproject.toml` (line length 120).
- Every `ESMERALDA_*` operator setting the CLI (`cli.py`, `ops/`, `catalog/`) reads must be listed in `infrastructure/esmeralda.env.example` (`envfile.EXAMPLE_FILE`); `tests/guards/test_env_example.py` fails otherwise. Read them through `repo.tool_env()` (environment first, then the user-local env file). Runtime variables set by Terraform on jobs or by the factory on runs go into that test's `NOT_OPERATOR_VARS` instead.

## Tests

- `make test-agents` runs this package's tests together with the agents'; alone: `uv run --package esmeralda --extra dev pytest packages/esmeralda/tests/`.
- Tests are offline (no GCP calls): mock credentials and HTTP. Add a test in `tests/` for every behaviour change.
- After a change that affects serving, auth or headers, also run `make query AGENT=support-assistant` locally and, once deployed, with `TARGET=remote ENV=<env>`.
