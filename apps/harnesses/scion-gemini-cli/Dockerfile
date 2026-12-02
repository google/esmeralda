# Esmeralda images for the agent factory (Scion), built on the pinned Scion release's image chain.
#
# Three stages, two images:
#   toolchain  the Esmeralda developer toolchain on top of any Scion image (BASE_IMAGE): uv, Terraform,
#              Terragrunt and a checksum-verified gh, at the versions pinned below.
#   shell      toolchain on Scion's scion-base: the image of the built-in `shell` harness (the
#              approvers' execution containers run `uv run --frozen esmeralda plan|apply|verify` in it).
#              Built with `--target shell` and pushed as scion-base.
#   harness    (default target) toolchain on Scion's gemini-cli image, plus the localhost auth-swap
#              proxy (llm_gateway_proxy.py) started by entrypoint-wrapper.sh, so `sciontool init --`
#              stays PID 1. Pushed as scion-gemini-cli.
#
# No credential is ever baked in:
#   - certificates: the hub VM adds the internal CA in a local layer at deploy time;
#   - GitHub: `gh` authenticates at runtime only. Scion's GitHub App injects a short-lived
#     installation token (GITHUB_TOKEN, refreshed by sciontool into SCION_GITHUB_TOKEN_PATH), and
#     scion-base's /usr/bin/gh wrapper (`sciontool gh-wrapper`) hands the current token to the real
#     binary, /usr/bin/gh.real, which this file replaces with a pinned, checksum-verified release.
#     Never set GH_TOKEN in the image or the harness env: the wrapper treats a caller's GH_TOKEN as
#     an override and would stop refreshing the App token. `git push` gets the same refreshed token
#     from `sciontool credential-helper`, which entrypoint-wrapper.sh configures for github.com.
#   - Google Cloud: agents get their identity from the hub (assign mode); the shell image's human
#     user logs in with `gcloud auth application-default login` inside the running container.

ARG BASE_IMAGE=localhost/scion/scion-gemini-cli:latest

FROM ${BASE_IMAGE} AS toolchain

USER root

# Pinned tool versions and the SHA-256 of each linux/amd64 release asset (from the project's own
# published checksums). The build fails on any mismatch. Bump a version and its hash together.
#   Terraform >= 1.12.2 is required (cloud-foundation-fabric net-swp in layer 2); this is the version
#   the dev and prd applies use. Terragrunt runs the `esmeralda plan|apply` wrappers.
ARG UV_VERSION=0.9.30
ARG UV_SHA256=8b3762374972daa7a74bbc6896cc73229ca69a07403dd9f9ea3805a51ffd7582
ARG TERRAFORM_VERSION=1.14.8
ARG TERRAFORM_SHA256=56a5d12f47cbc1c6bedb8f5426ae7d5df984d1929572c24b56f4c82e9f9bf709
ARG TERRAGRUNT_VERSION=1.0.8
ARG TERRAGRUNT_SHA256=1ef75087d0a5db968a5e1801f40a7bf5ebdc145ad89ae72c584201fa301d15f4
ARG GH_VERSION=2.100.0
ARG GH_SHA256=e4d4bb4498e8d007abe545b6568926793ace1b6447da598294a610018cb164be

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

