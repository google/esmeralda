#!/usr/bin/env bash
# Esmeralda agent factory hub: converges a single-node Scion Hub VM (layer 5 factories/scion-hub).
#
# Runs as root as the GCE startup-script at every boot, and every 10 minutes from
# esmeralda-hub-converge.timer (which this script installs), so a Terraform change to the instance
# metadata reaches the VM without a reboot. Idempotent: every step checks before it acts, and the hub
# restarts only when its binary, unit, settings.yaml or hub.env changed.
#
# All inputs are instance metadata attributes written by Terraform (no value is baked in here):
#   scion-version, scion-sha256 (optional pin of the linux archive), hub-name, admin-emails (comma
#   separated), iap-audience, factory-project, model-project, model-location, update-policy,
#   default-identity-mode, default-harness-config, harness-image (Artifact Registry digest ref),
#   harness-local-image, shell-image (Artifact Registry digest ref), shell-local-image,
#   agent-telemetry (cloud|off), internal-ca-pem.
#
# What it reproduces from Scion's single-node installer (scripts/single-node-vm/deploy.sh at the
# pinned release): Docker + the `scion` user (cloud-init.yaml), the checksum-verified release in the
# versioned layout /opt/scion/{releases/<tag>,current,previous} (scion-layout.sh), hub.env with a
# session secret generated once on the VM, settings.yaml in proxy (IAP) auth mode, the systemd unit,
# and the hub-scoped GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION env vars. What it adds: the hub's
# telemetry defaults (agents export to Cloud Logging/Monitoring/Trace in the factory project, the
# hub logs to Cloud Logging, so the hub UI's Logs and Metrics tabs have data). What it does not do:
# no network resources (layer 2), no IAM (layer 3), no image builds (Cloud Build); the harness and
# shell images are pulled by digest from Artifact Registry and only get the internal CA added in a
# local layer.
set -euo pipefail
umask 022

exec 9>/run/esmeralda-hub-converge.lock
flock -n 9 || { echo "[hub-converge] another run is in progress"; exit 0; }

readonly MD="http://metadata.google.internal/computeMetadata/v1"
readonly EMPTY_SHA256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
readonly INSTALL_ROOT="/opt/scion"
readonly SCION_HOME="/home/scion"
readonly SCION_UID=2000
readonly DATA_DEV="/dev/disk/by-id/google-scion-data"
readonly STATE_DIR="/var/lib/esmeralda-hub"

log() { echo "[hub-converge] $*"; }
fail() { echo "[hub-converge] ERROR: $*" >&2; exit 1; }
md() { curl -fsS -H 'Metadata-Flavor: Google' "${MD}/instance/attributes/$1"; }
md_opt() { md "$1" 2>/dev/null || true; }

SCION_VERSION="$(md scion-version)"
SCION_SHA256="$(md_opt scion-sha256)"
HUB_NAME="$(md hub-name)"
ADMIN_EMAILS="$(md_opt admin-emails)"
IAP_AUDIENCE="$(md iap-audience)"
FACTORY_PROJECT="$(md factory-project)"
MODEL_PROJECT="$(md model-project)"
MODEL_LOCATION="$(md_opt model-location)"
UPDATE_POLICY="$(md update-policy)"
IDENTITY_MODE="$(md default-identity-mode)"
DEFAULT_HARNESS="$(md default-harness-config)"
HARNESS_IMAGE="$(md_opt harness-image)"
HARNESS_LOCAL="$(md_opt harness-local-image)"
SHELL_IMAGE="$(md_opt shell-image)"
SHELL_LOCAL="$(md_opt shell-local-image)"
AGENT_TELEMETRY="$(md_opt agent-telemetry)"
CA_PEM="$(md_opt internal-ca-pem)"
PUBLIC_URL="$(md_opt public-url)"
TRUSTED_PROXIES="$(md_opt trusted-proxies)"
TRANSPORT_AUDIENCE="$(md_opt transport-oidc-audience)"
TRANSPORT_SA="$(md_opt transport-sa-email)"
INTERNAL_TLS_SECRET="$(md_opt internal-tls-secret)"
INTERNAL_TLS_HOSTNAME="$(md_opt internal-tls-hostname)"
MODEL_LOCATION="${MODEL_LOCATION:-global}"
AGENT_TELEMETRY="${AGENT_TELEMETRY:-off}"

