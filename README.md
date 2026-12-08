<div align="center">
  <img src="assets/esmeralda_logo.png" alt="Esmeralda logo" width="350" />
  <h1><code>esmeralda</code></h1>
  <p>An open-source blueprint for a governed multi-agent platform on Google Cloud: ADK and A2A agents on Agent Runtime, private MCP tool servers, Agent Gateway (Preview), Agent Identity and Agent Registry, Apigee token quotas, and per-team chargeback, deployed with Terraform and operated with the <code>esmeralda</code> CLI.</p>

  <p>
    <a href="#the-challenge">Why Esmeralda</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="#architecture">Architecture</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="#capabilities">Capabilities</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="#quick-start">Quick Start</a> &nbsp;&nbsp;|&nbsp;&nbsp;
    <a href="#docs">Documentation</a>
  </p>

  <p>
    <a href="https://google.github.io/esmeralda/"><img src="https://img.shields.io/badge/docs-google.github.io%2Fesmeralda-1f8a70" alt="Documentation" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-blue.svg" alt="License" /></a>
    <a href="https://cloud.google.com/"><img src="https://img.shields.io/badge/Cloud-Google_Cloud-4285F4?style=flat&logo=google-cloud&logoColor=white" alt="Google Cloud" /></a>
    <a href="https://www.terraform.io/"><img src="https://img.shields.io/badge/IAC-Terraform-623CE4?style=flat&logo=terraform&logoColor=white" alt="Terraform" /></a>
    <a href="https://docs.cloud.google.com/gemini-enterprise-agent-platform/govern"><img src="https://img.shields.io/badge/AI-Agent_Platform-00C1FF?style=flat&logo=google-cloud&logoColor=white" alt="Gemini Enterprise Agent Platform" /></a>
  </p>
</div>

---

<a id="the-challenge"></a>
### Why Esmeralda: From Laptop Prototype to Multi-Team Production

Building an AI agent prototype on a laptop takes an afternoon. Taking that same agent into enterprise production—where it must verify customer identities, query sensitive document systems, collaborate with specialist agents across departments, and pass security and FinOps audits—is where most initiatives stall.

When architecture is tightly coupled, every change turns into a cross-team bottleneck: an AI engineer changing a prompt waits on a networking ticket, a backend team updating a tool forces an agent redeploy, and SecOps has to audit custom glue code for every new service.

**Esmeralda** solves this with a **Decoupled Layered Architecture that enables Multi-Track Parallelism**. By separating the platform into six composable layers (`L0 CI/CD` through `L5 Workloads`) joined by four stable contracts—private DNS (`*.esmeralda.internal`), the central `Agent Registry`, the declarative `env.yaml` service catalog, and `agent.yaml` runtime specs—seven distinct engineering tracks can build, test, and ship in parallel without blocking one another:

| Track / Team | What They Own | Contract Boundary | Example in Esmeralda |
| :--- | :--- | :--- | :--- |
| **CX Product Team** | Customer-facing **orchestrator** agents (Google ADK) | Calls specialists via `https://<agent>.esmeralda.internal` (A2A) and read-only tools via MCP | `support-assistant` (`esm-<env>-cx-agents-<sfx>`) |
| **AI CoE Team** | Reusable **specialist** agents published over **A2A** | Publishes an Agent Card in `Agent Registry`; calls tools via MCP | `order-ops-specialist` (`esm-<env>-ai-coe-agents-<sfx>`) |
| **Backend / MCP Teams** | Standalone **Model Context Protocol (MCP)** microservices | Exposes JSON-RPC tools at `https://<svc>.esmeralda.internal/mcp` (`tools.json`) | `knowledge-base`, `orders`, `customers`, `refunds`, `notifications` (`esm-<env>-mcps-<sfx>`) |
| **Gateway / Partner API Team** | Private front door (`entrypoint`) and optional L7 adapters | Routes `catalog` hosts via built-in `direct` routing or `envoy` / `apigee` | `entrypoint`, `gateways/direct`, `gateways/envoy` (`esm-<env>-gateway-<sfx>`) |
| **Governance & FinOps Team** | Outbound policy enforcement, guardrails, and chargeback | Governs egress via **Central Agent Gateway**, `Agent Registry` & BigQuery views | `layer-4-governance` (`esm-<env>-governance-<sfx>`) |
| **SecOps & Identity Team** | Zero-trust identity, encryption, and private PKI | Provisions SPIFFE Agent Identities, KMS CMEK, and the internal Root CA | `layer-3-security` |
| **Cloud Networking Team** | Private network fabric and DNS | Owns Shared VPC, PSC attachments, and the `*.esmeralda.internal` DNS zone | `layer-1-projects`, `layer-2-networking` (`esm-<env>-net-host-<sfx>`) |

