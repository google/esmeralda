# Esmeralda's Antigravity CLI (agy) harness for the agent factory (Scion), governed like gemini-cli:
# every model call goes through the localhost auth-swap proxy (llm_gateway_proxy.py) to the
# llm-gateway, as the agent's own identity. No Google sign-in, no API key, no direct Vertex AI.
#
# How agy is kept on the gateway:
#   - agy runs in its Enterprise LLM Gateway mode (genai wire protocol), pointed at the proxy on
#     127.0.0.1:8787. /etc/antigravity/admin_settings.json (root-owned, read-only for the agent) pins
#     the gateway URL and the model list; it takes precedence over environment variables and user
#     settings, so the agent can't point agy anywhere else.
#   - /usr/local/bin/agy is a small wrapper (agy-gateway.sh) around the real binary: it drops every
#     other auth route from the environment (AGY_ADC_AUTH, AGY_TOKEN, API keys, ADC files, base URL
#     overrides) before exec. Scion's built-in antigravity provisioner selects its vertex-ai auth when
#     GOOGLE_CLOUD_PROJECT is set and exports AGY_ADC_AUTH=true, which would otherwise win over the
#     gateway (agy would then ask for a login).
#   - auto-update is off (the binary is pinned below and checked against its SHA-256).
#
# Base image: the Esmeralda shell image (Scion's scion-base + the pinned toolchain, the `shell`
# target of ../scion-gemini-cli/Dockerfile). Build context: apps/harnesses (this image reuses the
# proxy and the entrypoint wrapper of ../scion-gemini-cli, one copy of each). Built by
# .cloudbuild/scion-antigravity.yaml (`uv run --frozen esmeralda build scion-antigravity`).

ARG BASE_IMAGE=localhost/scion/scion-base:latest

FROM ${BASE_IMAGE}

USER root

# Pinned Antigravity CLI release (linux/amd64 archive from the public release bucket; the SHA-512 in
# the public release manifest matches the same archive). Bump AGY_VERSION, AGY_BUILD and AGY_SHA256
# together.
ARG AGY_VERSION=1.5.32
ARG AGY_BUILD=6473668667244544
ARG AGY_SHA256=e27ebe5049e0dd31d5d7340ac02375e15cacc892e879050343ad2446ffb35a5b

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

RUN arch="$(dpkg --print-architecture)"; \
    [[ "$arch" == "amd64" ]] || { echo "only the linux/amd64 checksum is pinned (got $arch)" >&2; exit 1; }; \
    work="$(mktemp -d)"; cd "$work"; \
    curl -fsSL --retry 5 -o agy.tar.gz \
      "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_VERSION}-${AGY_BUILD}/linux-x64/cli_linux_x64.tar.gz"; \
    echo "${AGY_SHA256}  agy.tar.gz" | sha256sum -c -; \
    tar -xzf agy.tar.gz antigravity; \
    install -d -o root -g root -m 0755 /usr/local/lib/antigravity; \
    install -o root -g root -m 0755 antigravity /usr/local/lib/antigravity/agy; \
    cd /; rm -rf "$work"; \
    version="$(AGY_CLI_DISABLE_AUTO_UPDATE=true /usr/local/lib/antigravity/agy --version)"; \
    [[ "$version" == "${AGY_VERSION}" ]] || { echo "agy reports '$version', expected ${AGY_VERSION}" >&2; exit 1; }; \
    mkdir -p /home/scion/.agents /etc/esmeralda; \
    chown -R scion:scion /home/scion/.agents

COPY scion-antigravity/agy-gateway.sh /usr/local/bin/agy
COPY scion-antigravity/admin_settings.json /etc/antigravity/admin_settings.json
COPY scion-gemini-cli/llm_gateway_proxy.py /usr/local/bin/llm_gateway_proxy.py
COPY scion-gemini-cli/entrypoint-wrapper.sh /usr/local/bin/entrypoint-wrapper.sh

# Root-owned and not writable by the agent user (uid scion): the wrapper, the policy file, the proxy.
RUN chown root:root /usr/local/bin/agy /etc/antigravity /etc/antigravity/admin_settings.json \
      /usr/local/bin/llm_gateway_proxy.py /usr/local/bin/entrypoint-wrapper.sh; \
    chmod 0755 /usr/local/bin/agy /etc/antigravity /usr/local/bin/llm_gateway_proxy.py /usr/local/bin/entrypoint-wrapper.sh; \
    chmod 0644 /etc/antigravity/admin_settings.json; \
    python3 -c 'import json; json.load(open("/etc/antigravity/admin_settings.json"))'; \
    for f in /root/.config/gh/hosts.yml /home/scion/.config/gh/hosts.yml \
             /root/.config/gcloud/application_default_credentials.json \
             /home/scion/.config/gcloud/application_default_credentials.json; do \
      [[ ! -e "$f" ]] || { echo "credential file $f in the image" >&2; exit 1; }; \
    done; \
    token="$(find /root /home/scion -name antigravity-oauth-token -print -quit 2>/dev/null)"; \
    [[ -z "$token" ]] || { echo "agy OAuth token $token in the image" >&2; exit 1; }

# Gateway mode (also pinned by admin_settings.json and agy-gateway.sh). The API key is a fixed,
# non-secret placeholder: the proxy drops it and sends the agent's ID token instead.
# GOOGLE_CLOUD_PROJECT / GOOGLE_CLOUD_LOCATION come from the Scion project env (the proxy fills
# them into the Vertex AI path); AGY_LLM_GATEWAY_MODELS also feeds the proxy's local model list.
ENV ESMERALDA_PROXY_PORT=8787 \
    ESMERALDA_CA_CERT_PATH=/etc/esmeralda/internal-ca.pem \
    AGY_LLM_GATEWAY_URL=http://127.0.0.1:8787 \
    AGY_LLM_GATEWAY_WIRE_PROTOCOL=genai \
    AGY_LLM_GATEWAY_API_KEY=esmeralda-local-proxy \
    AGY_LLM_GATEWAY_MODELS=gemini-4-neon,gemini-4-hydrogen \
    AGY_LLM_GATEWAY_TIER_PRO=gemini-4-neon \
    AGY_LLM_GATEWAY_TIER_FLASH=gemini-4-hydrogen \
    AGY_LLM_GATEWAY_TIER_FLASH_LITE=gemini-4-hydrogen \
    AGY_CLI_DISABLE_AUTO_UPDATE=true

LABEL dev.esmeralda.agy="${AGY_VERSION}"

ENTRYPOINT ["sciontool", "init", "--", "/usr/local/bin/entrypoint-wrapper.sh"]
CMD ["agy"]
