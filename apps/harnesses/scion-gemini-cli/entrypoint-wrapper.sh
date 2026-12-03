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

# Enrich harness-native OTel telemetry (Cloud Logging / Cloud Trace) with Esmeralda RunContext
# attributes. Runs after `sciontool init` has validated its native telemetry policy, so exporting
# OTEL_* here never trips Scion's reserved-key check and never affects sciontool's own loopback
# providers (which pin their resource to Scion's Cloud Monitoring allowlist). Only validated,
# non-empty RunContext values are emitted; high-cardinality PII (initiated_by) and keys matching
# Scion's forbidden Cloud Monitoring dimension substrings (such as "conversation") are excluded
# (`esmeralda.run_id` already carries the run/conversation identifier recorded by the gateways).
_esmeralda_otel_attrs="$(python3 - <<'PY'
import base64, json, os, re, urllib.parse

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
ORIGIN_RE = re.compile(r"^(ui|cli|api|schedule|trigger(:[a-z0-9][a-z0-9_.-]{0,62})?)$")
ISSUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,127}$")

PATTERNS = {
    "agent": NAME_RE,
    "billed_team": NAME_RE,
    "run": RUN_ID_RE,
    "root_run": RUN_ID_RE,
    "parent_run": RUN_ID_RE,
    "origin": ORIGIN_RE,
    "issue": ISSUE_RE,
}


def valid(field, value):
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and PATTERNS[field].fullmatch(value) else None


def decode_root_context(raw):
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        decoded = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {}
    if not isinstance(decoded, dict):
        return {}
    out = {}
    for field in ("billed_team", "origin", "root_run", "parent_run", "issue"):
        val = valid(field, decoded.get(field))
        if val is not None:
            out[field] = val
    return out


def derive_origin(env):
    explicit = env.get("ESMERALDA_ORIGIN", "").strip().lower()
    if env.get("SCION_TRIGGER_ID", "").strip():
        source = env.get("ESMERALDA_TRIGGER_SOURCE", "").strip().lower()
        origin = f"trigger:{source}" if source else "trigger"
        return origin if ORIGIN_RE.fullmatch(origin) else "trigger"
    if explicit == "schedule":
        return "schedule"
    if env.get("SCION_CREATOR", "").strip().lower().endswith(".gserviceaccount.com"):
        return "api"
    if explicit == "cli":
        return "cli"
    return "ui"


env = os.environ
agent_id = valid("run", env.get("SCION_AGENT_ID", ""))
inherited = decode_root_context(env.get("ESMERALDA_ROOT_CONTEXT", ""))
is_run = agent_id is not None or bool(inherited)

fields = {
    "agent": env.get("ESMERALDA_AGENT", ""),
    "billed_team": env.get("ESMERALDA_BILLED_TEAM", ""),
    "run": valid("run", env.get("SCION_LAUNCH_ID", "")) or agent_id,
    "root_run": agent_id,
    "parent_run": None,
    "origin": derive_origin(env) if is_run else None,
    "issue": env.get("ESMERALDA_ISSUE", ""),
}
fields.update(inherited)

esmeralda_attrs = []
for attr_key, field in (
    ("esmeralda.agent", "agent"),
    ("esmeralda.billed_team", "billed_team"),
    ("esmeralda.run_id", "run"),
    ("esmeralda.root_run_id", "root_run"),
    ("esmeralda.parent_run_id", "parent_run"),
    ("esmeralda.origin", "origin"),
    ("esmeralda.issue", "issue"),
):
    val = valid(field, fields.get(field))
    if val is not None:
        esmeralda_attrs.append((attr_key, urllib.parse.quote(val, safe="-._~:")))

esmeralda_keys = {k for k, _ in esmeralda_attrs}
merged = []
for item in (env.get("OTEL_RESOURCE_ATTRIBUTES") or "").split(","):
    item = item.strip()
    if not item or "=" not in item:
        continue
    key, _ = item.split("=", 1)
    if key.strip() in esmeralda_keys:
        continue
    merged.append(item)

for key, encoded in esmeralda_attrs:
    merged.append(f"{key}={encoded}")

print(",".join(merged), end="")
PY
)"
if [[ -n "${_esmeralda_otel_attrs}" ]]; then
  export OTEL_RESOURCE_ATTRIBUTES="${_esmeralda_otel_attrs}"
fi
unset _esmeralda_otel_attrs

# On GCP-native telemetry export, suppress harness-native OTLP metric export when unset:
# sciontool derives canonical gen_ai.api.calls and scion.usage.tokens from Gemini CLI OTLP logs,
# whereas Gemini CLI's native Node.js OTel metrics carry default host/process resource dimensions
# outside Scion's Cloud Monitoring allowlist.
_scion_tel_provider="${SCION_TELEMETRY_CLOUD_PROVIDER:-}"
if [[ "${_scion_tel_provider,,}" == "gcp" && -z "${OTEL_METRICS_EXPORTER:-}" ]]; then
  export OTEL_METRICS_EXPORTER="none"
fi
unset _scion_tel_provider

# git push auth for the agent's shell commands. gemini-cli runs every shell command with
# GIT_CONFIG_NOSYSTEM=1 and appends its own overrides to GIT_CONFIG_COUNT, starting with an empty
# credential helper, which clears every helper git has read so far: the system, global
# (~/.gitconfig, where sciontool and gh's setup-git write theirs) and repository ones. So the
# first push failed with "could not read Username". gemini-cli keeps GIT_CONFIG_PARAMETERS
# (what `git -c` exports), and git reads it after GIT_CONFIG_COUNT, so a helper set here survives.
# It is Scion's own helper, scoped to github.com: `sciontool credential-helper` answers with the
# current GitHub App installation token from the file sciontool keeps refreshed (or refreshes it
# from the hub on demand). No token is ever in the image, the environment or a gitconfig file.
GIT_CREDENTIAL_HELPER_PARAM="'credential.https://github.com.helper'='!sciontool credential-helper'"
case "${GIT_CONFIG_PARAMETERS:-}" in
  *"${GIT_CREDENTIAL_HELPER_PARAM}"*) ;;
  "") export GIT_CONFIG_PARAMETERS="${GIT_CREDENTIAL_HELPER_PARAM}" ;;
  *) export GIT_CONFIG_PARAMETERS="${GIT_CONFIG_PARAMETERS} ${GIT_CREDENTIAL_HELPER_PARAM}" ;;
esac
unset GIT_CREDENTIAL_HELPER_PARAM

exec "$@"