---

### End-to-End Scenario: Garimpo Order Support

Throughout the repository and documentation, we follow a single end-to-end scenario for **Garimpo** (a fictional curated secondhand and vintage online store): a customer asks Esmeralda, ***"What is the status of order ORD-2026-4102?"***

1. **Customer Experience (`support-assistant`):** Receives the question on Vertex AI Agent Runtime, reasons with Gemini, answers general policy questions via `knowledge-base`, and discovers that order fulfillment, tracking, and refunds belong to the AI Center of Excellence's specialist agent.
2. **Governed Delegation (`Central Agent Gateway` → `Entry Point`):** The orchestrator sends an A2A task to `https://order-ops-specialist.esmeralda.internal`. The **Central Agent Gateway** verifies the orchestrator's SPIFFE Agent Identity and confirms the destination is allowlisted in the **Agent Registry**, then forwards the call privately to the internal HTTPS load balancer (**entry point**), which routes it straight to the specialist engine (`direct` backend).
3. **Private Tool Execution (`order-ops-specialist` → `MCP Servers`):** The specialist calls `orders`, `customers`, `refunds`, and `notifications` over MCP (`https://<svc>.esmeralda.internal/mcp`)—again governed by the Central Agent Gateway and routed through the internal entry point (`envoy` or `direct` backend) to private Cloud Run services with the caller's own identity token.
4. **Full Attribution (`FinOps & Telemetry`):** Every model token, tool call, and latency span is streamed to central BigQuery chargeback views so teams can track estimated token costs and latency per department and agent.

---

<a id="architecture"></a>
### Architecture at a Glance

```mermaid
flowchart LR
    subgraph NS["1. North–South Front Door (Layer 5)"]
        Partner["External Partner / B2B App<br/>(API Key / OAuth + 3LO Token)"]
        Apigee["Apigee X Partner Front Door<br/>(partner.esmeralda.internal on the entry point)<br/>API Products • LLMTokenQuota • Metering"]
        Caller["Customer Support / CLI<br/>(esmeralda query)"]
    end

    subgraph Agents["2. Agent Runtime & Cryptographic Identity (Layers 3 & 5)"]
        Orch["support-assistant<br/>(Google ADK • CX Project)<br/>SPIFFE Identity #1 (principal://)"]
        Spec["order-ops-specialist<br/>(A2A Protocol • AI CoE Project)<br/>SPIFFE Identity #2 + Auth Manager 3LO"]
        SQL[("Private Cloud SQL<br/>(A2A Task Store • CMEK)")]
    end

    subgraph Gov["3. East–West Zero-Trust Control Plane (Layer 4)"]
        AGW["GEAP Central Agent Gateway<br/>(Google-managed • PSC egress)<br/>• Agent Registry Allowlist<br/>• Per-Target IAP (roles/iap.egressor)<br/>• Model Armor (optional)"]
        Gemini["Gemini 2.5 Flash<br/>(Vertex AI API)"]
        FinOps["Central Telemetry & FinOps Hub<br/>(OTel Baggage • BigQuery Chargeback Views)"]
    end

    subgraph EastWest["4. Private Entry Point & MCP Tools (Layer 5)"]
        EP["Internal HTTPS Entry Point<br/>(*.esmeralda.internal • reserved VIP)<br/>Built-in direct routing (optional Envoy)"]
        KB["knowledge-base<br/>(Cloud Run FastMCP)"]
        Orders["orders & customers<br/>(Cloud Run FastMCP)"]
        Ops["refunds & notifications<br/>(Cloud Run FastMCP)"]
    end

    Partner -->|"HTTPS + x-api-key"| Apigee
    Apigee -->|"Curated route + quota check"| Orch
    Caller -->|"Vertex AI streamQuery"| Orch

    Orch -->|"All outbound egress"| AGW
    Spec -->|"All outbound egress"| AGW

    AGW -->|"Authorized model call"| Gemini
    AGW -->|"Per-target IAP verified"| EP

    EP -->|"A2A (PSC NEG)"| Spec
    EP -->|"MCP + 3LO Claims"| KB & Orders & Ops
    Spec -->|"IAM DB Auth"| SQL

    Orch -.->|"Log sink + caller baggage"| FinOps
    Spec -.->|"Log sink + caller baggage"| FinOps
    Apigee -.->|"ML-interaction analytics"| FinOps
```

