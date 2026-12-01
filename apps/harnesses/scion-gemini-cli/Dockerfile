# Scion Gemini CLI harness image configured for Esmeralda's LLM gateway.
#
# Preserves `sciontool init --` as PID 1 and runs `entrypoint-wrapper.sh` as its
# child so the localhost auth-swap proxy starts automatically before launching
# Gemini CLI (or tmux).
#
# Certificates are NEVER committed to the repository. Mount your internal CA
# bundle at runtime (e.g. `-v /path/to/ca.pem:/etc/esmeralda/internal-ca.pem:ro`)
# or bake it in a private build using a local build-context file.

ARG BASE_IMAGE=localhost/scion/scion-gemini-cli:latest
FROM ${BASE_IMAGE}

USER root

RUN mkdir -p /etc/esmeralda

COPY llm_gateway_proxy.py /usr/local/bin/llm_gateway_proxy.py
COPY entrypoint-wrapper.sh /usr/local/bin/entrypoint-wrapper.sh

RUN chmod 0755 /usr/local/bin/llm_gateway_proxy.py /usr/local/bin/entrypoint-wrapper.sh

ENV ESMERALDA_PROXY_PORT=8787 \
    ESMERALDA_CA_CERT_PATH=/etc/esmeralda/internal-ca.pem \
    GOOGLE_GENAI_USE_VERTEXAI=true \
    GOOGLE_VERTEX_BASE_URL=http://127.0.0.1:8787

ENTRYPOINT ["sciontool", "init", "--", "/usr/local/bin/entrypoint-wrapper.sh"]
CMD ["gemini"]
