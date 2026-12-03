# Scion-to-Envoy Governed MCP Bridge

This directory provides a zero-dependency, Python 3 standard-library localhost proxy (`mcp_oidc_proxy.py`) that lets coding agents running inside **Scion** containers (for example Gemini CLI) invoke Esmeralda's internal Streamable HTTP MCP servers through the Envoy gateway adapter with full caller identity, `CallerGuard` enforcement, and BigQuery `esmeralda.usage` attribution — **with zero Apigee dependency** for internal MCPs.

## End-to-End Architecture

```text
Scion container (agent SA)
  ├── Gemini CLI (settings.json -> http://127.0.0.1:8788/<service>/mcp)
  └── mcp_oidc_proxy.py (127.0.0.1:8788)
        │  1. Fetches & caches Google OIDC ID token (format=full,
        │     aud=https://<service>.esmeralda.internal) from metadata server
        │  2. Injects Authorization: Bearer <id_token>,
        │     X-Esmeralda-Billed-Team, X-Esmeralda-Cost-Center
        │  3. Verifies internal CA (ESMERALDA_CA_CERT_PATH)
        ▼
Esmeralda Internal HTTPS Load Balancer (*.esmeralda.internal)
        ▼
Envoy Gateway Adapter (token = "none")
        │  • Extracts verified caller principal from ID token in usage.lua
        │  • Emits structured esmeralda.usage access log -> Cloud Logging -> BigQuery
        │  • Forwards the original agent SA ID token unchanged (gcp_authn skipped)
        ▼
Cloud Run MCP Server (IAM invoker auth + CallerGuard ASGI middleware)
        │  • Cloud Run IAM validates the Google-signed OIDC ID token
        │  • CallerGuard checks ESMERALDA_CALLER_ALLOWLIST & X-Esmeralda-Cost-Center
        │  • Echoes X-Esmeralda-Billed-Team and streams Streamable HTTP / SSE response
        ▼
BigQuery (esmeralda.usage records & FinOps attribution views)
```

### Why no Apigee is needed for internal MCPs

Apigee is Esmeralda's optional partner front door for external API consumers (API keys, products, and external quotas). Internal agents running in Scion already possess a Google Cloud service account identity via the GCE/Scion metadata server. Routing Scion MCP traffic through Envoy (`token = "none"`) preserves the agent's real OIDC ID token end to end so:

1. **Cloud Run IAM** cryptographically verifies the Scion agent's service account.
2. **Envoy's `usage.lua`** records the verified caller principal and route in `esmeralda.usage` logs for BigQuery.
3. **`CallerGuard`** enforces the catalog-compiled allowlist (`ESMERALDA_CALLER_ALLOWLIST`) and validates `X-Esmeralda-Cost-Center` in-process before any MCP tool executes.

## Configuration

Start `mcp_oidc_proxy.py` as a background sidecar/helper process inside the Scion container:

```bash
python3 integrations/scion/mcp/mcp_oidc_proxy.py
```

| Environment Variable | Default | Description |
|---|---|---|
| `ESMERALDA_MCP_PROXY_PORT` | `8788` | Localhost port on `127.0.0.1`. |
| `ESMERALDA_INTERNAL_DOMAIN` | `esmeralda.internal` | Internal DNS zone for `<service>.<domain>`. |
| `ESMERALDA_CA_CERT_PATH` (or `ESMERALDA_CA_CERT`) | *(system trust store)* | Path to Esmeralda's internal Root CA PEM bundle. |
| `GCE_METADATA_HOST` / `GCE_METADATA_ROOT` / `ESMERALDA_METADATA_HOST` | `metadata.google.internal` | GCE/Scion/GKE metadata server host for OIDC ID token minting. |
| `ESMERALDA_ID_TOKEN_MODE` | `metadata` | `metadata` (VM GSA OIDC token, optional `ESMERALDA_IMPERSONATE_SA`) or `agent-identity` (GKE unbound SPIFFE Agent Identity JWT verified fail-closed; rejects `ESMERALDA_IMPERSONATE_SA`). |
| `ESMERALDA_IMPERSONATE_SA` | *(unset)* | Optional service account email to impersonate via IAM Credentials `generateIdToken` (`metadata` mode only). |
| `ESMERALDA_TOKEN_REFRESH_MARGIN_SECONDS` | `300` | Seconds before JWT `exp` to proactively refresh a cached per-audience token. |
| `ESMERALDA_BILLED_TEAM` | *(unset)* | Optional team name injected as `X-Esmeralda-Billed-Team`. |
| `ESMERALDA_COST_CENTER` (or `ESMERALDA_BILLED_COST_CENTER`) | *(unset)* | Optional cost center injected as `X-Esmeralda-Cost-Center` (checked by `CallerGuard`). |
| `ESMERALDA_MCP_ALLOWED_SERVICES` | *(all valid DNS labels)* | Optional comma-separated allowlist of MCP service names the proxy will forward to. |
| `ESMERALDA_UPSTREAM_TIMEOUT_SECONDS` | `300` | Upstream socket timeout in seconds. |