#### How the Security, Identity, and Gateway Planes Fit Together

| Plane | Component | Direction | What It Governs |
| :--- | :--- | :--- | :--- |
| **External / Partner API Plane** | **Apigee X** (`partner.esmeralda.internal`, served on the entry point VIP) | **North–South** | Authenticates external B2B partners (`VerifyAPIKey` / OAuth), curates exposed agents (`partner-agents`) and MCP tools (`partner-mcp`), enforces commercial `<LLMTokenQuota>` (`429`), and meters per-consumer token usage. |
| **Workload & User Identity Plane** | **GEAP Agent Identity & Auth Manager** (`agents.global.org-<ORG>.system.id.goog`) | **End-to-End Identity** | Provisions a non-impersonatable X.509 **SPIFFE ID (`principal://`)** per Reasoning Engine and brokers **3-Legged OAuth (3LO)** end-user tokens (`X-Esmeralda-User-Token`) so tools can verify both *which agent* and *which human* initiated the action. |
| **Internal Agent Egress Plane** | **GEAP Central Agent Gateway** (Google-managed; enters the VPC through the PSC attachment `agw-egress-na-<env>`) | **East–West** | Intercepts every outbound call an agent makes, enforcing **Agent Registry** allowlists, per-target **IAP egress** (`roles/iap.egressor`), and optional **Model Armor** inspection (unary MCP tool calls and agent cards when enabled). A **Semantic Governance (Natural Language Constraints, NLC)** policy manifest is built for a future enforcement point but is **not enforced**. |
| **Private Service Routing Plane** | **Internal HTTPS Entry Point** (`*.esmeralda.internal` → `<entrypoint-ip>`) | **Private VPC Fabric** | Terminates internal TLS signed by the Layer 3 Root CA and routes each `*.esmeralda.internal` host directly to its Cloud Run serverless NEG or Agent Runtime PSC NEG (`direct` backend by default, or optional `envoy` / `apigee` adapters). |

The entry point VIP is reserved by Layer 2 in the core subnet: GCP picks a free address unless you pin one with the networking module's `entrypoint_ip_address` variable. Every `*.esmeralda.internal` host, including `partner.esmeralda.internal`, resolves to it. To read it for an environment, run `uv run esmeralda status --env <env> --unit layer-2-networking --output entrypoint_address`.

---

<a id="capabilities"></a>
### Key Capabilities & Enterprise Highlights