# gh: scion-base moved the real binary to <path>.real and put the sciontool gh-wrapper at <path>;
# only <path>.real is replaced, so the wrapper keeps injecting the refreshed GitHub App token.
# The final checks fail the build on a wrong version or on any credential file in the image.
RUN arch="$(dpkg --print-architecture)"; \
    [[ "$arch" == "amd64" ]] || { echo "only linux/amd64 checksums are pinned (got $arch)" >&2; exit 1; }; \
    work="$(mktemp -d)"; cd "$work"; \
    fetch() { curl -fsSL --retry 5 -o "$1" "$2"; echo "$3  $1" | sha256sum -c -; }; \
    fetch uv.tar.gz "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz" "${UV_SHA256}"; \
    tar -xzf uv.tar.gz; \
    install -o root -g root -m 0755 uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx /usr/local/bin/; \
    fetch terraform.zip "https://releases.hashicorp.com/terraform/${TERRAFORM_VERSION}/terraform_${TERRAFORM_VERSION}_linux_amd64.zip" "${TERRAFORM_SHA256}"; \
    unzip -q terraform.zip terraform; \
    install -o root -g root -m 0755 terraform /usr/local/bin/terraform; \
    fetch terragrunt "https://github.com/gruntwork-io/terragrunt/releases/download/v${TERRAGRUNT_VERSION}/terragrunt_linux_amd64" "${TERRAGRUNT_SHA256}"; \
    install -o root -g root -m 0755 terragrunt /usr/local/bin/terragrunt; \
    fetch gh.tar.gz "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" "${GH_SHA256}"; \
    tar -xzf gh.tar.gz; \
    gh_real="$(command -v gh).real"; \
    [[ -x "$gh_real" ]] || { echo "no ${gh_real}: the base image is not a scion-base image" >&2; exit 1; }; \
    grep -q 'sciontool gh-wrapper' "$(command -v gh)" || { echo "$(command -v gh) is not the sciontool gh-wrapper" >&2; exit 1; }; \
    install -o root -g root -m 0755 "gh_${GH_VERSION}_linux_amd64/bin/gh" "$gh_real"; \
    cd /; rm -rf "$work"; \
    expect() { [[ "$2" == *"$3"* ]] || { echo "$1 reports '$2', expected $3" >&2; exit 1; }; }; \
    expect uv "$(uv --version)" "uv ${UV_VERSION}"; \
    expect terraform "$(terraform version -json)" "\"terraform_version\": \"${TERRAFORM_VERSION}\""; \
    expect terragrunt "$(terragrunt --version)" "v${TERRAGRUNT_VERSION}"; \
    expect gh "$("$gh_real" --version)" "gh version ${GH_VERSION} "; \
    for f in /root/.config/gh/hosts.yml /home/scion/.config/gh/hosts.yml \
             /root/.config/gcloud/application_default_credentials.json \
             /home/scion/.config/gcloud/application_default_credentials.json; do \
      [[ ! -e "$f" ]] || { echo "credential file $f in the image" >&2; exit 1; }; \
    done

# The repository's workflow: uv never re-locks (UV_FROZEN), Terraform and the providers come from
# the pinned binaries and infrastructure/.terraform.lock.hcl.
ENV UV_FROZEN=1 \
    CHECKPOINT_DISABLE=1

LABEL dev.esmeralda.toolchain="uv=${UV_VERSION} terraform=${TERRAFORM_VERSION} terragrunt=${TERRAGRUNT_VERSION} gh=${GH_VERSION}"

# --- shell: Scion's scion-base + the toolchain (the built-in `shell` harness) ---------------------
FROM toolchain AS shell

ENTRYPOINT ["sciontool", "init", "--"]
CMD ["bash"]

# --- harness (default): Scion's gemini-cli + the toolchain + the llm-gateway auth-swap proxy -------
FROM toolchain AS harness

RUN mkdir -p /etc/esmeralda

COPY llm_gateway_proxy.py /usr/local/bin/llm_gateway_proxy.py
COPY entrypoint-wrapper.sh /usr/local/bin/entrypoint-wrapper.sh

RUN chmod 0755 /usr/local/bin/llm_gateway_proxy.py /usr/local/bin/entrypoint-wrapper.sh

# git push auth: entrypoint-wrapper.sh hands git Scion's `sciontool credential-helper` for
# github.com through GIT_CONFIG_PARAMETERS, the one place gemini-cli's shell-command overrides
# (GIT_CONFIG_NOSYSTEM=1 and an empty credential.helper appended to GIT_CONFIG_COUNT) don't wipe.
# Fail the build if this image's git can't read it back under those overrides.
RUN helper="$(ESMERALDA_DISABLE_LLM_PROXY=1 /usr/local/bin/entrypoint-wrapper.sh \
      env GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0= \
      git config --get-all credential.https://github.com.helper)"; \
    [[ "$helper" == '!sciontool credential-helper' ]] || { echo "git credential helper not set: '$helper'" >&2; exit 1; }

ENV ESMERALDA_PROXY_PORT=8787 \
    ESMERALDA_CA_CERT_PATH=/etc/esmeralda/internal-ca.pem \
    GOOGLE_GENAI_USE_VERTEXAI=true \
    GOOGLE_VERTEX_BASE_URL=http://127.0.0.1:8787

ENTRYPOINT ["sciontool", "init", "--", "/usr/local/bin/entrypoint-wrapper.sh"]
CMD ["gemini"]