### Run origin headers

Inside a Scion agent the proxy also sends the run the call belongs to, computed once at start: `X-Esmeralda-Run` (`SCION_LAUNCH_ID`, else `SCION_AGENT_ID`), `X-Esmeralda-Root-Run` (`SCION_AGENT_ID`), `X-Esmeralda-Scion-Project` (`SCION_PROJECT_ID`), `X-Esmeralda-Origin`, `X-Esmeralda-Initiated-By` (`SCION_CREATOR`), `X-Esmeralda-Agent` (`ESMERALDA_AGENT`) and `X-Esmeralda-Issue` (`ESMERALDA_ISSUE`). A child started with `python3 mcp_oidc_proxy.py --print-child-config | scion start ... --config -` (the harness image ships the same code as `/usr/local/bin/llm_gateway_proxy.py`) inherits the payer, origin, initiator, root run and issue through `ESMERALDA_ROOT_CONTEXT` and reports its parent in `X-Esmeralda-Parent-Run`. Each request also carries a W3C `traceparent` whose trace id is derived from the run id, so a run's tool and model calls share one `trace_id`. Agent-supplied `X-Esmeralda-*` headers are dropped (and, inside a run, the caller's `traceparent` / `tracestate`), and values that don't match the usage contract are never sent. The gateway checks these headers against the verified service account and strips them; see [Run origin and chargeback](../../../docs/src/5-integrations/scion-factory.md#run-origin-and-chargeback).

## Gemini CLI Configuration

Point `mcpServers` in the Scion container's Gemini CLI `settings.json` at the localhost proxy using Gemini CLI's Streamable HTTP `httpUrl` field (see [`gemini-mcp-settings.example.json`](gemini-mcp-settings.example.json)):

```json
{
  "mcpServers": {
    "income-verification": {
      "httpUrl": "http://127.0.0.1:8788/income-verification/mcp"
    },
    "legacy-dms": {
      "httpUrl": "http://127.0.0.1:8788/legacy-dms/mcp"
    },
    "corporate-email": {
      "httpUrl": "http://127.0.0.1:8788/corporate-email/mcp"
    }
  }
}
```

## Security Properties

- **Loopback-only binding:** listens exclusively on `127.0.0.1`.
- **Strict route validation:** accepts only `/<service>/mcp` where `<service>` is a lowercase RFC 1123 DNS label; rejects dot segments, encoded slashes (`%2f`/`%5c`), and invalid host characters with `400`.
- **No credential forwarding from client:** incoming `Authorization` and `X-Serverless-Authorization` headers are stripped and replaced with the per-service metadata OIDC ID token.
- **Unbuffered SSE streaming:** upstream `text/event-stream` and chunked responses are forwarded incrementally via `read1()` and HTTP/1.1 chunked encoding so MCP notifications and streaming tool outputs arrive without buffering.

## Running Unit Tests

```bash
uv run --frozen pytest integrations/scion/mcp/test_mcp_oidc_proxy.py
```
