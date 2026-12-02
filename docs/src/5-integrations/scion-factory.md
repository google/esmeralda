---
title: "Governed Agent Factory: Scion integration with Esmeralda"
description: "Run a governed team of coding agents in Scion with team-owned agents (one identity each), Apigee llm-gateway token quotas, Envoy MCP bridge, GitHub triggers, Approved Commands, and private GKE Autopilot."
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
| **Identity, Gateway & FinOps Plane** | **Esmeralda** (`catalog/teams/<team>/factory/`, `layer-3-security`, `layer-4-governance`, `layer-5-workloads`) | One GCP service account per factory agent (`factory_identities.tf`), declared by the agent's owner team in the catalog; model access through the Apigee `llm-gateway`; internal MCP routing via Envoy (`token = "none"`) with `CallerGuard`; and `esmeralda.usage` chargeback in BigQuery under each agent's owner team. |

```mermaid
flowchart LR
    subgraph Scion["1. Execution & Workspace Plane (Scion Container)"]
        Agent["Gemini CLI Agent<br/>(lead / architect / builder / reviewer / ...)"]
        LLMProxy["llm_gateway_proxy.py<br/>(127.0.0.1:8787)<br/>OIDC ID token swap"]
        MCPProxy["mcp_oidc_proxy.py<br/>(127.0.0.1:8788)<br/>Per-service OIDC ID token"]
        Meta["Scion / GKE Metadata Server<br/>(the agent's own SA)"]
    end

    subgraph Gateways["2. Esmeralda Gateway Plane (Layer 5)"]
        EP["Internal HTTPS Entry Point<br/>(*.esmeralda.internal)"]
        Apigee["Apigee llm-gateway<br/>(VerifyJWT • LLMTokenQuota per caller)"]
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

## 2. Team-Owned Factory Agents, Identities & FinOps

Every factory agent is **declared by the team that maintains it** in the catalog, next to that team's other entries, and implemented under [`apps/factory/agents/`](../../../apps/factory/agents/esmeralda-lead/agents.md). "Factory" is only the name of the integration, not a team. Two teams matter for every run:

* **Owner team:** maintains the agent (prompts, playbook, quota). It comes from the agent's catalog declaration.
* **Paying team:** the team that runs the factory pays for the whole run tree. Each team that uses the factory has **its own Scion project** (the billing boundary), declared in its `team.yaml` (`factory: { scion_project: <slug>, short: <team code> }`), and Layer 3 ([`factory_identities.tf`](../../../infrastructure/modules/3-security/factory_identities.tf)) creates **one GCP service account per (paying team × agent)**: `fa-<team code>-<agent code>-<env>`. Its `principal_teams` row maps it to the paying team (and its default cost centre), and the `llm-gateway` records the agent name as the workload. `esmeralda factory sync` publishes, on each team project, the agent → service account mapping (`FACTORY_SA_<AGENT>`) and `ESMERALDA_BILLED_TEAM` / `ESMERALDA_BILLED_COST_CENTER`, so the lead started in a team's project dispatches every child with that team's accounts and nobody picks service accounts by hand. Each agent lists which teams may pay for it (`allowed_payers`, default: every internal team); only those get an account for it. Rejecting runs without a declared payer at the gateway is planned and **not enforced yet**.

Reports join both: the payer from the service account (`principal_teams`) and the owner from the agent name (`factory_agent_owners`, a table the `iap-egress` unit loads next to `principal_teams` in the governance dataset: `agent`, `owner_team`, `owner_cost_center`). The view `vw_factory_hourly_cost` does that join per hour: calls, tokens and estimated cost by paying team, agent, owner team and model, with an optional hourly budget alert per paying team ([2.3 FinOps](../3-agentops-and-lifecycle/03-centralized-monitoring-and-dashboards.md#5-vw_factory_hourly_cost-agent-factory-hourly-cost)).

The sample catalog declares one paying team, `esmeralda-contributors` (code `ec`, project `esmeralda-contributors`: the maintainers using the factory on Esmeralda itself), so dev has `fa-ec-lead-dev`, `fa-ec-arch-dev`, and so on. A business team would declare its own project the same way (for example `cx` with `scion_project: cx-factory`, `short: cx`, giving `fa-cx-*`). The owner teams below are fictional, to show the multi-team model.

| Agent (`apps/factory/agents/<agent>/`) | Owner team | Agent code | Declared quota | Scope |
| :--- | :--- | :--- | :--- | :--- |
| `esmeralda-lead` | `ai-coe` | `lead` | 200,000 TPM / 90 RPM | Reads the issue, plans and splits it, dispatches the other agents, reports |
| `esmeralda-architect` | `architecture` | `arch` | 80,000 TPM / 40 RPM | Solution design and checks against the Esmeralda contracts (catalog, gateways, layers); drafts only |
| `esmeralda-builder` | `platform` | `bld` | 120,000 TPM / 60 RPM | Implements one slice in its clone of the fork, runs offline checks, opens the PR on the fork |
| `esmeralda-mcp-builder` | `ai-coe` | `mcpbld` | 120,000 TPM / 60 RPM | Builds MCP servers the Garimpo way (`apps/services/_template`, catalog entry, layer-5 unit, gateway routing) |
| `esmeralda-reviewer` | `platform` | `rev` | 60,000 TPM / 30 RPM | Reviews a PR against its issue and the standards; writes a draft, never approves or merges |
| `esmeralda-security-reviewer` | `security` | `secrev` | 60,000 TPM / 30 RPM | Least privilege, threat model, public-repository hygiene and the sensitive-content guard, for PRs touching IAM, gateways or data |
| `esmeralda-dev-tester` | `platform` | `devtst` | 80,000 TPM / 40 RPM | Live `dev` tests through human-approved Scion Approved Commands; holds no credentials |

A declaration looks like this (`catalog/teams/<owner team>/factory/<agent>.yaml`):

```yaml
schema: esmeralda.catalog
schema_version: 1

