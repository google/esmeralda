# Scion Gemini CLI Harness for Esmeralda

Reusable container image wrapping the Scion Gemini CLI harness (`scion-gemini-cli`) with an auto-starting localhost auth-swap proxy (`llm_gateway_proxy.py`) that routes Gemini CLI Vertex AI calls through Esmeralda's LLM gateway.

## How it works

1. `sciontool init --` remains PID 1 (preserving zombie reaping, signal forwarding, and Scion capabilities).
2. `/usr/local/bin/entrypoint-wrapper.sh` starts `/usr/local/bin/llm_gateway_proxy.py` on `127.0.0.1:8787`, waits until the port is accepting connections, sets default `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_VERTEX_BASE_URL`, and `NODE_EXTRA_CA_CERTS`, and `exec`s the container command (`gemini`, `tmux`, etc.).
3. `llm_gateway_proxy.py` replaces the client's OAuth2 bearer token with a cached Google OIDC ID token (`format=full`) fetched from the GCE/Scion metadata endpoint (or IAM `generateIdToken` when impersonating a service account), prefixes Vertex AI paths with the gateway base path (default `/llm`), preserves query strings (including `?alt=sse`), and streams SSE responses unbuffered (with a JSON-array-to-SSE fallback).

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `ESMERALDA_LLM_GATEWAY_URL` | `https://apigee.esmeralda.internal/llm` | Upstream LLM gateway base URL |
| `ESMERALDA_LLM_GATEWAY_AUDIENCE` | `<scheme>://<host>` of gateway URL | OIDC ID token audience |
| `ESMERALDA_CA_CERT_PATH` | `/etc/esmeralda/internal-ca.pem` | Optional PEM CA bundle for upstream TLS |
| `ESMERALDA_PROXY_HOST` | `127.0.0.1` | Localhost bind address |
| `ESMERALDA_PROXY_PORT` | `8787` | Localhost bind port |
| `ESMERALDA_IMPERSONATE_SA` | *(unset)* | Optional service account email to impersonate via IAM `generateIdToken` |
| `ESMERALDA_STATIC_ID_TOKEN` | *(unset)* | Optional static bearer token for local testing without a metadata server |
| `ESMERALDA_DISABLE_LLM_PROXY` | `0` | Set to `1` to bypass auto-starting the proxy |
| `GOOGLE_CLOUD_PROJECT` | *(unset)* | Default Vertex AI project when the client omits `/projects/<p>/locations/<l>` |
| `GOOGLE_CLOUD_LOCATION` | `global` | Default Vertex AI location when omitted |

## Build

```bash
docker build \
  --build-arg BASE_IMAGE=localhost/scion/scion-gemini-cli:latest \
  -t localhost/scion/scion-gemini-cli-esmeralda:latest \
  apps/harnesses/scion-gemini-cli
```

## Run

Mount your environment's internal Root CA certificate at runtime (never commit certificates into the repository):

```bash
docker run --rm \
  -v /path/to/internal-ca.pem:/etc/esmeralda/internal-ca.pem:ro \
  -e ESMERALDA_LLM_GATEWAY_URL=https://apigee.esmeralda.internal/llm \
  -e GOOGLE_CLOUD_PROJECT=esm-<env>-agents-<sfx> \
  -e GOOGLE_CLOUD_LOCATION=global \
  localhost/scion/scion-gemini-cli-esmeralda:latest \
  gemini --skip-trust -p "Hello from Esmeralda"
```

## Tests

```bash
uv run --frozen pytest apps/harnesses/scion-gemini-cli/test_llm_gateway_proxy.py
```
