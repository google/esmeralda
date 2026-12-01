# MCP Server Starter Template

Copy this directory to build a new Envoy-routed MCP server (for example, `loyalty` or `shipping`) in 15–30 minutes.

## What is included

| File | Purpose |
|---|---|
| `main.py` | FastMCP server mounted at `/mcp` (`stateless_http=True`, `json_response=True`) inside Starlette with `GET /health` and `CallerGuard` middleware. |
| `tools.json` | JSON Schema tool contract published to Agent Registry as `mcp_server_spec`. Keep it in sync with `@mcp.tool()` functions in `main.py`. |
| `caller_guard.py` | Byte-identical vendored copy of `packages/esmeralda/src/esmeralda/attribution.py`. Do not edit manually. |
| `otel_setup.py` | OpenTelemetry tracing and metrics (`init_telemetry()`, `trace_tool()`). |
| `pyproject.toml` | Package metadata using only dependencies already pinned in the workspace `uv.lock`. |
| `Dockerfile` / `.dockerignore` | Non-root `python:3.12-slim` image installing hash-pinned `requirements.lock`. |
| `test_main.py` | Pytest suite covering `/health`, MCP tool execution, `CallerGuard` allow/deny, and OTLP exporter config. |

## Quick-start workshop checklist

### 1. Copy and implement your tools (5 min)

```bash
cp -r apps/services/_template apps/services/loyalty
```

1. Rename `name = "example-mcp"` to `name = "loyalty"` in `apps/services/loyalty/pyproject.toml`.
2. Update `FastMCP(name="loyalty")` in `main.py` and `OTEL_SERVICE_NAME` default in `otel_setup.py`.
3. Replace `get_sample_record` with your domain `@mcp.tool()` functions using synthetic data only (for example, `get_loyalty_balance(customer_id)` and `redeem_points(customer_id, points)`).
4. Update `tools.json` so every `@mcp.tool()` name, description, and `inputSchema` matches.
5. Update `test_main.py` and run tests + lint:

```bash
uv run --frozen pytest apps/services/loyalty/test_main.py
uv run --frozen ruff check apps/services/loyalty
```

### 2. Wire into local development (5 min)

1. Add `"apps/services/loyalty"` to `[tool.uv.workspace].members` in the root `pyproject.toml` (and re-lock via `make lock` when committing).
2. Assign a free local port (for example, `8016`) in `packages/esmeralda/src/esmeralda/local_mcp.py`.
3. Wire the MCP toolset URL into your specialist agent (for example, `apps/agents/order-ops-specialist/`) and test end-to-end locally:

```bash
uv run --frozen esmeralda query apps/agents/support-assistant --local-mcp
```

### 3. Register in the catalog and route via Envoy (5 min)

1. Create `catalog/teams/ai-coe/mcp/loyalty.yaml` declaring the owner team, allowed callers (for example, `order-ops-specialist` and `test-vm`), and `gateway: envoy`.
2. Add `"loyalty" = "envoy"` under `gateways.host_rules` in `infrastructure/live/dev/env.yaml`.
3. Resolve the catalog:

```bash
uv run --frozen esmeralda catalog resolve --env dev --write
```

### 4. Deploy and verify governance (10 min)

1. Add `infrastructure/live/dev/layer-5-workloads/services/loyalty/terragrunt.hcl` pointing directly to `infrastructure/modules/5-workloads/services/mcp-service` (use `refunds` or `notifications` as a reference) and wire it into `gateways/envoy` and `iap-egress`.
2. Build and deploy:

```bash
uv run --frozen esmeralda build loyalty
uv run --frozen esmeralda deploy services/loyalty --env dev
```

3. Verify end-to-end:
   - `uv run --frozen esmeralda verify --env dev --scenario store` passes.
   - Authorized requests return `X-Esmeralda-Billed-Team` and log an `esmeralda.usage` record from Envoy.
   - Unregistered callers receive `403` from `CallerGuard` and Agent Gateway egress.
