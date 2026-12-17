# Scion Antigravity CLI Harness for Esmeralda

Container image for Scion's built-in `antigravity` harness-config: [Antigravity CLI](https://antigravity.google/product/antigravity-cli) (`agy`) in its Enterprise LLM Gateway mode, behind the same localhost auth-swap proxy as `scion-gemini-cli`, so every model call reaches Esmeralda's `llm-gateway` as the agent's own identity. Design, models and limits: [Antigravity CLI Harness (Gateway Mode)](../../../docs/src/5-integrations/scion-antigravity-harness.md).

## Files

| File | In the image | Purpose |
|---|---|---|
| `Dockerfile` | | Pinned agy (version + SHA-256), gateway env, root-owned policy and wrapper |
| `agy-gateway.sh` | `/usr/local/bin/agy` | Drops every other auth route (`AGY_ADC_AUTH`, `AGY_TOKEN`, API keys, ADC, base URL overrides), forces gateway mode, then runs `/usr/local/lib/antigravity/agy`. `ESMERALDA_AGY_BINARY` is a test seam |
| `admin_settings.json` | `/etc/antigravity/admin_settings.json` | agy's admin policy: gateway URL, wire protocol, placeholder key, `routeWebFetch`, model list. Takes precedence over env vars and user settings |
| `../scion-gemini-cli/llm_gateway_proxy.py` | `/usr/local/bin/llm_gateway_proxy.py` | The shared proxy (one copy) |
| `../scion-gemini-cli/entrypoint-wrapper.sh` | `/usr/local/bin/entrypoint-wrapper.sh` | The shared entrypoint wrapper: starts the proxy, git credential helper, OTel attributes |

No credential is in the image (the build fails if an OAuth token, `gh` hosts file or ADC file is present). The gateway API key is a fixed placeholder that the proxy replaces with the agent's ID token.

## Build

`uv run --frozen esmeralda build scion-antigravity` builds it in Cloud Build (`.cloudbuild/scion-antigravity.yaml`, build context `apps/harnesses`) on the Esmeralda shell image that `uv run --frozen esmeralda build scion` pushes as `scion-base`. By hand:

```bash
docker build -f apps/harnesses/scion-antigravity/Dockerfile \
  --build-arg BASE_IMAGE=localhost/scion/scion-base-esmeralda:latest \
  -t localhost/scion/scion-antigravity-esmeralda:latest \
  apps/harnesses
```

To upgrade agy, change `AGY_VERSION`, `AGY_BUILD` and `AGY_SHA256` together (the archive is `cli_linux_x64.tar.gz` under the release's folder in the public `antigravity-public` bucket; compute its SHA-256 after checking it against the SHA-512 in the public release manifest).

## Tests

```bash
uv run --frozen pytest tests/security/test_factory_antigravity_image.py apps/harnesses/scion-gemini-cli/test_llm_gateway_proxy.py
```
