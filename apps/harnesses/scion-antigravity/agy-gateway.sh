#!/usr/bin/env bash
# /usr/local/bin/agy in Esmeralda's scion-antigravity image: runs the real Antigravity CLI
# (/usr/local/lib/antigravity/agy) in Enterprise LLM Gateway mode only, through the localhost
# auth-swap proxy (llm_gateway_proxy.py), so every model call reaches the llm-gateway as the agent's
# own identity.
#
# /etc/antigravity/admin_settings.json already pins the gateway URL and the model list (it takes
# precedence over the environment). This wrapper removes the other auth routes, which agy would
# otherwise try first: AGY_ADC_AUTH=true (exported by Scion's antigravity provisioner when it picks
# its vertex-ai auth) makes agy call Vertex AI directly with Application Default Credentials and
# ignore the gateway. Scion's generated agy-wrapper.sh and the agentapi shim both exec `agy` from
# PATH, so they land here.
set -euo pipefail

REAL_AGY="${ESMERALDA_AGY_BINARY:-/usr/local/lib/antigravity/agy}"
PROXY_PORT="${ESMERALDA_PROXY_PORT:-8787}"

# Other auth routes and endpoint overrides: never used in this image.
unset AGY_ADC_AUTH AGY_TOKEN AGY_USE_GCP \
  GEMINI_API_KEY GOOGLE_API_KEY GOOGLE_APPLICATION_CREDENTIALS \
  GOOGLE_GEMINI_BASE_URL GOOGLE_VERTEX_BASE_URL GOOGLE_GENAI_USE_VERTEXAI CLOUD_CODE_URL \
  AGY_LLM_GATEWAY_HEADERS AGY_LLM_GATEWAY_PROXY_URL AGY_LLM_GATEWAY_CA_CERT \
  AGY_LLM_GATEWAY_CLIENT_CERT AGY_LLM_GATEWAY_CLIENT_KEY AGY_LLM_GATEWAY_EXTRA_MODELS

# Gateway mode through the local proxy. The key is a fixed placeholder: the proxy replaces it with
# the agent's ID token and never forwards it.
export AGY_LLM_GATEWAY_URL="http://127.0.0.1:${PROXY_PORT}"
export AGY_LLM_GATEWAY_WIRE_PROTOCOL="genai"
export AGY_LLM_GATEWAY_API_KEY="esmeralda-local-proxy"
export AGY_LLM_GATEWAY_MODELS="${AGY_LLM_GATEWAY_MODELS:-gemini-4-neon,gemini-4-hydrogen}"
export AGY_CLI_DISABLE_AUTO_UPDATE="true"

exec "${REAL_AGY}" "$@"