| Pillar | Capability | Description |
| :--- | :--- | :--- |
| **Multi-Track Parallelism** | **Decoupled 6-Layer Architecture** | Modular Terragrunt progression—Shared CI/CD (`L0`), Projects (`L1`), Networking (`L2`), Security & PKI (`L3`), Governance (`L4`), and Workloads (`L5`)—allowing platform, security, tool, AI, and partner API teams to ship independently. |
| **Cryptographic Identity** | **GEAP SPIFFE Identity & Auth Manager (3LO)** | Every Reasoning Engine runs with an attested SPIFFE identity (`principal://`) bound per target on the Central Agent Gateway (zero shared service accounts or org-wide wildcards), paired with Auth Manager 3LO user delegation and local JWT claims verification (`esmeralda.mcp_authz`). |
| **Zero-Trust Governance** | **Central Agent Gateway & Per-Target IAP** | Google-managed egress control plane enforcing **Agent Registry** discovery (deny by default), per-target **IAP egress** grants compiled from the catalog, and optional **Model Armor** (unary MCP tool calls and agent cards when enabled). **Semantic Governance (Natural Language Constraints)** is a published policy manifest only, not enforced yet. |
| **Partner & LLM Gateway** | **Apigee X (`llm-gateway` & Partner Front Door)** | Optional Layer 5 capability bundles (`partner-agents`, `partner-mcp`, `token-quota`, `usage-metering`, `cross-cloud`) toggled declaratively via `governance.capabilities` in `env.yaml`, Apigee `llm-gateway` for governed Vertex AI model calls with per-caller `<LLMTokenQuota>` (including SSE `alt=sse` streaming), and tiered API Products (`bronze`, `silver`, `gold`). |
| **Multi-Agent & MCP Ecosystem** | **A2A Protocol, FastMCP & Envoy-for-MCP** | The CX orchestrator (`support-assistant`, Google ADK) handles store policies via `knowledge-base` and delegates order operations over **A2A** to the AI CoE specialist (`order-ops-specialist`), which invokes private Cloud Run **FastMCP** servers (`orders`, `customers`, `refunds`, `notifications`) at `https://<svc>.esmeralda.internal/mcp`—routed `direct` by default or through the lightweight **Envoy** adapter (`token = "none"`, preserving caller OIDC ID tokens and emitting `esmeralda.usage` records with zero Apigee dependency). |
| **Observability & FinOps** | **OpenTelemetry Baggage & `[START HERE]` BigQuery Views** | Cross-project W3C baggage propagation (`BaggageSpanProcessor`), `esmeralda.usage` records, hub-and-spoke log sinks (skipping unused spoke datasets when centralized telemetry is active), Cloud Monitoring Golden Signals, and curated **`[START HERE]`** BigQuery views (`vw_monthly_agent_chargeback`, `vw_partner_apigee_chargeback`, `vw_request_level_telemetry`, `vw_security_audit_trail`, plus `usage_events`). |
| **Governed Agent Factory** | **Scion Integration** | Two-plane governance for autonomous coding agents (`apps/harnesses/scion-gemini-cli/`, `integrations/scion/`, `catalog/teams/factory/`, `infrastructure/modules/5-workloads/factories/scion-gke/`): per-role factory identities, Apigee `llm-gateway` OIDC proxy, Envoy MCP bridge, fail-closed GitHub App triggers, human-in-the-loop Approved Commands, and private GKE Autopilot. |
| **Unified Developer CLI** | **`esmeralda` CLI, Central Provider Pins & MCP Server** | First-class CLI (`uv run esmeralda ...` from a checkout of this repository; not published on PyPI) and read-only MCP server (`uv run esmeralda mcp`) for local development, guarded Terraform plans/applies, central provider pinning (`infrastructure/versions.yaml` + `esmeralda lock --terraform`), catalog resolution (`esmeralda catalog`), and live verification (`esmeralda verify --partner`). |

---

<a id="quick-start"></a>
### Quick Start

<a id="prerequisites"></a>
#### Prerequisites

