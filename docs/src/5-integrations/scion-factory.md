---
title: "Governed Agent Factory: Scion integration with Esmeralda"
description: "Run a governed team of coding agents in Scion with Esmeralda per-role identities, Apigee llm-gateway token quotas, Envoy MCP bridge, GitHub triggers, Approved Commands, and private GKE Autopilot."
---

# 6.1 Governed Agent Factory (Scion Integration)

Running autonomous coding agents against an enterprise repository introduces the same production governance questions as customer-facing AI agents: *which identity is calling the model, how many tokens can each role spend, how do agents reach internal MCP servers without static keys, and how do humans gate live deployments?*

Esmeralda integrates with **[Scion](https://github.com/GoogleCloudPlatform/scion)** to form a **Governed Agent Factory**. Rather than building a second governance stack for developer-facing coding agents, Scion agents reuse Esmeralda's existing **Apigee `llm-gateway`**, **Envoy-for-MCP adapter**, **Layer 3 IAM identities**, **Service Catalog**, and **BigQuery `esmeralda.usage` FinOps views**.

---

## 1. Two-Plane Governance Model

The integration separates responsibilities into two clean planes:

| Plane | Owned By | Responsibilities |
| :--- | :--- | :--- |
| **Execution & Workspace Plane** | **Scion** (`integrations/scion/`) | Isolated per-agent containers, git clone-per-agent workspaces, fail-closed GCP identity injection (`assign` mode, `Block` default), least-privilege GitHub App event/schedule triggers, and human-in-the-loop **Approved Commands** (`hub.command_requests`) over Conduit. |
| **Identity, Gateway & FinOps Plane** | **Esmeralda** (`catalog/teams/factory/`, `layer-3-security`, `layer-4-governance`, `layer-5-workloads`) | Dedicated per-role GCP service accounts (`factory_identities.tf`), per-role LLM token quota tiers via Apigee `llm-gateway`, internal MCP routing via Envoy (`token = "none"`) with `CallerGuard`, and unified `esmeralda.usage` chargeback in BigQuery under team `factory` (`cc-platform-factory`). |

```mermaid
flowchart LR
    subgraph Scion["1. Execution & Workspace Plane (Scion Container)"]
        Agent["Gemini CLI Agent<br/>(builder / reviewer / lead / dev-tester)"]
        LLMProxy["llm_gateway_proxy.py<br/>(127.0.0.1:8787)<br/>OIDC ID token swap"]
        MCPProxy["mcp_oidc_proxy.py<br/>(127.0.0.1:8788)<br/>Per-service OIDC ID token"]
        Meta["Scion / GKE Metadata Server<br/>(Per-role Factory SA)"]
    end

    subgraph Gateways["2. Esmeralda Gateway Plane (Layer 5)"]
        EP["Internal HTTPS Entry Point<br/>(*.esmeralda.internal)"]
        Apigee["Apigee llm-gateway<br/>(VerifyJWT • Per-Role LLMTokenQuota)"]
        Envoy["Envoy Gateway Adapter<br/>(token = none • usage.lua)"]
    end

    subgraph Backends["3. Models, Tools & FinOps (Layers 4 & 5)"]
        Vertex["Vertex AI<br/>(Gemini 3.7 Flash)"]
        MCP["Cloud Run MCP Servers<br/>(IAM Invoker + CallerGuard)"]
        BQ[("BigQuery FinOps Hub<br/>esmeralda.usage -> vw_monthly_agent_chargeback")]
    end

    Agent -->|"GOOGLE_VERTEX_BASE_URL"| LLMProxy
    Agent -->|"mcpServers httpUrl"| MCPProxy
    LLMProxy -.->|"Mint OIDC token"| Meta
    MCPProxy -.->|"Mint OIDC token"| Meta

    LLMProxy -->|"HTTPS + OIDC Bearer"| EP
    MCPProxy -->|"HTTPS + OIDC Bearer"| EP

    EP -->|"apigee.esmeralda.internal/llm"| Apigee
    EP -->|"<svc>.esmeralda.internal/mcp"| Envoy

    Apigee -->|"Authorized + metered"| Vertex
    Envoy -->|"Original agent SA token"| MCP

    Apigee -.->|"esmeralda.usage"| BQ
    Envoy -.->|"esmeralda.usage"| BQ
    MCP -.->|"esmeralda.usage"| BQ
```

---

## 2. Factory Roles, Identities & FinOps Quotas

Esmeralda models the agent factory as a first-class team (`factory`, cost center `cc-platform-factory`) in [`catalog/teams/factory/`](../../../catalog/teams/factory/team.yaml) and provisions four dedicated per-role service accounts in Layer 3 ([`infrastructure/modules/3-security/factory_identities.tf`](../../../infrastructure/modules/3-security/factory_identities.tf)) when `"scion"` is in `integrations.enabled` (see [Turning the integration on](#turning-the-integration-on-integrations-in-envyaml)).

| Role Template | Catalog Caller | Layer 3 Identity Output | LLM Quota Tier (`factory-llm.yaml`) | Scope |
| :--- | :--- | :--- | :--- | :--- |
| `esmeralda-builder` | `esmeralda-builder` | `factory_builder_sa_email` | 120,000 TPM / 60 RPM | Implements one issue in an isolated clone, runs offline tests and guards |
| `esmeralda-reviewer` | `esmeralda-reviewer` | `factory_reviewer_sa_email` | 60,000 TPM / 30 RPM | Reviews PR diffs, runs offline checks, drafts review comments (never approves or merges) |
| `esmeralda-lead` | `esmeralda-lead` | `factory_lead_sa_email` | 200,000 TPM / 90 RPM | Triage, task decomposition, and wave-ordered dispatch |
| `esmeralda-dev-tester` | `esmeralda-dev-tester` | `factory_dev_tester_sa_email` | 80,000 TPM / 40 RPM | Live `dev` validation via human-approved Scion Approved Commands (no direct deploy credentials) |

All four templates share the [`esmeralda-rules`](../../../integrations/scion/skills/esmeralda-rules/SKILL.md) skill, which enforces public-repository hygiene, `uv run --frozen`, and verification gates.

> [!NOTE]
> [`catalog/teams/factory/models/factory-llm.yaml`](../../../catalog/teams/factory/models/factory-llm.yaml) defaults to `example: true` so environments without the Scion integration have zero enforcement or `.resolved/<env>.json` diff. When enabling the factory in an environment, set `example: false` in `catalog/environments/<env>.yaml` and re-run `uv run esmeralda catalog resolve --env <env> --write`.

### Turning the integration on (`integrations` in `env.yaml`)

One switch per environment, shaped like `gateways.enabled`: the integration is on when `"scion"` is listed in `integrations.enabled` in `infrastructure/live/<env>/env.yaml` (`prd` ships with `enabled = []`). The `scion` block keeps the same shape in every environment:

```hcl
integrations = {
  enabled = ["scion"]
  scion = {
    runtime     = "vm"            # "vm" (single-node hub) | "gke" (not wired yet: the plan fails)
    subnet_cidr = "<factory-subnet-cidr>"  # free /24 on the Shared VPC for the factory subnet
    hub = {
      network_tag        = "<hub-vm-tag>"     # the Cloud Run IAP proxy reaches the hub VM on tcp:8080
      service_account_id = "<hub-sa-account>" # layer 3 creates it; serviceAccountTokenCreator on each role SA
      vm = {                                  # the Terraform-managed hub VM (layer-5 unit factories/scion-hub)
        enabled       = true
        name          = "<hub-name>"          # VM scion-hub-<hub-name>, proxy scion-hub-<hub-name>-iap-proxy
        zone          = "<zone>"
        machine_type  = "e2-standard-4"
        boot_disk_gb  = 50
        data_disk_gb  = 200                   # /home/scion: hub.db, workspaces (survives a VM replacement)
        scion_version = "v0.4.0-preview.5"    # pinned release, checked against its SHA256SUMS
        scion_sha256  = "<sha256 of scion-linux-amd64.tar.gz>"
        harness_image = "scion-gemini-cli"    # built by `esmeralda build scion`, deployed by digest
        proxy_image   = "scion-hub-iap-proxy"
      }
    }
    roles = ["builder", "reviewer", "lead", "dev-tester"]
  }
}
```

With it on, layer 1 creates the factory project (`<prefix>-factory-<suffix>`), layer 2 attaches it to the Shared VPC (subnet, Cloud Run service agent `compute.networkUser`, hub firewall rule), layer 3 creates one service account per role in that project **and the hub's own service account** (`service_account_id`, with `serviceAccountTokenCreator` on each role account, logging/monitoring/trace writer and repository-scoped Artifact Registry reader; no Vertex AI or IAM admin role), the Apigee `llm-gateway` unit adds the role accounts to `allowed_callers` and records each as the workload `esmeralda-<role>`, and, with `hub.vm.enabled`, the layer-5 unit `factories/scion-hub` creates the hub VM and its Cloud Run IAP proxy ([`scion-hub-vm`](../../../infrastructure/modules/5-workloads/factories/scion-hub-vm/README.md)). Because the hub account is a Terraform resource, a fresh environment applies `layer-1-projects` → `layer-2-networking` → `layer-3-security` → `llm-gateway` → `iap-egress` → `factories/scion-hub` in one pass. Who may open the hub through IAP (and its admins) comes from `ESMERALDA_FACTORY_HUB_MEMBERS` (`user:<email>,group:<email>`) in the user-local env file, never from the repository. The catalog override above must match the switch (`make test-guards` fails when `scion` is enabled without `factory-llm: { example: false }`, or the reverse). Point the hub's project default service account at a role account (for example the builder's) in **Assign** mode.

---

## 3. Repository Components

| Path | What Lives There |
| :--- | :--- |
| [`apps/harnesses/scion-gemini-cli/`](../../../apps/harnesses/scion-gemini-cli/README.md) | Custom Scion Gemini CLI container image wrapping `sciontool init --` with an auto-starting localhost auth-swap proxy (`llm_gateway_proxy.py` on `127.0.0.1:8787`) that swaps OAuth2 tokens for cached Google OIDC ID tokens (`format=full`) and streams SSE responses through Apigee `llm-gateway`. Built with the pinned Scion release's image chain by `uv run --frozen esmeralda build scion` (`.cloudbuild/scion-gemini-cli.yaml`, plus `.cloudbuild/scion-hub-iap-proxy.yaml` for the hub's proxy). |
| [`infrastructure/modules/5-workloads/factories/scion-hub-vm/`](../../../infrastructure/modules/5-workloads/factories/scion-hub-vm/README.md) | Terraform module for the single-node hub (`runtime = "vm"`): Shielded VM with no external IP and a separate data disk, checksum-verified pinned Scion release, IAP proxy auth, digest-pinned harness image, and the Cloud Run IAP proxy. Live unit `layer-5-workloads/factories/scion-hub`. |
| [`integrations/scion/skills/esmeralda-rules/`](../../../integrations/scion/skills/esmeralda-rules/SKILL.md) | Shared engineering and public-repo safety skill published to the Scion Hub Skill Bank. |
| [`integrations/scion/templates/`](../../../integrations/scion/README.md) | Declarative role templates (`esmeralda-builder`, `esmeralda-reviewer`, `esmeralda-lead`, `esmeralda-dev-tester`), each with `scion-agent.yaml`, `system-prompt.md`, and `agents.md`. |
| [`integrations/scion/scripts/sync_hub.py`](../../../integrations/scion/scripts/sync_hub.py) | Idempotent Hub sync script (`--dry-run` supported) that syncs project environment variables, the `esmeralda-rules` skill, and role templates without starting agents. |
| [`integrations/scion/mcp/`](../../../integrations/scion/mcp/README.md) | Zero-dependency Python localhost proxy (`mcp_oidc_proxy.py` on `127.0.0.1:8788`) bridging Gemini CLI Streamable HTTP MCP calls to Esmeralda's Envoy gateway adapter (`token = "none"`) with per-service OIDC ID tokens, `X-Esmeralda-Billed-Team`, and `X-Esmeralda-Cost-Center` headers—zero Apigee dependency for internal MCPs. |
| [`integrations/scion/triggers/`](../../../integrations/scion/triggers/README.md) | Least-privilege GitHub App setup guide, declarative event triggers (`issue-labeled-builder.yaml`, `pr-opened-reviewer.yaml`), recurring schedule (`weekly-docs-auditor.yaml`), and offline schema/safety validator (`validate_triggers.py`). |
| [`integrations/scion/approved-commands/`](../../../integrations/scion/approved-commands/README.md) | Scion `hub.command_requests` workflow and declarative command contract (`policy.yaml`) so `esmeralda-dev-tester` proposes `dev` `build`/`apply`/`verify` commands for interactive human approval (never holding `dev` or `prd` credentials). |
| [`infrastructure/modules/5-workloads/factories/scion-gke/`](../../../infrastructure/modules/5-workloads/factories/scion-gke/README.md) | Terraform module provisioning a private GKE Autopilot cluster on Esmeralda's Shared VPC with per-role Workload Identity bindings and reference `gvisor` + Envoy sidecar + Dataplane V2 `NetworkPolicy` manifests. |

---

## 4. Live Single-Node VM Setup

For a single-node Scion Hub (`v0.4.0-preview.5+`) running inside or connected to your Esmeralda VPC:

1. **Build the Esmeralda harness image** (locally with Docker, or in Cloud Build via `.cloudbuild/scion-gemini-cli.yaml`):
   ```bash
   docker build \
     --build-arg BASE_IMAGE=localhost/scion/scion-gemini-cli:latest \
     -t localhost/scion/scion-gemini-cli-esmeralda:latest \
     apps/harnesses/scion-gemini-cli
   ```
2. **Configure fail-closed Hub defaults in the Scion Web UI** (full steps in [`integrations/scion/README.md`](../../../integrations/scion/README.md)):
   * Set **Default GCP Identity Mode** to **`Block`** (never `Passthrough`).
   * Set **Default Harness Config** to **`gemini-cli`** and **Default Model** to **`gemini-3.7-flash`**.
   * Register and verify the factory GCP service account in **Project Settings → Project Resources → GCP Service Accounts**, then enable **`Assign Service Account`** mode on the project.
   * Point the Hub/broker `gemini-cli` harness-config `image` field at `localhost/scion/scion-gemini-cli-esmeralda:latest` and mount your environment's internal Root CA at `/etc/esmeralda/internal-ca.pem:ro`.
3. **Sync skills, env vars, and templates declaratively** (`--dry-run` first):
   ```bash
   python3 integrations/scion/scripts/sync_hub.py \
     --hub http://127.0.0.1:8080 \
     --project esmeralda \
     --vertex-project <your-vertex-gcp-project-id> \
     --service-account <factory-agent-sa>@<factory-gcp-project-id>.iam.gserviceaccount.com \
     --dry-run
   ```
4. **Optional — Enable internal MCP tools via Envoy:** run `python3 integrations/scion/mcp/mcp_oidc_proxy.py` inside the container and point Gemini CLI `mcpServers` at `http://127.0.0.1:8788/<service>/mcp` (see [`integrations/scion/mcp/README.md`](../../../integrations/scion/mcp/README.md)).
5. **Optional — Enable GitHub App, triggers & Approved Commands:**
   * **GitHub App (short-lived installation tokens):** Create a least-privilege GitHub App (Contents RW, Pull requests RW, Issues RW, Metadata RO — zero admin/merge permissions) with Setup URL `https://<your-hub-url>/github-app/setup` and generate a `.pem` private key. In Scion Hub **Server Config → GitHub App**, enter the **App ID**, paste the **Private Key (PEM)**, set **Public Installation URL** to `https://github.com/apps/<your-app-slug>/installations/new`, save, delete the local `.pem`, and restart `scion-hub` once so the token minter attaches. Then install the App interactively in GitHub on your target repository (or a personal fork first if your GitHub organization requires admin approval for App installs) — the Setup URL redirects back to Scion Hub, or click **Discover from GitHub** under **Installations**. *(Note: live webhook triggers behind Cloud Run IAP require a dedicated non-IAP webhook ingress forwarding only `POST /api/v1/webhooks/github` with HMAC-SHA256 verification; see [`integrations/scion/triggers/README.md`](../../../integrations/scion/triggers/README.md).)*
   * **Approved Commands (`esmeralda-dev-tester`):** Enable `hub.conduit`, `hub.exec_containers`, and `hub.command_requests`, start a personal `shell` execution container (`dev-exec`, one per human approver — never shared across users), register it under **Profile → Agent Executions** (`scion exec-container set dev-exec`), and authenticate inside it with `gcloud auth application-default login --no-launch-browser`.
     * *Current single-node VM workaround (`v0.4.0-preview.5`):* Because the Scion web terminal captures tmux pane borders (`│`) on `Shift`-drag and drops leading characters on `Ctrl+V` paste, run the one-time `gcloud` login from a native workstation terminal over IAP SSH (note the trailing `-- -t` to allocate a PTY for `docker exec -it`), and optionally set the ADC quota project:
       ```bash
       gcloud compute ssh <hub-vm> --zone=<zone> --project=<factory-project-id> --tunnel-through-iap \
         --command="sudo docker exec -it -u scion <project>--dev-exec gcloud auth application-default login --no-launch-browser" -- -t
       gcloud compute ssh <hub-vm> --zone=<zone> --project=<factory-project-id> --tunnel-through-iap \
         --command="sudo docker exec -u scion <project>--dev-exec gcloud auth application-default set-quota-project <governance-project-id>"
       ```
     * *Harness-config restart note (`v0.4.0-preview.5`):* Restarting `scion-hub` re-syncs the global `gemini-cli` harness-config alias (`medium`) back to `gemini-3.6-flash`; keep `model: gemini-3.7-flash` explicitly set in role templates (`scion-agent.yaml`) and update **Hub Resources → Harness Configs → `gemini-cli` → `config.yaml`** if agents launch without an explicit template model.
     * See [`integrations/scion/approved-commands/README.md`](../../../integrations/scion/approved-commands/README.md) for the full policy and workflow.

For every step from an empty environment to a working hub (apply order, Shared VPC changes to the installer, image and Hub UI gotchas, verification and teardown), follow the **[6.2 Scion-on-VM Bootstrap Runbook](scion-bootstrap-runbook.md)**.

### Issue-driven loop (upstream issue → fork PR)

Once the GitHub App is installed on your fork and bound to a Scion project created from that fork, a human can run the first end-to-end loop by hand from the Hub UI, with no webhooks or schedules:

1. Pick an issue on the public upstream repository (`ESMERALDA_UPSTREAM_REPO`, default `google/esmeralda` in the templates).
2. Start **`esmeralda-builder`** for a small issue (task: `Implement upstream issue #<N> ...`) or **`esmeralda-lead`** for a bigger one. The builder reads the issue read-only, implements it in its clone of the fork, runs the offline checks, pushes `scion/<agent>-<N>` to the fork with the short-lived GitHub App installation token, and opens a PR on the fork against `main` that links the upstream issue. The lead plans the issue and starts one builder per slice with `scion start -t esmeralda-builder --role baseline` from inside its container; this needs the lead to run with agent role `full` (Scion `v0.4.0-preview.5`, no experiment flag), otherwise it prints ready-to-paste builder tasks instead.
3. Optionally start **`esmeralda-reviewer`** on the fork PR for a review draft (it never posts, approves, or merges).
4. Merging on the fork and opening the upstream PR stay human steps. Per-role cost shows up in BigQuery under team `factory` (`vw_monthly_agent_chargeback`) when each role runs with its own service account.

The Hub UI steps (project creation, installation binding, per-role service accounts, agent roles) and ready-made task texts are in [`integrations/scion/README.md`](../../../integrations/scion/README.md).

---

## 5. Target Production Architecture: Private GKE Autopilot + Agent Engine

For multi-tenant production factories, [`infrastructure/modules/5-workloads/factories/scion-gke/`](../../../infrastructure/modules/5-workloads/factories/scion-gke/README.md) moves Scion container execution onto a private **GKE Autopilot** cluster attached to Esmeralda's Shared VPC—running cleanly alongside Esmeralda's customer-facing agents on **Vertex AI Agent Engine (Agent Runtime)**:

* **Private GKE Autopilot (`google_container_cluster.scion`)**: private nodes (`enable_private_nodes = true`, zero external node IPs), Shielded GKE Nodes, Dataplane V2 (`NetworkPolicy` enforcement), Kubernetes Gateway API, and Secret Manager CSI provider.
* **Per-role Workload Identity (`roles/iam.workloadIdentityUser`)**: binds each Kubernetes ServiceAccount (`scion-agents/scion-<role>`) strictly to its corresponding factory GCP Service Account (`builder`, `reviewer`, `lead`, `dev-tester`)—never a project-wide binding.
* **Sandboxed Pods + Native Envoy Sidecar (`manifests/envoy-mcp-sidecar.yaml`)**: coding agent Pods run with `runtimeClassName: gvisor` (GKE Sandbox) and an `initContainers` (`restartPolicy: Always`) loopback Envoy sidecar (`127.0.0.1:15001`) using `envoy.filters.http.gcp_authn` to forward `/llm` to Apigee `llm-gateway` and `/mcp/` to Esmeralda's internal entry point.
* **Egress Lockdown (`NetworkPolicy`)**: restricts Pod egress exclusively to DNS, the GKE Metadata Server, and Esmeralda's internal entry point IP (`uv run esmeralda status --env <env> --unit layer-2-networking --output entrypoint_address`).
* **Digest-Pinned Harness Builds**: `.cloudbuild/scion-gemini-cli.yaml` builds and pushes the harness image to the Layer 0 Artifact Registry so Pods deploy by immutable `@sha256:<digest>`.

---

## 6. Offline Validation

All Scion integration components ship with offline unit tests that require no live Scion Hub or GCP credentials:

```bash
uv run --frozen pytest apps/harnesses/scion-gemini-cli/test_llm_gateway_proxy.py
uv run --frozen pytest integrations/scion/mcp/test_mcp_oidc_proxy.py
uv run --frozen pytest integrations/scion/triggers/validate_triggers.py
uv run --frozen pytest tests/security/test_factory_identities.py
```

---

**Next:** For the generated Make target reference and contribution workflow, continue to **[7.1 Make Targets](../reference/make-targets.md)**.
