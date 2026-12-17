# Antigravity CLI Harness (Gateway Mode)

The agent factory runs [Google Antigravity CLI](https://antigravity.google/product/antigravity-cli) (`agy`) as an alternative to gemini-cli, with the same governance: every model call goes through the localhost auth-swap proxy to the Apigee `llm-gateway`, as the agent's own identity, with token quotas and usage records. There is no Google sign-in, no API key and no direct Vertex AI call from the agent.

It uses agy's **Enterprise LLM Gateway** mode, documented by Google Cloud in [Connect Antigravity to an Enterprise Gateway](https://docs.cloud.google.com/gemini/enterprise/docs/ai-developer-tools/connect-enterprise-gateway) (including containers and CI/CD runners). In that mode agy sends Gemini-API-shaped requests to a base URL of your choice and is billed pay-as-you-go through the gateway's Vertex AI usage.

## Why gateway mode

agy has three other ways to reach a model, and none of them keeps the factory's controls:

| agy mode | Where calls go | Why it is not used |
|---|---|---|
| Google sign-in (OAuth token) | Antigravity's own backend | Needs a personal or enterprise OAuth token inside the container, and bypasses the gateway |
| Gemini API key | Gemini Developer API | Needs a key in the container, and bypasses the gateway |
| Application Default Credentials (`AGY_ADC_AUTH=true`) | Vertex AI directly (fixed host, no base URL override) | The agent's service account would need Vertex AI permissions, and calls would skip the gateway's identity check, quotas and usage records |
| **Enterprise LLM Gateway** (`AGY_LLM_GATEWAY_URL`) | **Any base URL: the localhost proxy** | Used |

## How it works

```mermaid
flowchart LR
  subgraph pod["Agent pod (scion-antigravity image)"]
    agy["agy (gateway mode)"] -->|"POST /v1beta/models/m:streamGenerateContent"| proxy["llm_gateway_proxy.py<br/>127.0.0.1:8787"]
    agy -->|"/v1internal telemetry"| proxy
  end
  proxy -->|"/llm/v1/projects/p/locations/l/publishers/google/models/m:streamGenerateContent<br/>+ agent ID token, run origin headers"| apigee["Apigee llm-gateway"]
  apigee --> vertex["Vertex AI"]
```

* **Image** (`apps/harnesses/scion-antigravity`): the Esmeralda shell image (Scion's `scion-base` + the pinned toolchain) plus the agy binary, pinned by version and SHA-256, auto-update off. It reuses gemini-cli's proxy and entrypoint wrapper (one copy of each), so `sciontool init` stays PID 1 and the proxy starts before agy.
* **Gateway pinned by policy**: `/etc/antigravity/admin_settings.json` (root-owned, read-only for the agent) sets the gateway URL (`http://127.0.0.1:8787`), the `genai` wire protocol, a placeholder API key, `routeWebFetch` and the model list. agy's admin policy takes precedence over environment variables and user settings, so the agent can't point agy anywhere else.
* **Other auth routes removed**: `/usr/local/bin/agy` is a small wrapper around the real binary that unsets `AGY_ADC_AUTH`, `AGY_TOKEN`, API keys, ADC files and base URL overrides before it runs agy. This matters because Scion's built-in `antigravity` harness-config selects its `vertex-ai` auth whenever `GOOGLE_CLOUD_PROJECT` is set (the factory sets it for the proxy) and exports `AGY_ADC_AUTH=true`, which agy would otherwise prefer over the gateway.
* **Proxy** (`llm_gateway_proxy.py`, shared with gemini-cli):
    * maps `/v1beta/models/{model}:{generateContent|streamGenerateContent|countTokens}` to the scoped Vertex AI path `/v1/projects/{GOOGLE_CLOUD_PROJECT}/locations/{GOOGLE_CLOUD_LOCATION}/publishers/google/models/{model}:{method}` (Vertex AI has no `v1beta`), keeping the query string (`alt=sse`);
    * drops the placeholder `Authorization` and sends the agent's ID token, plus the [run origin headers](scion-factory.md#run-origin-and-chargeback), exactly as for gemini-cli;
    * keeps `User-Agent`, `X-Goog-Ext-525006001-bin` and `X-Goog-Api-Client` unchanged, so Vertex AI can attribute the tokens to Antigravity;
    * answers agy's client telemetry (`/v1internal:recordCodeAssistMetrics`, `:registerInteraction`, `:recordInteraction`) locally with `200 {}`, and refuses any other `/v1internal` call locally, so none of it reaches the gateway;
    * answers model discovery (`GET /v1beta/models`) locally from `AGY_LLM_GATEWAY_MODELS`.
* **Broker**: the GKE runtime broker overrides the image of Scion's built-in `antigravity` harness-config with `scion-antigravity` (by digest), the same way it overrides `gemini-cli` and `shell`. The `MutatingAdmissionPolicy` keeps the image's entrypoint wrapper.
* **Apigee**: no change. The rewritten path matches the gateway's existing route, and the default `allowed_models` (`gemini-*`) covers the Gemini 4 models.

## Models

| Setting | Value |
|---|---|
| Models (`AGY_LLM_GATEWAY_MODELS`, admin `models.list`) | `gemini-4-neon`, `gemini-4-hydrogen` |
| Tiers | pro: `gemini-4-neon`; flash and flash-lite: `gemini-4-hydrogen` (agy's title and checkpoint calls) |
| Default model of a run (`factory start --harness antigravity`) | `gemini-4-neon` (`--model gemini-4-hydrogen` to change) |
| Thinking | agy sends `thinkingLevel` (for example `HIGH` on Neon, `MEDIUM` on Hydrogen), never `thinkingBudget` |

Use the exact model IDs: agy gives unknown IDs a default thinking budget. Higher levels such as `XHIGH` need agy's level variants (for example `gemini-4-neon-xhigh`) in the model list; the image doesn't list them.

## Enable it

1. Build the images in Cloud Build: `uv run --frozen esmeralda build scion` (the shell image is the base), then `uv run --frozen esmeralda build scion-antigravity`.
2. Set `antigravity_image = "scion-antigravity"` under `integrations.scion.gke` in `infrastructure/live/<env>/env.yaml` and apply the broker: `uv run --frozen esmeralda apply layer-5-workloads/factories/scion-gke-k8s --env <env>` (expected: the broker's settings and Deployment change, nothing destroyed).
3. Allow the harness for an agent in the catalog, `runtime.scion.harnesses` (the first entry stays the default):

    ```yaml
    # catalog/environments/dev.yaml
    overrides:
      factory_agents:
        esmeralda-builder:
          runtime:
            scion:
              harnesses: [gemini-cli, antigravity]
    ```

    Then `uv run --frozen esmeralda catalog resolve --env all --write` and `uv run --frozen esmeralda factory sync --env <env>`.
4. Start a run on it: `uv run --frozen esmeralda factory start --env <env> --team <team> --agent esmeralda-builder --harness antigravity --task "..."`. The run uses the agent's template and the same service account as its gemini-cli runs, so quotas, usage records and chargeback don't change.

dev enables it for `esmeralda-builder`; prd doesn't set `antigravity_image`, so no agent can run on it there.

## Limits

* **Usage records**: the gateway's records are the source of truth for tokens and cost, as for gemini-cli. agy has no native OpenTelemetry export, so the hub's per-agent metrics count calls only (from agy's hooks), not tokens.
* **Web access**: `routeWebFetch` turns agy's own URL reading off (no proxy is configured), so its web tools can't go around the gateway for model calls. It does not restrict the agent's shell: like gemini-cli agents, an antigravity agent can still reach the internet with `curl` when the agent node pool has outbound access. Restricting that is a network-policy decision for the factory cluster, independent of the harness. Model APIs reached directly fail, because the agent's service account has no Vertex AI or Gemini API permission.
* **Scion auth**: Scion's provisioner still reports its `vertex-ai` auth for these agents; the wrapper and the admin policy are what make agy use the gateway. If a later Scion release adds a gateway auth type, the wrapper can go.
* **Terms**: run agy unmodified, through its supported interfaces (headless use is one); see the [Antigravity terms](https://antigravity.google/terms).
