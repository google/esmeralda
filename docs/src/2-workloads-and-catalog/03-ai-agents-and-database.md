---
title: "ADK and A2A agents on Agent Runtime with Terraform (BYOC)"
description: "Run a Google ADK orchestrator and an A2A specialist on Agent Runtime as BYOC containers, with Agent Identity, Agent Gateway binding and a private Cloud SQL task store."
---

# 1.1 Two Teams, Two Agents — Orchestration vs. Specialization (ADK & A2A)

When our support agent asks, ***"What is the status of order ORD-2026-4102?"***, the first workload to wake up is an AI agent.

In a laptop prototype, a single agent usually handles everything: chatting with the user, knowing every order operations rule, and calling every backend database. In an enterprise, however, **the team that owns the customer channel is rarely the team that owns core order operations**.

This section explains how Esmeralda splits reasoning across two specialized agents owned by two independent teams—the **CX Support Assistant** (`support-assistant`) and the **AI CoE Order Ops Specialist** (`order-ops-specialist`)—how both run as Bring-Your-Own-Container (BYOC) workloads on **Vertex AI Agent Runtime**, and how multi-turn conversation context is persisted in managed Vertex AI Sessions without provisioning an external database.

---

## 1. Orchestrators Meet Specialists

Think of how a growing online retailer like Garimpo is organized:

* The **Customer Experience (CX) Team** builds conversational assistants for the web store, the mobile app, and support-agent desktops. They care about user intent, tone, session continuity, and routing questions to the right department.
* The **AI Center of Excellence (AI CoE) Team** builds deep domain capabilities—such as order operations, refund processing, or fraud analysis—that should be built once, audited rigorously, and reused by *every* customer channel across the company.

In Esmeralda, each team owns its own agent inside its own isolated GCP project:

| Agent | Owning Team | Role in Camila Rocha's Request | GCP Project | Terraform Module |
| :--- | :--- | :--- | :--- | :--- |
| **`support-assistant`** | **CX Product Team** | User-facing **Google ADK** orchestrator. Greets the support agent, understands that the request requires order operations, and delegates the task. | `esm-<env>-cx-agents-<sfx>` | `modules/5-workloads/agents/adk-agent` |
| **`order-ops-specialist`** | **AI CoE Team** | Reusable **A2A (Agent-to-Agent)** specialist. Advertises its skills (*Order Lookup*, *Customer Profile*, *Refund Processing*, *Customer Notifications*) in an **Agent Card** and calls the MCP tool servers to resolve Camila Rocha's order question. | `esm-<env>-ai-coe-agents-<sfx>` | `modules/5-workloads/agents/a2a-agent` |

### What is Vertex AI Agent Engine (Agent Runtime) with BYOC?

Both agents run on **Vertex AI Agent Engine** (also called **Agent Runtime**), Google Cloud's managed, serverless runtime for AI agents. Each deployed agent is a `ReasoningEngine` resource.

Rather than uploading raw Python pickles, Esmeralda uses **BYOC (Bring Your Own Container)**: you build a standard, immutable Docker image with `uv` and the `esmeralda` runtime library, and Agent Runtime executes that container inside an isolated micro-VM with a cryptographic **SPIFFE Agent Identity** (`identity_type = AGENT_IDENTITY`) and a mandatory binding to the [Central Agent Gateway](../3-agentops-and-lifecycle/01-central-agent-gateway.md).

### Following Camila Rocha's Request Across Both Agents

```mermaid
sequenceDiagram
    autonumber
    participant Client as Support Agent / Client
    participant Orch as support-assistant (CX)
    participant AGW as Central Agent Gateway (Layer 4)
    participant EP as Entry Point (*.esmeralda.internal, direct)
    participant Spec as order-ops-specialist (AI CoE)
    participant MCP as orders (Cloud Run MCP)

    Client->>Orch: 1. streamQuery ("What is the status of order ORD-2026-4102?")
    Orch->>Orch: 2. transfer_to_agent -> order_ops_specialist (RemoteA2aAgent)
    Orch->>AGW: 3. A2A task to order-ops-specialist.esmeralda.internal (caller's access token)
    AGW->>EP: 4. Agent Registry + iap.egressor check -> PSC to internal LB
    EP->>Spec: 5. Route by Host: PSC NEG to Agent Runtime, host + path rewrite
    Spec->>AGW: 6. MCP tools/call get_order & get_shipment_status (caller's ID token)
    AGW->>EP: 7. Same governance checks & private path
    EP->>MCP: 8. Route by Host: serverless NEG, Cloud Run IAM checks ID token
    MCP-->>Spec: 9. ORD-2026-4102 details (Vintage 1974 Vinyl LP) & shipment tracking
    Spec-->>Orch: 10. Structured A2A order status summary
    Orch-->>Client: 11. Final order status response stream
```