kind: factory_agent
name: esmeralda-architect
description: Writes the solution design for an issue and checks it against the Esmeralda contracts.
owner_team: architecture
short: arch                    # agent code: each paying team gets fa-<team code>-arch-<env>
quota: { tokens_per_minute: 80000, requests_per_minute: 40 }
# allowed_payers: [esmeralda-contributors]   # optional: default every internal team
runtime:
  scion:
    template: apps/factory/agents/esmeralda-architect
```

`esmeralda catalog resolve` compiles the declarations into `catalog/.resolved/<env>.json`: `factory_agents` (owner team and cost centres, code, quota, explicit `allowed_payers`, template), `factory_identities` (one entry per `<team>/<agent>`: paying team, agent, owner team, service account id) and `factory_projects` (each team project with its billed team, default cost centre and agent → service account id), all empty unless the environment turns the factory on (`policy: { factory: { enabled: true } }` in `catalog/environments/<env>.yaml`, which `make test-guards` keeps equal to `"scion"` in `integrations.enabled`). Layer 3, the `llm-gateway` unit (allowed callers, workload = agent name), the `iap-egress` unit (`principal_teams`, `factory_agent_owners`) and `esmeralda factory` read that file, so adding an agent is one catalog file plus its template directory, and adding a paying team is one `factory` block in its `team.yaml`. Guard tests fail when an agent directory and its declaration don't match, when an owner team doesn't exist, or when a (team × agent) service account id is over 30 characters or not unique. The quotas are declared and compiled; the `llm-gateway` still applies one token quota per verified caller.

The codes keep every id within GCP's 30-character limit (team code up to 6 characters, agent code up to 8; the resolver checks the full id per environment). The four agents of the first release also keep their earlier per-agent accounts (`legacy_service_account_id`: `sa-factory-{lead,builder,reviewer,dev-tester}-<env>`, billed to the owner team) until the hub cutover; `moved` blocks carried their Terraform addresses over, so live environments never recreated them.

All agents share the [`esmeralda-rules`](../../../apps/factory/agents/_shared/skills/esmeralda-rules/SKILL.md) skill, which enforces public-repository hygiene, `uv run --frozen`, and verification gates.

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
      service_account_id = "<hub-sa-account>" # layer 3 creates it; serviceAccountTokenCreator on each agent SA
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
  }
}
```

