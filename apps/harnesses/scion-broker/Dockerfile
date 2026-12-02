# Minimal non-root runtime image for the in-cluster Scion Kubernetes runtime broker.
#
# Installs the pinned Scion release binary (`scion-linux-amd64.tar.gz`), verified against BOTH
# the release's published SHA256SUMS and the pinned SCION_SHA256 build arg. Runs as uid/gid 1000
# (`scion`) with HOME=/home/scion and zero baked-in credentials or kubeconfig (uses in-cluster
# ServiceAccount credentials and GKE Workload Identity for outbound Hub IAP OIDC tokens).
#
# Built by `uv run --frozen esmeralda build scion-broker` (.cloudbuild/scion-broker.yaml) and
# deployed by immutable `@sha256:` digest in infrastructure/modules/5-workloads/factories/scion-gke.

FROM debian:bookworm-slim

ARG SCION_VERSION=v0.4.0-preview.5
ARG SCION_SHA256=156b3fe2c4c60f7d8d9e0489c80e6ada441029d31e6566157611f7c04e0984a6

SHELL ["/bin/bash", "-euo", "pipefail", "-c"]

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && arch="$(dpkg --print-architecture)" \
    && [[ "$arch" == "amd64" ]] || { echo "only linux/amd64 checksums are pinned (got $arch)" >&2; exit 1; } \
    && work="$(mktemp -d)" \
    && cd "$work" \
    && base="https://github.com/GoogleCloudPlatform/scion/releases/download/${SCION_VERSION}" \
    && curl -fsSL --retry 5 -o SHA256SUMS "${base}/SHA256SUMS" \
    && curl -fsSL --retry 5 -o scion-linux-amd64.tar.gz "${base}/scion-linux-amd64.tar.gz" \
    && grep '  scion-linux-amd64\.tar\.gz$' SHA256SUMS | sha256sum -c - \
    && echo "${SCION_SHA256}  scion-linux-amd64.tar.gz" | sha256sum -c - \
    && tar -xzf scion-linux-amd64.tar.gz \
    && scion_bin="$(find "$work" -maxdepth 3 -type f -name scion | head -n 1)" \
    && [[ -n "$scion_bin" ]] || { echo "scion binary not found in release archive" >&2; exit 1; } \
    && install -o root -g root -m 0755 "$scion_bin" /usr/local/bin/scion \
    && cd / \
    && rm -rf "$work" \
    && apt-get purge -y --auto-remove curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -u 1000 -m -d /home/scion scion \
    && mkdir -p /home/scion/.scion \
    && chown -R 1000:1000 /home/scion \
    && /usr/local/bin/scion version \
    && for f in /root/.config/gh/hosts.yml /home/scion/.config/gh/hosts.yml \
                /root/.config/gcloud/application_default_credentials.json \
                /home/scion/.config/gcloud/application_default_credentials.json; do \
         [[ ! -e "$f" ]] || { echo "credential file $f in the image" >&2; exit 1; }; \
       done

ENV HOME=/home/scion
USER 1000:1000
WORKDIR /home/scion

LABEL org.opencontainers.image.version="${SCION_VERSION}" \
      dev.esmeralda.scion-version="${SCION_VERSION}"

EXPOSE 9800

ENTRYPOINT ["/usr/local/bin/scion"]