How each hop is authorized and how private TLS certificates work on this path is detailed in [2.1 Central Agent Gateway §4](../3-agentops-and-lifecycle/01-central-agent-gateway.md#4-life-of-a-request).

---

## 2. Why We Designed It This Way: Key Decisions & Trade-offs

In many organizations, deploying a multi-agent workflow requires coordinating across separate platform, networking, and security silos. Esmeralda eliminates those handoffs through deliberate design choices:

| Decision | Why We Made It | What We Avoided |
| :--- | :--- | :--- |
| **Separate GCP Projects per Agent Team (`cx-agents` vs. `ai-coe-agents`)** | Isolates IAM permissions, SPIFFE principal sets, model quotas, and FinOps token chargeback per department. The CX team consumes the specialist solely via its `*.esmeralda.internal` URL. | Cross-team IAM tangles where a bug in a customer chatbot can access another team's storage or exhaust its quota. |
| **BYOC Containers Pinned by SHA-256 Digest** | Guarantees that the exact container bytes tested in `dev` are promoted to `prd` (`release/prd.yaml`), with zero environment secrets or certificates baked into the image. | "Works in dev, breaks in prod" drift caused by rebuilding Python dependencies or pickle payloads per environment. |
| **Managed ADK Sessions Keyed by A2A `context_id`** | Persists multi-turn conversation history in Vertex AI Agent Engine managed sessions (`VertexAiSessionService`) keyed by the A2A `context_id`, while keeping transient A2A task state (`InMemoryTaskStore`) in process with `max_instances: 1`. | Paying 24/7 for an idle relational database instance and managing VPC database bootstrap jobs just to preserve multi-turn chat context. |

### Clear Team Boundaries

| Engineering Persona | Role & Daily Responsibilities | What They Own | What They NEVER Touch |
| :--- | :--- | :--- | :--- |
| **AI Reasoning Engineer** (CX or AI CoE Team) | Prompt engineering, multi-agent delegation, tool orchestration, and response quality evaluation. | `apps/agents/<agent>/` (Python/ADK code, `Dockerfile`, `agent.yaml`). Shared SDK: `packages/esmeralda/`. | VPC subnetting, KMS keys, or IAM project bindings. |
| **Platform Lead** | Ensuring zero public IPs, digest-pinned BYOC deployments, and private gateway routing. | `infrastructure/modules/5-workloads/agents/`, gateway backends, and entry point routing. | Agent prompt engineering or LLM temperature settings. |
| **SecOps / Identity Auditor** | Enforcing cryptographic SPIFFE Agent Identity and per-target Agent Gateway egress policies. | Service accounts (`sa-support-assistant-<env>`, `sa-order-ops-spec-<env>`), Agent Identity grants and per-caller invoke grants. | Python business logic. |

---

## 3. How It Works & CLI in Practice

### Capabilities Common to Both Agents (`infrastructure/modules/5-workloads/agents/`)

* **BYOC Image Promotion:** Built with `uv run esmeralda build agents` (or one agent, e.g. `uv run esmeralda build support-assistant`; it runs the tests first unless `--skip-tests`) into the shared Layer 0 CI/CD Artifact Registry. Terraform pins `container_spec.image_uri` to an immutable **SHA-256 digest**: in `dev` it resolves the tag from `env.yaml` (`container_tag`); in `prd` it reads the verified digest from `release/prd.yaml`.
* **Cryptographic SPIFFE Agent Identity:** Setting `identity_type = AGENT_IDENTITY` assigns each engine a verifiable identity. IAM and egress grants target the team project's principal set (`principalSet://agents.global.org-<ORG>.system.id.goog/attribute.platformContainer/aiplatform/projects/<PROJECT_NUMBER>`), keeping CX and AI CoE authorization completely separate.
* **Central Agent Gateway Binding:** `deployment_spec.agent_gateway_config.agent_to_anywhere_config.agent_gateway` binds the runtime to the Layer 4 gateway. When bound, the module omits `psc_interface_config` so 100% of outbound traffic (Gemini, Google APIs, MCP tools, A2A) traverses the Central Agent Gateway.
* **Runtime Trust Bundle Injection:** The Layer 4 certificate bundle (gateway inspection roots + Esmeralda's internal Root CA) is injected via `AGENT_GATEWAY_ROOT_CERTIFICATES` and installed into the container's trust store at startup by the `esmeralda run` entrypoint (see [2.1 Central Agent Gateway §6](../3-agentops-and-lifecycle/01-central-agent-gateway.md#6-bring-your-own-container-byoc)).
* **Automatic Credential Selection for `*.esmeralda.internal`:** `SERVICE_ACCOUNT_EMAIL` is not set, so the agent mints its outbound tokens as its own Agent Identity, in the exact token kind required by each target host: an **ID token** for Cloud Run MCP hosts (requested unbound with `bind_id_token=False`, see [Outbound tokens and the Agent Gateway](../1-platform-foundations/03-security-iam-and-telemetry.md#outbound-tokens-and-the-agent-gateway)) and an **OAuth2 access token** for Agent Runtime hosts served by the `direct` backend. Each callee grants the calling agent's `principal://` from the catalog `callers`. `esmeralda.auth.token_kind(url)` selects the token automatically from `ACCESS_TOKEN_HOSTS`, which Terraform populates from the service catalog (see [1.3 Entry Point → Token Kinds](./01-ingress-gateways.md#5-token-kinds-and-the-client-library)). The deprecated `legacy_shared_invoker = true` fallback (`env.yaml`, one release) sets `SERVICE_ACCOUNT_EMAIL` to the shared `sa-mcp-invoker-<env>` again.
* **Per-Agent Storage & Analytics:** Provisions dedicated staging, artifacts, and logs Cloud Storage buckets, plus a BigQuery dataset (`<agent>_logs_<env>`) wired into central FinOps views.
* **Declarative `agent.yaml` Contract:** `apps/agents/<agent>/agent.yaml` defines the agent's name, compute scaling (CPU, memory, min/max instances, concurrency), skills, and default environment variables, while Terraform overlays live environment URLs and certificates at deploy time.

---

### Inside the AI CoE Order Ops Specialist (`agents/a2a-agent/main.tf`)

* **A2A Protocol Server:** Exposes the standard Agent-to-Agent JSON-RPC methods (`on_message_send`, `handle_authenticated_agent_card`, `on_get_task`, `on_cancel_task`) alongside the Agent Card declared in `agent.yaml` (advertising *Order Lookup*, *Customer Profile*, *Refund Processing*, and *Customer Notifications* skills).
* **Agent Card in Agent Registry:** `google_agent_registry_service.agent_card` registers the specialist (`A2A_AGENT_CARD`, URL `https://order-ops-specialist.esmeralda.internal`) in the central **governance** project's Agent Registry—the exact allowlist entry that authorizes the CX orchestrator to call it through the Central Agent Gateway.
* **MCP Tool Bindings:** Injects `ORDERS_MCP_URL`, `CUSTOMERS_MCP_URL`, `REFUNDS_MCP_URL`, and `NOTIFICATIONS_MCP_URL` pointing at `https://<svc>.esmeralda.internal/mcp` (detailed in [1.2 MCP Tool Servers](./02-mcp-tool-servers.md)).
* **Managed Sessions vs. In-Memory Task Store:** Multi-turn conversation history across follow-up A2A calls sharing a `context_id` is stored in Vertex AI managed sessions (`VertexAiSessionService`, enabled by `USE_IN_MEMORY_SESSIONS: "0"` in `agent.yaml`), while A2A `Task` objects (`task_id` status and artifacts) use `InMemoryTaskStore` by default.

> [!IMPORTANT]
> **Single-Worker & `max_instances: 1` Invariant for In-Memory A2A Task Stores:** Because `InMemoryTaskStore` is per-process, A2A agents that do not export a custom `a2a_task_store_builder` must run a single uvicorn worker process with `resources.max_instances: 1` in `agent.yaml` (`esmeralda serve` and `esmeralda contracts` warn if `max_instances > 1` without a custom builder). Follow-up messages in the same `context_id` always resolve their conversation history from `VertexAiSessionService`; a shared `TaskStore` (`a2a_task_store_builder`) is only needed if you scale `max_instances > 1` while relying on cross-instance `tasks/get` polling, stream resubscribe, or resuming `input-required` tasks.

---

### Inside the CX Support Assistant (`agents/adk-agent/main.tf`)

* **Google ADK Coordinator:** Defines an ADK `Agent` named `support_assistant` (exported as `root_agent`) equipped with a `RemoteA2aAgent` sub-agent (`order_ops_specialist`). At runtime, it fetches the specialist's Agent Card from `${A2A_AGENT_URL}/v1/card` and delegates order, customer, refund, and notification queries via `transfer_to_agent`. Because it is stateless, it provisions no database.
* **Entry-Point URL Pinning:** Although the specialist's Agent Card reports its internal `aiplatform.googleapis.com` resource URL, `esmeralda.a2a.remote_agent` pins every outbound RPC to `A2A_AGENT_URL` (`https://order-ops-specialist.esmeralda.internal`), ensuring all traffic flows through the Central Agent Gateway and the private entry point.
* **Consumer, Not Owner:** The CX team never deploys or configures the specialist or the MCP servers. It only needs the specialist's internal hostname, its Agent Registry entry, and an `iap.egressor` grant for the CX project's agent identities.

---

### Running & Verifying Agents in Practice

#### 1. Local Iteration & Live Queries (`uv run esmeralda`)

Use the `esmeralda` CLI to test either agent locally (`--local-mcp` starts the local FastMCP servers for the run and stops them afterwards) or to inspect logs and verify deployed engines:

```bash
# Query the CX orchestrator locally (delegates to the specialist & local MCP tools)
uv run esmeralda query --agent-dir apps/agents/support-assistant --local-mcp \
  "What is the status of order ORD-2026-4102?"

# Query the AI CoE specialist directly during prompt development
uv run esmeralda query --agent-dir apps/agents/order-ops-specialist --local-mcp \
  "Is order ORD-2026-4102 eligible for a refund?"

# Plan or apply an agent unit in dev
uv run esmeralda plan layer-5-workloads/agents/support-assistant --env dev
uv run esmeralda apply layer-5-workloads/agents/support-assistant --env dev

# Stream structured agent logs or run full end-to-end verification in GCP
uv run esmeralda logs support-assistant --env dev
uv run esmeralda verify --env dev
```

#### 2. End-to-End Multi-Agent Suite (`make`)

```bash
# Probe every catalog host through the entry point, then run live specialist + orchestrator queries
uv run esmeralda verify --env dev

# Or run the Make shortcuts (make test-e2e = queries only; make test-gateway = probes only)
make test-e2e ENV=dev
make query AGENT=order-ops-specialist TARGET=remote ENV=dev
make query AGENT=support-assistant TARGET=remote ENV=dev
```

#### 3. Direct A2A Verification from the Private Test VM

`uv run esmeralda verify --env dev --probe order-ops-specialist` runs the automated A2A probe for the specialist host only: from the test VM, it verifies TLS against Esmeralda's internal Root CA and fetches the Agent Card through `https://order-ops-specialist.esmeralda.internal`. For a full message round trip, use `uv run esmeralda verify --env dev` or `make query AGENT=order-ops-specialist TARGET=remote ENV=dev` (above).

To inspect the raw Agent Card yourself inside the Shared VPC (copy the internal Root CA to the VM first, as shown in [1.3 Entry Point → Verification and Runbook](./01-ingress-gateways.md#verification-and-runbook)):

```bash
CX_PROJ="$(uv run esmeralda status --env dev --unit layer-1-projects --output cx_agents_project_id)"
gcloud compute ssh test-vm-dev --zone=us-central1-f --project=$CX_PROJ --tunnel-through-iap

# Inside the VM: the built-in direct backend (Agent Runtime) takes an OAuth2 access token
HOST=order-ops-specialist.esmeralda.internal
TOKEN=$(curl -s -H "Metadata-Flavor: Google" \
  "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" | jq -r .access_token)
# If the host is routed through an adapter (e.g. Envoy), use an ID token for the host instead:
# TOKEN=$(curl -s -H "Metadata-Flavor: Google" \
#   "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?audience=https://${HOST}")

curl -s --cacert /tmp/root-ca.pem -H "Authorization: Bearer ${TOKEN}" https://${HOST}/v1/card | jq .
```

---

Next, let's see how the specialist actually looks up Camila Rocha's orders, checks refund eligibility, and records customer notifications in **[1.2 Wrapping Enterprise Systems as MCP Tool Servers](./02-mcp-tool-servers.md)**.