With it on, layer 1 creates the factory project (`<prefix>-factory-<suffix>`), layer 2 attaches it to the Shared VPC (subnet, Cloud Run service agent `compute.networkUser`, hub firewall rule), layer 3 creates one service account per (paying team × agent) in that project **and the hub's own service account** (`service_account_id`, with `serviceAccountTokenCreator` on each of them, logging/monitoring/trace writer and repository-scoped Artifact Registry reader; no Vertex AI or IAM admin role), the Apigee `llm-gateway` unit adds the agent accounts to `allowed_callers` and records each as the workload `<agent name>`, the `iap-egress` unit loads their `principal_teams` rows (paying team) and `factory_agent_owners`, and, with `hub.vm.enabled`, the layer-5 unit `factories/scion-hub` creates the hub VM and its Cloud Run IAP proxy ([`scion-hub-vm`](../../../infrastructure/modules/5-workloads/factories/scion-hub-vm/README.md)). Because the hub account is a Terraform resource, a fresh environment applies `layer-1-projects` → `layer-2-networking` → `layer-3-security` → `llm-gateway` → `iap-egress` → `factories/scion-hub` in one pass. Who may open the hub through IAP (and its admins) comes from `ESMERALDA_FACTORY_HUB_MEMBERS` (`user:<email>,group:<email>`) in the user-local env file, never from the repository. The catalog switch must match (`make test-guards` fails when `scion` is enabled without `policy: { factory: { enabled: true } }` in `catalog/environments/<env>.yaml`, or the reverse). Then `esmeralda factory sync` ([below](#sync-the-hub-from-the-catalog)) registers and verifies each team's accounts on its Scion project, publishes the agent → service account mapping, and puts the project in **Assign** mode with the team's lead account as default.

---

## 3. Repository Components

| Path | What Lives There |
| :--- | :--- |
| [`apps/harnesses/scion-gemini-cli/`](../../../apps/harnesses/scion-gemini-cli/README.md) | Custom Scion Gemini CLI container image wrapping `sciontool init --` with an auto-starting localhost auth-swap proxy (`llm_gateway_proxy.py` on `127.0.0.1:8787`) that swaps OAuth2 tokens for cached Google OIDC ID tokens (`format=full`) and streams SSE responses through Apigee `llm-gateway`. Built with the pinned Scion release's image chain by `uv run --frozen esmeralda build scion` (`.cloudbuild/scion-gemini-cli.yaml`, plus `.cloudbuild/scion-hub-iap-proxy.yaml` for the hub's proxy). |
| [`infrastructure/modules/5-workloads/factories/scion-hub-vm/`](../../../infrastructure/modules/5-workloads/factories/scion-hub-vm/README.md) | Terraform module for the single-node hub (`runtime = "vm"`): Shielded VM with no external IP and a separate data disk, checksum-verified pinned Scion release, IAP proxy auth, digest-pinned harness image, and the Cloud Run IAP proxy. Live unit `layer-5-workloads/factories/scion-hub`. |
| [`apps/factory/agents/`](../../../apps/factory/agents/esmeralda-lead/agents.md) | One directory per factory agent (`scion-agent.yaml`, `system-prompt.md`, `agents.md`), each declared by its owner team in `catalog/teams/<team>/factory/<agent>.yaml`, plus the shared [`esmeralda-rules`](../../../apps/factory/agents/_shared/skills/esmeralda-rules/SKILL.md) skill in `_shared/skills/`. |
| [`packages/esmeralda/src/esmeralda/ops/factory.py`](../../../packages/esmeralda/src/esmeralda/ops/factory.py) | `esmeralda factory status \| sync \| start`: reads the catalog's `factory_agents` and `factory_projects` and the hub's Terraform outputs, reports drift per team Scion project, and syncs it idempotently (env vars, billed team, agent → service account mapping, service account registration, Assign mode, the `esmeralda-rules` skill, one template per agent). Never starts agents, except `start` (one run). Hub REST client in [`ops/scion_hub.py`](../../../packages/esmeralda/src/esmeralda/ops/scion_hub.py). |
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
   * Create each team's Scion project (the slug in its `team.yaml` `factory.scion_project`); `esmeralda factory status` lists the missing ones.
   * Point the Hub/broker `gemini-cli` harness-config `image` field at `localhost/scion/scion-gemini-cli-esmeralda:latest` and mount your environment's internal Root CA at `/etc/esmeralda/internal-ca.pem:ro`.
