#!/usr/bin/env bash
# Wrapper launched as a child of `sciontool init --` so PID 1 stays sciontool.
# Starts the localhost auth-swap proxy in the background and waits until it is
# accepting connections before exec'ing the requested command (e.g. gemini or tmux).
set -euo pipefail

PROXY_HOST="${ESMERALDA_PROXY_HOST:-127.0.0.1}"
PROXY_PORT="${ESMERALDA_PROXY_PORT:-8787}"
PROXY_SCRIPT="${ESMERALDA_PROXY_SCRIPT:-/usr/local/bin/llm_gateway_proxy.py}"
PROXY_LOG="${ESMERALDA_PROXY_LOG:-/tmp/esmeralda-llm-gateway-proxy.log}"
CA_CERT_PATH="${ESMERALDA_CA_CERT_PATH:-/etc/esmeralda/internal-ca.pem}"
WAIT_SECS="${ESMERALDA_PROXY_WAIT_SECS:-10}"

is_proxy_listening() {
  python3 - "$PROXY_HOST" "$PROXY_PORT" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    with socket.create_connection((host, port), timeout=0.25):
        sys.exit(0)
except OSError:
    sys.exit(1)
PY
}

if [[ "${ESMERALDA_DISABLE_LLM_PROXY:-0}" != "1" ]]; then
  if ! is_proxy_listening; then
    python3 "${PROXY_SCRIPT}" >>"${PROXY_LOG}" 2>&1 &
    PROXY_PID=$!

    deadline=$(( $(date +%s) + WAIT_SECS ))
    while ! is_proxy_listening; do
      if ! kill -0 "${PROXY_PID}" 2>/dev/null; then
        echo "[esmeralda-entrypoint] llm_gateway_proxy exited early; log:" >&2
        cat "${PROXY_LOG}" >&2 || true
        exit 1
      fi
      if (( $(date +%s) >= deadline )); then
        echo "[esmeralda-entrypoint] timed out waiting for ${PROXY_HOST}:${PROXY_PORT}; log:" >&2
        cat "${PROXY_LOG}" >&2 || true
        exit 1
      fi
      sleep 0.1
    done
  fi

  export GOOGLE_GENAI_USE_VERTEXAI="${GOOGLE_GENAI_USE_VERTEXAI:-true}"
  export GOOGLE_VERTEX_BASE_URL="${GOOGLE_VERTEX_BASE_URL:-http://${PROXY_HOST}:${PROXY_PORT}}"
fi

if [[ -f "${CA_CERT_PATH}" && -z "${NODE_EXTRA_CA_CERTS:-}" ]]; then
  export NODE_EXTRA_CA_CERTS="${CA_CERT_PATH}"
fi

exec "$@"
