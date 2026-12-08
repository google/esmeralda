# Envoy Gateway Service

**Envoy** is the optional, bring-your-own reverse proxy (adapter) behind the entry point. By default every `*.esmeralda.internal` host is served by the built-in `direct` backend, with no proxy. When the entry point routes a host to `envoy` (`gateways` in `env.yaml`), a call to e.g. `https://orders.esmeralda.internal/mcp` or `https://order-ops-specialist.esmeralda.internal` reaches Envoy after the entry point (internal HTTPS load balancer) and Cloud Run IAM, so callers send an ID token for every host routed to it. Envoy then:

1. routes it by Host header to the right Cloud Run MCP server or Agent Runtime engine;
2. rewrites the upstream host and path;
3. sets the upstream credential:
   - **MCP servers (Cloud Run):** the caller's own `Authorization` (and `X-Serverless-Authorization`) goes through unchanged. The caller's ID token for `https://<host>.esmeralda.internal` is a custom audience of both Envoy and the MCP service, so the MCP's Cloud Run IAM and caller guard see the real caller and attribute the call to its team. Envoy's service account holds no `roles/run.invoker` on the MCP services.
   - **Agents (Agent Runtime):** `Authorization` is replaced with an **OAuth2 access token** for the gateway's own service account (Agent Runtime accepts only access tokens and never passes the caller's credential to the agent), so that hop is attributed from the Agent Gateway record. Because non-agent callers that bypass the Central Agent Gateway only pass Envoy's Cloud Run invoker check (the union of callers across all Envoy-routed hosts) and the agent sees Envoy's identity, keep agent hosts on `direct` unless you accept that limitation; `roles/aiplatform.user` is granted to Envoy only when an agent host is routed to it, and `esmeralda catalog resolve` / `esmeralda doctor` warn if an agent host is routed to Envoy.

Tokens come from Envoy's built-in [`gcp_authn`](https://www.envoyproxy.io/docs/envoy/latest/configuration/http/http_filters/gcp_authn_filter) filter (an OIDC ID token for any target given a Cloud Run audience, an access token for `*.googleapis.com`) and are cached until they expire. A target with no audience gets no gateway token. Envoy also rate-limits per `X-API-Key`.

This directory holds only the image. Envoy is the reference adapter (issue #73): it needs no custom image code or token plugin.

## Contents

| File | Purpose |
| :--- | :--- |
| [`Dockerfile`](./Dockerfile) | `envoyproxy/envoy` distroless 1.40.2, pinned by digest. No custom code and no plugins. |

The image contains **no routes and no certificates**: it is environment-neutral and promoted by digest. Bumping the upstream Envoy digest in `Dockerfile` requires an explicit `esmeralda build envoy-gateway`, since `esmeralda build services` / `build images` keeps re-tagging the existing image.

## How it is wired (Layer 5)

[`infrastructure/modules/5-workloads/gateways/envoy`](../../../infrastructure/modules/5-workloads/gateways/envoy/main.tf) deploys:

- **The Envoy bootstrap.** The pure [`config`](../../../infrastructure/modules/5-workloads/gateways/envoy/config/main.tf) submodule renders it from `agent_endpoints` (derived from the service catalog in `env.yaml`). It's stored in Secret Manager (`envoy-config-<env>`) and mounted at `/etc/envoy/envoy.yaml`; each config change rolls out a new revision.
- **The Cloud Run service** `envoy-gateway-<env>`:
  - `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER` ingress;
  - custom audiences for every served hostname;
  - a request timeout of 3600 s, for streams.
- **The gateway contract**: a serverless NEG and a regional `INTERNAL_MANAGED` backend service (output `backend_service_id`), plus the `routes` output `make test-gateway` probes. The load balancer, certificate, VIP and DNS records belong to the entry point (layers 2, 3 and the layer-5 `entrypoint` unit), not to this module.

Enable it with `envoy` in `gateways.enabled` (and `gateways.default` or `gateways.host_rules`) in `env.yaml`; see [Entry point and gateways](../../../docs/src/2-workloads-and-catalog/01-ingress-gateways.md).

## Config changes and rollback

- **Every config change makes a new secret version and a new revision.**
  - Each revision mounts the exact secret version it was deployed with.
  - Old versions are kept (`deletion_policy = "ABANDON"`), so earlier revisions can still start instances.
- **To roll back,** send traffic to the previous revision:

  ```bash
  gcloud run services update-traffic envoy-gateway-<env> --to-revisions=<previous-revision>=100 \
    --project=<gateway-project> --region=<region>
  ```

  Then revert the change in Terraform.
- **Housekeeping:** old secret versions accumulate. Destroy the ones no revision uses (`gcloud secrets versions destroy`).

## Testing

- `make test-gateway-unit`: renders the config module and runs it in a real `envoy` against a fake metadata server and TLS mock upstreams ([`tests/gateway`](../../../tests/gateway)).
- [`tests/gateway/sandbox`](../../../tests/gateway/sandbox/README.md): a throwaway GCP project that runs the module for real, behind the internal LB, and checks it from a VM.
