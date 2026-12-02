# Scion Gemini CLI Harness for Esmeralda

Reusable container image wrapping the Scion Gemini CLI harness (`scion-gemini-cli`) with an auto-starting localhost auth-swap proxy (`llm_gateway_proxy.py`) that routes Gemini CLI Vertex AI calls through Esmeralda's LLM gateway.

The same `Dockerfile` also builds the image of Scion's built-in `shell` harness (`--target shell`, on Scion's `scion-base`, pushed as `scion-base`). The approvers' execution containers run that image.

## Toolchain

Both images carry the tools a factory agent (or an approver) needs to work on this repository without installing anything at run time. Each tool is pinned in the `Dockerfile` to an exact version and the SHA-256 of its release asset, and the build fails on a mismatch:

| Tool | Why |
|---|---|
| `uv` | `uv run --frozen ...` (the image sets `UV_FROZEN=1`) |
| Terraform | `make test-terraform` and the `esmeralda plan` / `apply` wrappers; at least 1.12.2 (layer 2's `net-swp` module) |
| Terragrunt | `esmeralda plan` / `apply` |
| `gh` | pull requests and issues; replaces the real binary behind Scion's `gh` wrapper |

To upgrade a tool, change its `*_VERSION` and `*_SHA256` build args together. Take the hash from the project's own published checksums for the `linux_amd64` asset.

## Credentials

No credential is ever in the image (the build fails if a `gh` hosts file or an ADC file is present):

* **GitHub:** `gh` authenticates at run time only. When the agent's Scion project has a bound GitHub App installation, the hub injects a short-lived installation token for the project's repository as `GITHUB_TOKEN`. `sciontool` refreshes it before it expires, and Scion's wrapper at `/usr/bin/gh` (`sciontool gh-wrapper`) passes the current token to the real binary (`/usr/bin/gh.real`). Don't set `GH_TOKEN` in the image, the harness env or project env vars: the wrapper treats a caller's `GH_TOKEN` as an override and stops using the refreshed App token.
* **Google Cloud:** agents act as the factory service account their project assigns (the hub mints tokens through its metadata server). An approver logs in inside their own execution container.
* **Certificates:** the hub VM adds the internal Root CA at deploy time.

## Telemetry

Don't set `GEMINI_TELEMETRY_*` or `OTEL_*` here. When the hub's telemetry is on, Scion's gemini-cli provisioner sets them. It points gemini-cli's native telemetry at `sciontool`'s collector on `127.0.0.1:4317`, with prompt logging off. Setting any of them to another value makes the agent fail to start with a native telemetry policy conflict.

## How it works

1. `sciontool init --` remains PID 1 (preserving zombie reaping, signal forwarding, and Scion capabilities).
2. `/usr/local/bin/entrypoint-wrapper.sh` starts `/usr/local/bin/llm_gateway_proxy.py` on `127.0.0.1:8787`, waits until the port is accepting connections, sets default `GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_VERTEX_BASE_URL`, and `NODE_EXTRA_CA_CERTS`, and `exec`s the container command (`gemini`, `tmux`, etc.).
3. `llm_gateway_proxy.py` replaces the client's OAuth2 bearer token with a cached Google OIDC ID token (`format=full`) fetched from the GCE/Scion metadata endpoint (or IAM `generateIdToken` when impersonating a service account), prefixes Vertex AI paths with the gateway base path (default `/llm`), preserves query strings (including `?alt=sse`), and streams SSE responses unbuffered (with a JSON-array-to-SSE fallback).
4. Inside a Scion agent, every model call also carries the [run origin headers](../../../docs/src/5-integrations/scion-factory.md#run-origin-and-chargeback) (`X-Esmeralda-Billed-Team`, `X-Esmeralda-Run`, `X-Esmeralda-Root-Run`, `X-Esmeralda-Agent`, ...) and a W3C `traceparent` whose trace id is derived from the run id, so the gateways record the payer, the run and one `trace_id` per run. The code is the same block as in the MCP proxy (`integrations/scion/mcp/mcp_oidc_proxy.py`); `tests/guards/test_run_origin_copies.py` keeps the two copies identical. Headers the agent sends itself (`X-Esmeralda-*`, `traceparent`, `tracestate`) are replaced.
5. A parent agent hands its run to a child with `python3 /usr/local/bin/llm_gateway_proxy.py --print-child-config | scion start ... --config -` (an inline agent config that sets `ESMERALDA_ROOT_CONTEXT`); `--print-child-context` prints the bare value.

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
| `SCION_*`, `ESMERALDA_BILLED_TEAM`, `ESMERALDA_BILLED_COST_CENTER`, `ESMERALDA_AGENT`, `ESMERALDA_ORIGIN`, `ESMERALDA_ISSUE`, `ESMERALDA_ROOT_CONTEXT` | set by the hub, the project, the template and the parent | The run origin; see [Run origin and chargeback](../../../docs/src/5-integrations/scion-factory.md#run-origin-and-chargeback) |

## Build

`uv run --frozen esmeralda build scion` builds both images in Cloud Build (`.cloudbuild/scion-gemini-cli.yaml`). By hand:

```bash
docker build \
  --build-arg BASE_IMAGE=localhost/scion/scion-gemini-cli:latest \
  -t localhost/scion/scion-gemini-cli-esmeralda:latest \
  apps/harnesses/scion-gemini-cli
docker build --target shell \
  --build-arg BASE_IMAGE=localhost/scion/scion-base:latest \
  -t localhost/scion/scion-base-esmeralda:latest \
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