# Everything below lands in files, SQL or shell words: validate the shapes first.
[[ "$SCION_VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+(-(preview|rc)\.[0-9]+)?$ ]] || fail "scion-version '$SCION_VERSION' is not a release tag"
[[ -z "$SCION_SHA256" || "$SCION_SHA256" =~ ^[0-9a-f]{64}$ ]] || fail "scion-sha256 is not a SHA-256"
[[ "$HUB_NAME" =~ ^[a-z][a-z0-9-]{0,30}$ ]] || fail "hub-name '$HUB_NAME' is invalid"
[[ "$IAP_AUDIENCE" =~ ^/projects/[0-9]+/locations/[a-z0-9-]+/services/[a-z0-9-]+$ ]] || fail "iap-audience is invalid"
[[ "$FACTORY_PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || fail "factory-project is invalid"
[[ "$MODEL_PROJECT" =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] || fail "model-project is invalid"
[[ "$MODEL_LOCATION" =~ ^[a-z0-9-]+$ ]] || fail "model-location is invalid"
[[ "$UPDATE_POLICY" =~ ^(disabled|notify|auto)$ ]] || fail "update-policy is invalid"
[[ "$IDENTITY_MODE" =~ ^(block|assign|passthrough)$ ]] || fail "default-identity-mode is invalid"
[[ "$DEFAULT_HARNESS" =~ ^[a-z0-9-]+$ ]] || fail "default-harness-config is invalid"
readonly AR_DIGEST_RE='^[a-z0-9-]+-docker\.pkg\.dev/[a-z0-9-]+/[a-z0-9-]+/[a-z0-9-]+@sha256:[0-9a-f]{64}$'
[[ -z "$HARNESS_IMAGE" || "$HARNESS_IMAGE" =~ $AR_DIGEST_RE ]] || fail "harness-image must be an Artifact Registry digest reference"
[[ -z "$HARNESS_LOCAL" || "$HARNESS_LOCAL" =~ ^[a-z0-9-]+$ ]] || fail "harness-local-image is invalid"
[[ -z "$SHELL_IMAGE" || "$SHELL_IMAGE" =~ $AR_DIGEST_RE ]] || fail "shell-image must be an Artifact Registry digest reference"
[[ -z "$SHELL_LOCAL" || "$SHELL_LOCAL" =~ ^[a-z0-9-]+$ ]] || fail "shell-local-image is invalid"
[[ "$AGENT_TELEMETRY" =~ ^(cloud|off)$ ]] || fail "agent-telemetry must be cloud or off"
[[ -z "$PUBLIC_URL" || "$PUBLIC_URL" =~ ^https://[A-Za-z0-9._:/-]+$ ]] || fail "public-url must be an https:// URL"
[[ -z "$TRANSPORT_AUDIENCE" || "$TRANSPORT_AUDIENCE" =~ ^[A-Za-z0-9._-]+$ ]] || fail "transport-oidc-audience is invalid"
[[ -z "$TRANSPORT_SA" || "$TRANSPORT_SA" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$ ]] || fail "transport-sa-email is invalid"
[[ -z "$INTERNAL_TLS_SECRET" || "$INTERNAL_TLS_SECRET" =~ ^projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/secrets/[A-Za-z0-9_-]+$ ]] || fail "internal-tls-secret is invalid"
[[ -z "$INTERNAL_TLS_HOSTNAME" || "$INTERNAL_TLS_HOSTNAME" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]] || fail "internal-tls-hostname is invalid"
IFS=',' read -r -a PROXIES <<< "$TRUSTED_PROXIES"
for proxy_cidr in "${PROXIES[@]}"; do
  [[ "$proxy_cidr" =~ ^[0-9a-fA-F:.]+(/[0-9]{1,3})?$ ]] || fail "trusted-proxies has an invalid entry"
done
IFS=',' read -r -a ADMINS <<< "$ADMIN_EMAILS"
for admin in "${ADMINS[@]}"; do
  [[ "$admin" =~ ^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+$ ]] || fail "admin-emails has an invalid entry"
done

install -d -m 0700 "$STATE_DIR"
RESTART=false

# changed NAME CONTENT: true (and records the hash) when CONTENT differs from the last converge.
changed() {
  local new old
  new="$(printf '%s' "$2" | sha256sum | cut -d' ' -f1)"
  old="$(cat "$STATE_DIR/$1.sha256" 2>/dev/null || true)"
  [[ "$new" == "$old" ]] && return 1
  printf '%s\n' "$new" > "$STATE_DIR/$1.sha256"
  return 0
}

# --- 1. Data disk: hub state (hub.db, workspaces, secrets) lives on its own persistent disk -------
if [[ -e "$DATA_DEV" ]]; then
  if ! blkid -o value -s TYPE "$DATA_DEV" >/dev/null 2>&1; then
    log "formatting the data disk"
    mkfs.ext4 -q -m 0 -L scion-data "$DATA_DEV"
    udevadm settle
  fi
  install -d -m 0750 "$SCION_HOME"
  grep -q '^LABEL=scion-data ' /etc/fstab || echo "LABEL=scion-data ${SCION_HOME} ext4 defaults,nofail,discard 0 2" >> /etc/fstab
  mountpoint -q "$SCION_HOME" || mount "$SCION_HOME"
fi

# --- 2. Packages: Docker CE (as the upstream cloud-init.yaml) and sqlite3 -------------------------
if ! command -v docker >/dev/null 2>&1 || ! command -v sqlite3 >/dev/null 2>&1; then
  log "installing Docker and sqlite3"
  export DEBIAN_FRONTEND=noninteractive
  install -d -m 0755 /etc/apt/keyrings
  if [[ ! -s /etc/apt/keyrings/docker.gpg ]]; then
    curl -fsSL --retry 5 https://download.docker.com/linux/ubuntu/gpg | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  fi
  # shellcheck disable=SC1091
  codename="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu ${codename} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q ca-certificates curl sqlite3 docker-ce docker-ce-cli containerd.io
fi
systemctl enable --now docker >/dev/null

# --- 3. The scion service user (fixed uid: the data disk outlives the boot disk) ----------------
if ! id scion >/dev/null 2>&1; then
  groupadd -g "$SCION_UID" scion
  useradd -u "$SCION_UID" -g scion -M -d "$SCION_HOME" -s /bin/bash scion
fi
usermod -aG docker scion
chown scion:scion "$SCION_HOME"
chmod 0750 "$SCION_HOME"
install -d -o scion -g scion -m 0700 "$SCION_HOME/.scion"
install -d -o scion -g scion -m 0755 "$SCION_HOME/.scion/plugins" "$SCION_HOME/.scion/plugins/broker" "$SCION_HOME/.scion/workspace-storage"
if id -nG scion | tr ' ' '\n' | grep -qx google-sudoers; then
  log "WARNING: scion is in google-sudoers (someone logged in as 'scion'); removing it"
  gpasswd -d scion google-sudoers || true
fi

# --- 4. Scion release, verified against the release's SHA256SUMS (and the pinned hash) -----------
arch="$(dpkg --print-architecture)"
asset="scion-linux-${arch}.tar.gz"
current="$(readlink "$INSTALL_ROOT/current" 2>/dev/null || true)"
if [[ "$current" != "releases/${SCION_VERSION}" || ! -x "$INSTALL_ROOT/releases/${SCION_VERSION}/scion" ]]; then
  log "installing scion ${SCION_VERSION} (${asset})"
  work="$(mktemp -d /tmp/scion-release.XXXXXX)"
  trap 'rm -rf "$work"' EXIT
  base="https://github.com/GoogleCloudPlatform/scion/releases/download/${SCION_VERSION}"
  curl -fsSL --retry 5 -o "$work/$asset" "$base/$asset"
  curl -fsSL --retry 5 -o "$work/SHA256SUMS" "$base/SHA256SUMS"
  asset_re="${asset//./\\.}"
  lines="$(grep -E "^[0-9a-f]{64} [ *]${asset_re}\$" "$work/SHA256SUMS" || true)"
  [[ -n "$lines" ]] || fail "no SHA256SUMS entry for ${asset} in ${SCION_VERSION}"
  [[ "$(printf '%s\n' "$lines" | wc -l)" == 1 ]] || fail "several SHA256SUMS entries for ${asset}"
  sum="${lines%% *}"
  [[ "$sum" != "$EMPTY_SHA256" ]] || fail "the SHA256SUMS entry for ${asset} is the empty-file hash"
  if [[ -n "$SCION_SHA256" && "$sum" != "$SCION_SHA256" ]]; then
    fail "SHA256SUMS lists ${sum} for ${asset}, but Terraform pins ${SCION_SHA256}"
  fi
  (cd "$work" && printf '%s\n' "$lines" | sha256sum -c -)
  tar -xzf "$work/$asset" -C "$work"
  [[ -f "$work/scion" ]] || fail "${asset} has no scion binary"
  install -d -o scion -g scion -m 0755 "$INSTALL_ROOT" "$INSTALL_ROOT/releases" "$INSTALL_ROOT/snapshots" \
    "$INSTALL_ROOT/releases/${SCION_VERSION}"
  install -o scion -g scion -m 0755 "$work/scion" "$INSTALL_ROOT/releases/${SCION_VERSION}/scion"
  if [[ -n "$current" && "$current" != "releases/${SCION_VERSION}" ]]; then
    ln -sfn "$current" "$INSTALL_ROOT/previous.new"
    mv -Tf "$INSTALL_ROOT/previous.new" "$INSTALL_ROOT/previous"
  fi
  ln -sfn "releases/${SCION_VERSION}" "$INSTALL_ROOT/current.new"
  mv -Tf "$INSTALL_ROOT/current.new" "$INSTALL_ROOT/current"
  chown -h scion:scion "$INSTALL_ROOT/current"
  ln -sfn "$INSTALL_ROOT/current/scion" /usr/local/bin/scion
  rm -rf "$work"
  trap - EXIT
  RESTART=true
fi

# --- 5. hub.env: the session secret is generated once, on the VM (never in Terraform state) -------
hub_env="$SCION_HOME/.scion/hub.env"
secret_line="$(grep -E '^SCION_SERVER_SESSION_SECRET=.+' "$hub_env" 2>/dev/null | head -n1 || true)"
if [[ -z "$secret_line" ]]; then
  secret_line="SCION_SERVER_SESSION_SECRET=$(openssl rand -base64 32)"
fi
managed_env="SCION_GCP_PROJECT_ID=${FACTORY_PROJECT}
GOOGLE_CLOUD_PROJECT=${FACTORY_PROJECT}"
if changed hub-env "$managed_env" || [[ ! -s "$hub_env" ]]; then
  log "writing hub.env"
  # Keeps the secret and any line an operator added; replaces the managed keys.
  others="$(grep -vE '^(SCION_SERVER_SESSION_SECRET|SCION_GCP_PROJECT_ID|GOOGLE_CLOUD_PROJECT)=|^# Scion Hub environment|^[[:space:]]*$' "$hub_env" 2>/dev/null || true)"
  runuser -u scion -- sh -c 'umask 077 && cat > "$1.new" && mv -f "$1.new" "$1"' _ "$hub_env" <<EOF
# Scion Hub environment. Managed keys are rewritten by the Esmeralda converge script.
${secret_line}
${managed_env}
${others}
EOF
  RESTART=true
fi

# --- 6. settings.yaml (proxy auth behind the Cloud Run IAP proxy) --------------------------------
# Rewritten only when what Terraform renders changes, so edits made from the hub's admin page stay
# until the next Terraform change of these inputs.
admins_yaml=""
for admin in "${ADMINS[@]}"; do
  admins_yaml+="      - \"${admin}\""$'\n'
done
trusted_proxies_yaml=""
if [[ -n "${TRUSTED_PROXIES:-}" ]]; then
  IFS=',' read -r -a _proxies <<< "${TRUSTED_PROXIES}"
  for _p in "${_proxies[@]}"; do
    [[ -n "$_p" ]] && trusted_proxies_yaml+="    - \"${_p}\""$'\n'
  done
fi
public_url_yaml=""
if [[ -n "${PUBLIC_URL:-}" ]]; then
  public_url_yaml="    public_url: \"${PUBLIC_URL}\""$'\n'
fi
agent_endpoint_yaml=""
broker_yaml=""
transport_yaml=""
if [[ -n "${INTERNAL_TLS_SECRET:-}" && -n "${INTERNAL_TLS_HOSTNAME:-}" ]]; then
  agent_endpoint_yaml="    agent_endpoint: \"https://${INTERNAL_TLS_HOSTNAME}:8443\""$'\n'
  broker_yaml="  broker:
    container_hub_endpoint: \"http://host.docker.internal:8080\"
"
elif [[ -n "${TRANSPORT_AUDIENCE:-}" && -n "${TRANSPORT_SA:-}" ]]; then
  transport_yaml="    transport:
      mode: iap
      oidc_audience: \"${TRANSPORT_AUDIENCE}\"
      platform_auth_sa: \"${TRANSPORT_SA}\"
"
fi
# Telemetry defaults for every agent of the hub (projects keep "Use hub default"): sciontool in each
# container exports to Cloud Logging, Monitoring and Trace in the factory project with the agent's
# own service account (layer 3 grants the writer roles), and the gemini-cli provisioner points the
# harness's native OTel at sciontool's local collector. cloud_logging sends the hub's own logs to
# Cloud Logging. The hub UI reads both back with the hub's account (layer 3 grants the viewers).
# Prompts are never exported (the provisioner sets logPrompts false; the event is filtered too).
# agent-telemetry=off writes no telemetry block (Scion's defaults: no cloud export).
telemetry_yaml=""
if [[ "$AGENT_TELEMETRY" == "cloud" ]]; then
  telemetry_yaml="telemetry:
  enabled: true
  cloud:
    enabled: true
    provider: gcp
    gcp_project_id: \"${FACTORY_PROJECT}\"
    cloud_logging: true
  filter:
    events:
      exclude:
        - \"agent.user.prompt\"
"
fi
settings="# Managed by Esmeralda (layer 5 factories/scion-hub). Rewritten when its Terraform inputs change.
schema_version: \"1\"
default_harness_config: ${DEFAULT_HARNESS}
image_registry: \"localhost/scion\"
# Fail closed: agents get no GCP identity unless their project assigns a factory role service
# account (assign mode; the hub holds roles/iam.serviceAccountTokenCreator on each).
default_gcp_identity_mode: ${IDENTITY_MODE}
${telemetry_yaml}server:
${trusted_proxies_yaml:+  trusted_proxies:
${trusted_proxies_yaml}}  hub:
    hub_name: \"${HUB_NAME}\"
${public_url_yaml}${agent_endpoint_yaml}${admins_yaml:+    admin_emails:
${admins_yaml}}${broker_yaml}  maintenance:
    deployment_tier: \"binary\"
    release_channel: \"\"
    update_policy: \"${UPDATE_POLICY}\"
    install_root: \"${INSTALL_ROOT}\"
  storage:
    local_path: ${SCION_HOME}/.scion/workspace-storage
  secrets:
    backend: local
  auth:
    mode: proxy
    proxy:
      provider: iap
      iap:
        audience: \"${IAP_AUDIENCE}\"
${transport_yaml}"
settings_file="$SCION_HOME/.scion/settings.yaml"
if changed settings "$settings" || [[ ! -s "$settings_file" ]]; then
  log "writing settings.yaml"
  printf '%s' "$settings" | runuser -u scion -- sh -c 'umask 077 && cat > "$1.new" && mv -f "$1.new" "$1"' _ "$settings_file"
  RESTART=true
fi

# --- 7. systemd unit (upstream config-templates/scion-hub.service; no self-update rollback guard:
#        update_policy is disabled and Terraform owns the release) -----------------------------
unit="[Unit]
Description=Scion Hub (Esmeralda agent factory)
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service
RequiresMountsFor=${SCION_HOME}

[Service]
Type=simple
User=scion
Group=scion
WorkingDirectory=${SCION_HOME}
EnvironmentFile=${SCION_HOME}/.scion/hub.env
ExecStart=${INSTALL_ROOT}/current/scion server start --foreground --hosted --enable-hub --enable-web --web-port 8080 --enable-runtime-broker
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"
if [[ "$(cat /etc/systemd/system/scion-hub.service 2>/dev/null || true)" != "${unit%$'\n'}" ]]; then
  log "installing scion-hub.service"
  printf '%s' "$unit" > /etc/systemd/system/scion-hub.service
  systemctl daemon-reload
  RESTART=true
fi
systemctl enable scion-hub.service >/dev/null 2>&1
if [[ "$RESTART" == "true" ]] || ! systemctl is-active --quiet scion-hub.service; then
  log "restarting scion-hub.service"
  systemctl restart scion-hub.service
fi

# --- 8. Health -----------------------------------------------------------------------------------
health=""
for _ in $(seq 1 60); do
  if health="$(curl -fsS --max-time 5 http://127.0.0.1:8080/healthz)"; then
    break
  fi
  health=""
  sleep 5
done
[[ -n "$health" ]] || fail "the hub did not become healthy on :8080 (journalctl -u scion-hub.service)"
log "hub healthy"

# --- 8b. Internal VPC TLS terminator (:8443 -> 127.0.0.1:8080) for in-cluster GKE brokers/agents -
# Certificate and private key are issued in Layer 3 (signed by Esmeralda's internal Root CA) and
# fetched at runtime from Secret Manager so key material never sits in GCE instance metadata.
converge_internal_tls() {
  local nginx_reload=false tls_tmp sm_token nginx_conf crt_dest key_dest
  crt_dest="/etc/nginx/ssl/scion-hub.crt"
  key_dest="/etc/nginx/ssl/scion-hub.key"

  if ! command -v nginx >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
    log "installing nginx-light for internal VPC TLS (:8443)"
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q nginx-light python3
  fi

  tls_tmp="$(mktemp -d /tmp/scion-internal-tls.XXXXXX)"
  chmod 0700 "$tls_tmp"

  sm_token="$(curl -fsS -H 'Metadata-Flavor: Google' "${MD}/instance/service-accounts/default/token" \
    | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
  [[ -n "$sm_token" ]] || { rm -rf "$tls_tmp"; fail "no access token from metadata server for internal TLS secret"; }

  curl -fsS --retry 3 \
    -H "Authorization: Bearer ${sm_token}" \
    "https://secretmanager.googleapis.com/v1/${INTERNAL_TLS_SECRET}/versions/latest:access" \
    -o "$tls_tmp/secret.json" || { rm -rf "$tls_tmp"; fail "failed to fetch internal TLS secret ${INTERNAL_TLS_SECRET}"; }

  python3 - "$tls_tmp/secret.json" "$tls_tmp/scion-hub.crt" "$tls_tmp/scion-hub.key" <<'PY'
import base64, json, os, sys
resp = json.load(open(sys.argv[1], "r", encoding="utf-8"))
payload = json.loads(base64.b64decode(resp["payload"]["data"]).decode("utf-8"))
cert_pem = payload["cert_pem"].strip() + "\n"
key_pem = payload["key_pem"].strip() + "\n"
with open(sys.argv[2], "w", encoding="utf-8") as f:
    f.write(cert_pem)
os.chmod(sys.argv[2], 0o644)
fd = os.open(sys.argv[3], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.write(key_pem)
PY

  install -d -m 0700 -o root -g root /etc/nginx/ssl
  if ! cmp -s "$tls_tmp/scion-hub.crt" "$crt_dest" 2>/dev/null; then
    install -o root -g root -m 0644 "$tls_tmp/scion-hub.crt" "$crt_dest"
    nginx_reload=true
  fi
  if ! cmp -s "$tls_tmp/scion-hub.key" "$key_dest" 2>/dev/null; then
    install -o root -g root -m 0600 "$tls_tmp/scion-hub.key" "$key_dest"
    nginx_reload=true
  fi

  nginx_conf="# Managed by Esmeralda (layer 5 factories/scion-hub). Do not edit by hand.
map \$http_upgrade \$scion_connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 8443 ssl;
    server_name ${INTERNAL_TLS_HOSTNAME};

    ssl_certificate     ${crt_dest};
    ssl_certificate_key ${key_dest};
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_session_timeout 10m;
    ssl_session_cache   shared:SCION_TLS:10m;

    client_max_body_size 0;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection \$scion_connection_upgrade;
        proxy_set_header Host \$http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Real-IP \$remote_addr;
        # Defense-in-depth: strip any IAP assertion header on the internal VPC TLS listener.
        proxy_set_header X-Goog-IAP-JWT-Assertion \"\";
        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
        proxy_buffering off;
    }
}
"
  local conf_avail="/etc/nginx/sites-available/scion-hub-internal-tls.conf"
  local conf_enabled="/etc/nginx/sites-enabled/scion-hub-internal-tls.conf"
  if [[ "$(cat "$conf_avail" 2>/dev/null || true)" != "${nginx_conf%$'\n'}" ]]; then
    log "writing ${conf_avail}"
    printf '%s' "$nginx_conf" > "$conf_avail"
    nginx_reload=true
  fi
  if [[ -e /etc/nginx/sites-enabled/default ]]; then
    rm -f /etc/nginx/sites-enabled/default
    nginx_reload=true
  fi
  if [[ ! -L "$conf_enabled" ]]; then
    ln -sfn "$conf_avail" "$conf_enabled"
    nginx_reload=true
  fi

  nginx -t >/dev/null || { rm -rf "$tls_tmp"; fail "nginx config test failed for internal TLS"; }
  systemctl enable nginx.service >/dev/null 2>&1
  if ! systemctl is-active --quiet nginx.service; then
    log "starting nginx.service"
    systemctl start nginx.service
  elif [[ "$nginx_reload" == "true" ]]; then
    log "reloading nginx.service"
    systemctl reload nginx.service
  fi

  local cacert_verify="$crt_dest"
  if [[ -n "$CA_PEM" ]]; then
    printf '%s\n' "$CA_PEM" > "$tls_tmp/internal-ca.pem"
    cacert_verify="$tls_tmp/internal-ca.pem"
  fi
  if ! curl -fsS --max-time 5 --cacert "$cacert_verify" \
    --resolve "${INTERNAL_TLS_HOSTNAME}:8443:127.0.0.1" \
    "https://${INTERNAL_TLS_HOSTNAME}:8443/healthz" >/dev/null; then
    rm -rf "$tls_tmp"
    fail "internal TLS proxy on https://${INTERNAL_TLS_HOSTNAME}:8443/healthz failed health check"
  fi
  rm -rf "$tls_tmp"
  log "internal TLS healthy on https://${INTERNAL_TLS_HOSTNAME}:8443"
}

if [[ -n "$INTERNAL_TLS_SECRET" && -n "$INTERNAL_TLS_HOSTNAME" ]]; then
  converge_internal_tls
fi

# --- 9. Hub-scoped agent env vars (seeded once, never overwrites an admin's edit) -----------------
# Agents reach models through the llm-gateway, which only allows its model projects, so
# GOOGLE_CLOUD_PROJECT is one of them (not the factory project).
hub_id="$(printf '%s' "$health" | sed -n 's/.*"hub_id":"\([A-Za-z0-9._-]*\)".*/\1/p')"
if [[ -n "$hub_id" ]]; then
  sql_uuid="lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4' || substr(lower(hex(randomblob(2))), 2) || '-' || substr('89ab', 1 + (abs(random()) % 4), 1) || substr(lower(hex(randomblob(2))), 2) || '-' || lower(hex(randomblob(6)))"
  sql_now="strftime('%Y-%m-%d %H:%M:%f +0000 UTC', 'now')"
  if ! runuser -u scion -- sqlite3 "$SCION_HOME/.scion/hub.db" <<SQL
.timeout 5000
.bail on
INSERT INTO env_vars (id, key, value, scope, scope_id, description, sensitive, injection_mode, secret, allow_progeny, created, updated)
VALUES
  (${sql_uuid}, 'GOOGLE_CLOUD_PROJECT', '${MODEL_PROJECT}', 'hub', '${hub_id}', 'Set by Esmeralda (llm-gateway model project)', 0, 'always', 0, 0, ${sql_now}, ${sql_now}),
  (${sql_uuid}, 'GOOGLE_CLOUD_LOCATION', '${MODEL_LOCATION}', 'hub', '${hub_id}', 'Set by Esmeralda', 0, 'always', 0, 0, ${sql_now}, ${sql_now})
ON CONFLICT(key, scope, scope_id) DO NOTHING;
SQL
  then
    log "WARNING: could not seed the hub env vars (set GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION in the hub UI)"
  fi
else
  log "WARNING: no hub_id in /healthz; hub env vars not seeded"
fi

# --- 10. Harness and shell images: pulled by digest, plus the internal CA in a local layer ---------
# The built-in harness-configs resolve their images against image_registry localhost/scion, so the
# digest-pinned Artifact Registry images are re-tagged there: the harness as the gemini-cli
# harness-config's image, the shell image as scion-base (the stock `shell` harness-config's image,
# used by the approvers' execution containers). Certificates never live in images built by CI: the
# CA (a layer-3 output) is added here, at deploy time.
# local_image DIGEST_REF LOCAL_NAME
local_image() {
  local image="$1" name="$2" ca_sum want have registry token ctx short
  ca_sum="$(printf '%s' "$CA_PEM" | sha256sum | cut -d' ' -f1)"
  want="${image} ca:${ca_sum}"
  have="$(docker image inspect -f '{{ index .Config.Labels "dev.esmeralda.source" }}' "localhost/scion/${name}:latest" 2>/dev/null || true)"
  [[ "$have" == "$want" ]] && return 0
  log "pulling ${image}"
  registry="${image%%/*}"
  token="$(curl -fsS -H 'Metadata-Flavor: Google' "${MD}/instance/service-accounts/default/token" \
    | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
  [[ -n "$token" ]] || fail "no access token from the metadata server"
  printf '%s' "$token" | docker login -u oauth2accesstoken --password-stdin "https://${registry}" >/dev/null
  docker pull -q "$image"
  docker logout "https://${registry}" >/dev/null || true
  ctx="$(mktemp -d /tmp/image-ctx.XXXXXX)"
  printf '%s\n' "$CA_PEM" > "$ctx/internal-ca.pem"
  chmod 0644 "$ctx/internal-ca.pem"
  cat > "$ctx/Dockerfile" <<EOF
FROM ${image}
COPY internal-ca.pem /etc/esmeralda/internal-ca.pem
LABEL dev.esmeralda.source="${want}"
EOF
  short="${image##*sha256:}"
  # :latest is what the harness-config names; the hosted broker has also been seen launching the
  # release-versioned tag (localhost/scion/<image>:<scion version>), so both point at this image.
  DOCKER_BUILDKIT=0 docker build -q -t "localhost/scion/${name}:latest" \
    -t "localhost/scion/${name}:${SCION_VERSION}" \
    -t "localhost/scion/${name}:${short:0:12}" "$ctx" >/dev/null
  rm -rf "$ctx"
  log "localhost/scion/${name}:latest <- ${image}"
}
if [[ -n "$HARNESS_IMAGE" && -n "$HARNESS_LOCAL" ]]; then
  local_image "$HARNESS_IMAGE" "$HARNESS_LOCAL"
fi
if [[ -n "$SHELL_IMAGE" && -n "$SHELL_LOCAL" ]]; then
  local_image "$SHELL_IMAGE" "$SHELL_LOCAL"
fi

# --- 11. Converge timer ---------------------------------------------------------------------------
timer_unit="[Unit]
Description=Re-run the Esmeralda hub converge script (metadata changes reach the VM without a reboot)

[Timer]
OnBootSec=10min
OnUnitActiveSec=10min

[Install]
WantedBy=timers.target
"
service_unit="[Unit]
Description=Esmeralda hub converge (GCE startup script)
After=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/bin/google_metadata_script_runner startup
"
if [[ "$(cat /etc/systemd/system/esmeralda-hub-converge.timer 2>/dev/null || true)" != "${timer_unit%$'\n'}" ||
      "$(cat /etc/systemd/system/esmeralda-hub-converge.service 2>/dev/null || true)" != "${service_unit%$'\n'}" ]]; then
  printf '%s' "$timer_unit" > /etc/systemd/system/esmeralda-hub-converge.timer
  printf '%s' "$service_unit" > /etc/systemd/system/esmeralda-hub-converge.service
  systemctl daemon-reload
fi
systemctl enable --now esmeralda-hub-converge.timer >/dev/null 2>&1
log "converged (scion ${SCION_VERSION}, hub ${HUB_NAME})"