3. **Sync the team projects from the catalog** with `esmeralda factory` (next section).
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
     * *Harness-config restart note (`v0.4.0-preview.5`):* Restarting `scion-hub` re-syncs the global `gemini-cli` harness-config alias (`medium`) back to `gemini-3.6-flash`; keep `model: gemini-3.7-flash` explicitly set in agent templates (`scion-agent.yaml`) and update **Hub Resources → Harness Configs → `gemini-cli` → `config.yaml`** if agents launch without an explicit template model.
     * See [`integrations/scion/approved-commands/README.md`](../../../integrations/scion/approved-commands/README.md) for the full policy and workflow.

For every step from an empty environment to a working hub (apply order, Shared VPC changes to the installer, image and Hub UI gotchas, verification and teardown), follow the **[6.2 Scion-on-VM Bootstrap Runbook](scion-bootstrap-runbook.md)**.

### Sync the hub from the catalog

`esmeralda factory` keeps every team Scion project equal to the catalog. It reads the hub URL, VM and factory project from the Terraform outputs (`factories/scion-hub`, `layer-1-projects`), never from the repository:

```bash
uv run --frozen esmeralda factory status --env dev
uv run --frozen esmeralda factory sync --env dev --dry-run
uv run --frozen esmeralda factory sync --env dev
```