| Tool | Version | Used for |
|---|---|---|
| [`uv`](https://docs.astral.sh/uv/getting-started/installation/) | recent | Python 3.12+ toolchain, the `esmeralda` CLI and every workspace package |
| [`gcloud`](https://cloud.google.com/sdk/docs/install) | recent | Authentication (`gcloud auth application-default login`), image builds and live checks |
| [`terraform`](https://developer.hashicorp.com/terraform/install) | >= 1.5 | Infrastructure modules |
| [`terragrunt`](https://terragrunt.gruntwork.io/docs/getting-started/install/) | recent (the `run --all` command and `exclude` blocks) | Per-environment units under `infrastructure/live/` |
| [`jq`](https://jqlang.org/download/) | any | Parsing Terraform outputs in the `make` targets (`build-images`, `deploy-all`) and `scripts/` (`esmeralda verify`) |
| `git`, `make`, `bash` | any | Checkout, `make` targets and helper scripts |

`uv run esmeralda doctor --env dev` (or `make preflight`) checks that these tools are on your `PATH` (and Python >= 3.10, Terraform >= 1.5). Then review `infrastructure/live/<env>/env.yaml`.

<a id="configure-your-environment"></a>
#### Configure your environment (`ESMERALDA_*` variables)

Terragrunt and the `esmeralda` CLI read a few `ESMERALDA_*` variables from a user-local env file **outside the repository**. [`infrastructure/esmeralda.env.example`](infrastructure/esmeralda.env.example) lists every one of them (required, needed only when a feature is enabled in `env.yaml`, or optional), who reads it and its format:

```bash
mkdir -p ~/.config/esmeralda
cp -n infrastructure/esmeralda.env.example ~/.config/esmeralda/env  # -n: keep an existing file; or the path in $ESMERALDA_ENV_FILE
chmod 600 ~/.config/esmeralda/env                                 # never commit it
# edit it: ESMERALDA_BILLING_ACCOUNT is required; uncomment the optional ones you need
uv run esmeralda doctor --env dev                                 # where each variable comes from (values never shown)
```

`ESMERALDA_BILLING_ACCOUNT` is the only variable every environment needs. If your projects sit under a folder (`folder_id`), set `ESMERALDA_ORG_ID`, or give the identity running Terraform `resourcemanager.folders.get` on the folder chain (for example `roles/browser`) so the Agent Identity trust domain can resolve the organization. Variables already exported in your shell win over the file.

#### 1. Using the `esmeralda` CLI (Recommended)

The `esmeralda` CLI inspects your environment, validates contracts, runs local or remote agent queries, plans and applies infrastructure units with destroy-guard protection, and verifies every route end to end:

```bash
uv run esmeralda doctor --env dev          # preflight checks (tools, auth, env file, uv.lock, local state)
uv run esmeralda status --env dev          # live status of layers, catalog hosts & gateways
uv run esmeralda contracts                 # inspect gateway & catalog architectural contracts
uv run esmeralda guard --all               # run security & hygiene guards across the repo

# Local development: start the agent's local MCP servers, query it in-process, stop them
uv run esmeralda query --agent-dir apps/agents/support-assistant --local-mcp \
  "What is the return policy?"

# Infrastructure lifecycle & end-to-end verification
uv run esmeralda units --env dev           # list all deployable Terragrunt units
uv run esmeralda plan <unit> --env dev     # plan a unit
uv run esmeralda apply <unit> --env dev    # apply a unit (enforces destroy guard)
uv run esmeralda verify --env dev          # probe every catalog route + live orchestrator query
uv run esmeralda logs support-assistant --env dev
```

Build, deploy and release with the same CLI. Every unit goes through the `apply` path (plan to a planfile, destroy guard, apply), and a deploy stops at the first failure:

```bash
uv run esmeralda deploy --all --env dev --dry-run    # plan every unit read-only, print build commands
uv run esmeralda deploy --all --env dev              # layer 0 -> 1-3 -> 4 -> build images -> 5
uv run esmeralda build images                        # test, then build and push Layer 5 images (re-tags existing envoy-gateway)
uv run esmeralda deploy --layer 5 --env dev          # workloads in dependency order, then image check
uv run esmeralda build --verify --env dev            # running digests match the expected images
uv run esmeralda release status                      # current release/prd.yaml
uv run esmeralda destroy --env dev --confirm dev     # layers 5 -> 1, never layer 0, refuses prd
```

`--dry-run` plans each unit against the deployed outputs of the units it depends on. On a fresh environment it can only plan layers 0 and 1, so deploy the first time layer by layer: `esmeralda deploy` plans every unit before applying it.

Layer 0 creates a GCS bucket for Terraform state. Once it exists, `apply` and `deploy` stop on local state for every other unit and print the `esmeralda state migrate --bucket <bucket> --write-env` command to run first (`esmeralda doctor` shows it too); see [Remote Terraform state](docs/src/1-platform-foundations/01-projects-and-finops.md#flow-a-zero-to-one-bootstrap-layer-0-bucket).

Coding agents can also inspect the workspace directly via the read-only MCP server:

```bash
uv run esmeralda mcp
```

#### 2. Using `make` Shortcuts

The root `Makefile` covers bootstrap and offline tests, and keeps short aliases for the CLI (for example `make deploy-all ENV=dev` runs `esmeralda deploy --all --env dev`):

```bash
make bootstrap                 # check uv, sync the uv workspace, install git hooks, then esmeralda doctor
make preflight ENV=dev         # shortcut for: uv run esmeralda doctor --env dev
make test-all                  # Python unit tests + Terraform validation + gateway harness
make deploy-all ENV=dev        # shortcut for: uv run esmeralda deploy --all --env dev
make test-e2e ENV=dev          # specialist, then orchestrator -> specialist through the gateway
make test-gateway ENV=dev      # probe every *.esmeralda.internal route + live query
```

Run `uv run esmeralda --help` or `make help` for the complete command reference.

---

<a id="docs"></a>
### Documentation

**Read the full documentation online: <https://google.github.io/esmeralda/>**. The source pages live in [`docs/src/`](docs/src/index.md):

* **[Overview: Architecture & Documentation](docs/src/index.md)** — Why enterprise agents stall, how Esmeralda's decoupled layers enable multi-track parallelism, and Garimpo's end-to-end request tour.
* **[1. Workloads, Catalog & Gateways (Layer 5)](docs/src/2-workloads-and-catalog/index.md)**
  * [1.1 Two Teams, Two Agents — Orchestration vs. Specialization (ADK & A2A)](docs/src/2-workloads-and-catalog/03-ai-agents-and-database.md)
  * [1.2 Wrapping Enterprise Systems as MCP Tool Servers](docs/src/2-workloads-and-catalog/02-mcp-tool-servers.md)
  * [1.3 The Private Front Door & Pluggable Gateways](docs/src/2-workloads-and-catalog/01-ingress-gateways.md)
  * [1.4 Partner API Management & Token Monetization with Apigee X](docs/src/2-workloads-and-catalog/04-apigee-partner-gateway.md)
  * [1.5 One Gateway per Hop](docs/src/2-workloads-and-catalog/05-gateway-per-hop.md)
* **[2. Governance, Identity & AgentOps (Layer 4)](docs/src/3-agentops-and-lifecycle/index.md)**
  * [2.1 Central Agent Gateway & Private PKI](docs/src/3-agentops-and-lifecycle/01-central-agent-gateway.md)
  * [2.2 Capability-Based & Semantic Governance](docs/src/3-agentops-and-lifecycle/04-capability-based-governance.md)
  * [2.3 FinOps, Telemetry & Cross-Team Chargeback](docs/src/3-agentops-and-lifecycle/03-centralized-monitoring-and-dashboards.md)
  * [2.4 Day-2 Operations with the `esmeralda` CLI & MCP Server](docs/src/3-agentops-and-lifecycle/04-operating-with-agents.md)
  * [2.5 Usage Telemetry Contract](docs/src/3-agentops-and-lifecycle/05-usage-telemetry-contract.md)
  * [2.6 Service Catalog: Teams, Callers, Targets & Policy](docs/src/3-agentops-and-lifecycle/06-service-catalog.md) & [2.7 Catalog Sources (Agent Registry, Backstage, Project Labels)](docs/src/3-agentops-and-lifecycle/07-catalog-sources.md)
* **[3. Platform Foundations (Layers 1–3)](docs/src/1-platform-foundations/index.md)**
  * [3.1 Projects, APIs & FinOps Isolation (Layer 1)](docs/src/1-platform-foundations/01-projects-and-finops.md)
  * [3.2 Private Networking, Shared VPC & DNS (Layer 2)](docs/src/1-platform-foundations/02-private-networking.md)
  * [3.3 Security, SPIFFE Identity, CMEK & Internal PKI (Layer 3)](docs/src/1-platform-foundations/03-security-iam-and-telemetry.md)
* **[4. Esmeralda Library & CLI](docs/src/4-esmeralda-library/index.md)**
  * [4.1 Developer Usage Guide](docs/src/4-esmeralda-library/guide.md) & [4.2 Package & CLI Reference](docs/src/4-esmeralda-library/reference.md)
* **[5. Multi-Cloud & Interoperability](docs/src/5-multi-cloud/index.md)**
  * [5.1 Identity Across Clouds](docs/src/5-multi-cloud/01-identity-across-clouds.md)
  * [5.2 Cross-Cloud Connectivity & Protocols](docs/src/5-multi-cloud/02-cross-cloud-connectivity.md)
  * [5.3 Unified Observability & Chargeback](docs/src/5-multi-cloud/03-unified-observability-and-chargeback.md)
  * [5.4 Bringing an Agent from Another Cloud, End to End](docs/src/5-multi-cloud/04-bringing-an-agent-from-another-cloud.md)
  * [5.5 Status & Roadmap](docs/src/5-multi-cloud/05-status-and-roadmap.md)
* **[6. Integrations & Agent Factory](docs/src/5-integrations/scion-factory.md)**
  * [6.1 Governed Agent Factory (Scion Integration)](docs/src/5-integrations/scion-factory.md) — Two-plane governance for autonomous coding agents, Apigee `llm-gateway` OIDC proxy, Envoy MCP bridge, GitHub triggers, Approved Commands, and private GKE Autopilot.
* **[7. Reference & Contributing](docs/src/contributing.md)** — [7.1 Make Targets](docs/src/reference/make-targets.md), [7.2 Contributing Guide](docs/src/contributing.md), [AGENTS.md](AGENTS.md), [`llms.txt`](docs/src/llms.txt), and [7.3 Code of Conduct](docs/src/code-of-conduct.md).

---

### Disclaimer

This is not an officially supported Google product. This project is not eligible for the [Google Open Source Software Vulnerability Rewards Program](https://bughunters.google.com/open-source-security).

Licensed under the [Apache License, Version 2.0](LICENSE).