* **`status`** shows hub health, who you are on the hub, and per team project the drift: the project missing, env vars missing or outdated, service accounts not registered or not verified, settings, the `esmeralda-rules` skill not published or not auto-injected, templates missing or outdated (file by file), or a stored `GITHUB_TOKEN` secret. Items marked `[manual]` need the hub UI. Exit `3` when anything drifts.
* **`sync`** fixes the rest, per project: the model gateway env vars (`GOOGLE_GENAI_USE_VERTEXAI`, `GOOGLE_VERTEX_BASE_URL`, `GOOGLE_CLOUD_PROJECT` = the layer-1 CX agents project, `GOOGLE_CLOUD_LOCATION=global`, `NODE_EXTRA_CA_CERTS`), `ESMERALDA_BILLED_TEAM` / `ESMERALDA_BILLED_COST_CENTER`, `FACTORY_SA_<AGENT>` (that team's account for each agent), registration and verification of those accounts, **Assign** mode with the team's lead account as default and `defaultHarnessConfig=gemini-cli`, the skill (published as `--skill-version`, default `1.1.0`, and auto-injected) and one template per agent (`tests/` stays in the repository). It is idempotent, never starts agents, and `--team <team>` limits it to one team. `--dry-run --offline` prints the desired state without contacting the hub.
* **`start`** starts one run in a team's project as that team's service account for the agent, labelled with the team, agent and issue, and prints its link: `uv run --frozen esmeralda factory start --env dev --team esmeralda-contributors --agent esmeralda-lead --issue 123` (the lead gets agent role `full`, so it can dispatch children; add `--dry-run` to see the request first).

How the CLI reaches the IAP-protected hub (`--auth`, default `auto`):

| Mode | Hub identity | Needs (user-local env file `~/.config/esmeralda/env`, never the repository) |
|---|---|---|
| `tunnel` | the user who created the Scion token | `ESMERALDA_SCION_HUB_TOKEN`: a Scion User Access Token (create it in the hub UI). The CLI opens an SSH port forward through IAP to the VM's `127.0.0.1:8080` (`gcloud compute ssh --tunnel-through-iap`), so you need IAP TCP forwarding and OS Login on the VM |
| `iap` | you, through IAP (no Scion token) | `ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_ID` / `_SECRET`: a desktop OAuth client that the hub proxy's IAP settings allow as a programmatic client. The first run signs you in through the browser and caches a refresh token in `~/.config/esmeralda/` (mode 0600) |
| `token` | the token's user | `ESMERALDA_SCION_HUB_TOKEN` and `--hub-url` for a hub reachable without IAP (for example on the VM itself) |

`auto` picks `iap` when its client is configured, else `tunnel`. A Scion token cannot register GCP service accounts (the hub keeps that for interactive admin sessions): with `tunnel` or `token`, `sync` reports those items as failed with the UI path (**Project Settings → GCP Service Accounts**), and they sync on the next run once registered. Tokens are never printed.

### Issue-driven loop (upstream issue → fork PR)

Once the GitHub App is installed on your fork and bound to a Scion project created from that fork, a human can run the first end-to-end loop by hand from the Hub UI, with no webhooks or schedules:

1. Pick an issue on the public upstream repository (`ESMERALDA_UPSTREAM_REPO`, default `google/esmeralda` in the templates).
2. Start **`esmeralda-builder`** for a small issue (task: `Implement upstream issue #<N> ...`) or **`esmeralda-lead`** for a bigger one. The builder reads the issue read-only, implements it in its clone of the fork, runs the offline checks, pushes `scion/<agent>-<N>` to the fork with the short-lived GitHub App installation token, and opens a PR on the fork against `main` that links the upstream issue. The lead plans the issue (calling `esmeralda-architect` first for design-heavy issues) and starts one child per slice with `scion start -t <agent> --service-account "$FACTORY_SA_<AGENT>" --role baseline` from inside its container, adding `esmeralda-security-reviewer` for PRs touching IAM, gateways or data and `esmeralda-mcp-builder` for MCP servers; this needs the lead to run with agent role `full` (Scion `v0.4.0-preview.5`, no experiment flag), otherwise it prints ready-to-paste tasks instead.
3. Optionally start **`esmeralda-reviewer`** on the fork PR for a review draft (it never posts, approves, or merges).
4. Merging on the fork and opening the upstream PR stay human steps. Each agent's model usage shows up in BigQuery billed to the team whose project ran it (`vw_usage_billable.billed_team`, workload = agent name), because each agent runs as that team's own service account for it; join `factory_agent_owners` on the agent name for the owner team.

How the lead keeps the loop cheap and visible:

* **Slices follow the issue's real asks.** It reads the body and every comment, makes one slice per concrete deliverable, and writes acceptance tests that fail on current `main`; a slice whose acceptance already passes is never dispatched. Each child's `scion start` task names the deliverable, the files it owns, the acceptance tests and the "do not" rules.
* **No polling.** After dispatching it signals `sciontool status blocked` and ends its turn; the hub wakes it with each child's notifications (input needed, completed, limits exceeded). It never loops on `scion look` / `scion list`.
* **Checked approvals.** gemini-cli asks to confirm shell commands that reuse arguments from earlier tool output, even in yolo mode. The lead reads the exact command and approves only read-only or in-workspace toolchain commands; anything touching credentials, pushing elsewhere than the fork branch or reaching other hosts goes to the human.
* **Status in the chat.** The plan, each slice's status and the final report go to one hub conversation (`scion message conv:<id>`), which is what the hub UI shows.
* **Run limits** in each `scion-agent.yaml`: `max_turns: 0` (off: a factory agent works through one long task turn), `max_duration` as the real bound (lead 3h, builders 60m, reviewers and architect 45m, dev tester 2h), and `max_model_calls` (lead 600, builders 400, reviewers and architect 250, dev tester 150). The model-call counts are inflated about 2.5× today, because `sciontool` counts every `AfterModel` hook event and gemini-cli sends several per request. Builders don't install toolchains (they are in the harness image), run the narrowest tests first and push a WIP commit early, so partial work survives a limit stop.

The Hub UI steps (project creation, installation binding, per-agent service accounts, agent roles) and ready-made task texts are in [`integrations/scion/README.md`](../../../integrations/scion/README.md).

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
uv run --frozen --package esmeralda --extra dev pytest packages/esmeralda/tests/test_factory.py
```

---

**Next:** For the generated Make target reference and contribution workflow, continue to **[7.1 Make Targets](../reference/make-targets.md)**.
