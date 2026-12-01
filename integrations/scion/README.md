# Esmeralda + Scion Governed Agent Factory

Declarative [Scion](https://github.com/GoogleCloudPlatform/scion) configuration for running a governed team of coding agents against the Esmeralda repository.

Every agent runs inside an isolated Scion container with:

- **One GCP identity per (team × agent) (`assign` mode):** in a team's Scion project each factory agent runs as that team's own service account for it (`fa-<team code>-<agent code>-<env>`, created by layer 3 from the catalog) via Scion's metadata server emulation — no static keys, no host-VM passthrough.
- **Team-owned agents:** each agent is declared by the team that maintains it in `catalog/teams/<team>/factory/<agent>.yaml` (owner team, service account id, quota, allowed payers, template) and implemented in `apps/factory/agents/<agent>/`. "Factory" is the integration, not a team.
- **One Scion project per team:** a team's project (`factory: { scion_project, short }` in its `team.yaml`) is the billing boundary: the team pays for every run there (the sample catalog declares `esmeralda-contributors`; a business team such as `cx` would declare `cx-factory`).
- **Governed model traffic:** Gemini CLI routes Vertex AI requests through Esmeralda's Apigee `llm-gateway` (`GOOGLE_VERTEX_BASE_URL`), enforcing caller identity, token quotas per verified caller, and chargeback attribution to each agent's owner team.
- **Shared engineering guardrails:** the `esmeralda-rules` skill (`apps/factory/agents/_shared/skills/`) is published to the Hub Skill Bank and attached to every agent template.
- **Human-in-the-loop gates:** upstream is read-only; a builder writes only a `scion/<agent>-<issue>` branch and a pull request on the project's own repository (a fork) with the GitHub App installation token, and nothing is merged or deployed to live environments without human approval.

## Directory Layout

This folder holds only the integration plumbing; the agents live with the other applications.

```text
catalog/teams/<team>/factory/<agent>.yaml  # declaration: owner team, SA id, quota, allowed payers, template
catalog/teams/<team>/team.yaml             # optional factory: {scion_project, short}: the team's own Scion project
apps/factory/agents/
├── _shared/skills/esmeralda-rules/        # shared public-repo & verification rules (owner: platform)
├── esmeralda-lead/                        # plans an issue, dispatches the other agents (owner: ai-coe)
├── esmeralda-architect/                   # solution design, contract checks (owner: architecture)
├── esmeralda-builder/                     # implements one slice, opens the PR on the fork (owner: platform)
├── esmeralda-mcp-builder/                 # builds MCP servers the Garimpo way (owner: ai-coe)
├── esmeralda-reviewer/                    # review draft, never approves or merges (owner: platform)
├── esmeralda-security-reviewer/           # IAM, threat model, public-repo hygiene (owner: security)
└── esmeralda-dev-tester/                  # live dev tests via Approved Commands (owner: platform)
    (each: scion-agent.yaml, system-prompt.md, agents.md)
integrations/scion/
├── README.md
├── scripts/sync_hub.py                    # idempotent, declarative Hub sync (agents from the catalog)
├── approved-commands/                     # dev command contract for esmeralda-dev-tester
├── mcp/                                   # localhost OIDC bridge to the Envoy MCP adapter
└── triggers/                              # GitHub App setup, event and schedule triggers
```

A guard test (`tests/security/test_factory_identities.py`) fails when an agent directory has no catalog declaration or the reverse, when an owner team doesn't exist, or when two agents share a service account id.

## Container Image & Harness Configuration

Scion templates describe the **job** (role, prompts, skills, limits), not the container runtime environment. Environment keys such as `image` are ignored in `scion-agent.yaml` by Scion `v0.4.0-preview.5+`.

All agent templates declare `default_harness_config: gemini-cli` and `model: gemini-3.7-flash` (passed through verbatim by Scion `v0.4.0-preview.5` when an agent is launched without an explicit `--model` override). To use the Esmeralda custom image (`localhost/scion/scion-gemini-cli-esmeralda:latest`) with pre-installed `uv`, Python, and Esmeralda tooling, configure the `image` field (and default `model: gemini-3.7-flash`) on your Hub/broker `gemini-cli` harness-config (or override with `--image` when launching an agent).

## Scion Hub UI Setup (GCP Identity & Assign Mode)

Before syncing templates or starting any agent, configure the Hub and project in the Scion Web UI so agents run fail-closed with an explicit GCP service account:

1. **Hub defaults (fail-closed + Gemini CLI):** In **Server Config → Agent Defaults**:
   - Set **Default GCP Identity Mode** to **`Block`** (not `Passthrough`) so unconfigured agents never inherit the Hub VM service account.
   - Set **Default Harness Config** to **`gemini-cli`**.
   - Set **Default Model** to **`Other (specify)`** and enter **`gemini-3.7-flash`** (the stock `Medium` alias resolves to `gemini-3.6-flash`, which may not be enabled in your Vertex AI project).
   - Click **Save**.
2. **Project creation:** Create the project with **Workspace Type = Git Repository**, **Workspace Mode = Clone per agent**, and leave **GitHub Token** blank for the read-only default.
3. **Register & verify the agents' GCP Service Accounts (interactive admin step):** Delegated Scion User Access Tokens (`scion_pat_...`) intentionally cannot register new GCP Service Accounts (`gcp_service_account:manage` is restricted to interactive admin sessions). In **Project Settings → Project Resources → GCP Service Accounts** (scroll the tabs right with `>` if needed), click **Add Service Account** for each of the team's agent accounts, enter its SA email (`fa-<team code>-<agent code>-<env>@<factory-project-id>.iam.gserviceaccount.com`, for example `fa-ec-arch-dev@...`; the list is `catalog/.resolved/<env>.json` `factory_projects.<project>.agents`) and GCP project (`<factory-project-id>`), and click **Verify** (the hub's service account holds `roles/iam.serviceAccountTokenCreator` on each agent SA, granted by layer 3). From an interactive admin `scion` session, `sync_hub.py --register-agent-sas` does the same for every agent.
4. **Enable Assign Mode on the project:** Back in **Project Settings**, change **Default Service Account** to **`Assign Service Account`** — a **Service Account** dropdown block then appears below it (refresh the page if the newly verified SA does not appear immediately). Select the verified SA and click **Save Configuration**.
5. **Harness image (`v0.4.0-preview.5`):** Point the `gemini-cli` harness-config (`config.yaml` → `image`) at the derived Esmeralda image (`localhost/scion/scion-gemini-cli-esmeralda:latest`), since Scion `v0.4.0-preview.5` reads container images from the harness-config rather than `scion-agent.yaml`.

## Quick Start

1. Authenticate your `scion` CLI to the target Hub (for an IAP-protected Hub, create a User Access Token in the Scion Web UI and export `SCION_HUB_TOKEN`, plus `SCION_TRANSPORT_MODE=iap` / `SCION_TRANSPORT_TOKEN_FILE`, or run on the Hub host against `http://127.0.0.1:8080` with `SCION_HUB_TOKEN`).
2. Preview what will be synced (nothing is modified and no agents are started). The agents and the teams' Scion projects come from `catalog/.resolved/<env>.json`:

```bash
python3 integrations/scion/scripts/sync_hub.py \
  --hub http://127.0.0.1:8080 \
  --env dev \
  --all-team-projects \
  --vertex-project <your-vertex-gcp-project-id> \
  --factory-project <factory-gcp-project-id> \
  --service-account fa-ec-bld-dev@<factory-gcp-project-id>.iam.gserviceaccount.com \
  --dry-run
```

3. Apply the configuration to the Hub: the same command without `--dry-run` (add `--register-agent-sas` from an interactive admin session to register and verify every agent account).

Running `sync_hub.py` only registers configuration on each target project (project env vars, the billed team, the default GCP service account in `assign` mode, the agent → service account mapping, the `esmeralda-rules` skill, and one template per catalog agent). It **never** starts any agents. Target projects: `--all-team-projects` (every `factory.scion_project` in the catalog), `--team-project <slug>` (repeatable), or `--project <slug>` (default `esmeralda`, a project no team declares, which gets no billed team). `--mode api` syncs the skill, the templates and the env vars of one project (`--project-id`) through the Hub REST API.

## Environment Variables Synced to the Project

| Variable | Default / Flag | Purpose |
|---|---|---|
| `GOOGLE_GENAI_USE_VERTEXAI` | `true` | Directs Gemini CLI to use the Vertex AI endpoint |
| `GOOGLE_VERTEX_BASE_URL` | `http://127.0.0.1:8787` (`--vertex-base-url`) | Local proxy / sidecar forwarding to Esmeralda's Apigee `llm-gateway` |
| `GOOGLE_CLOUD_PROJECT` | `--vertex-project` | Target GCP project header for Vertex AI routing |
| `GOOGLE_CLOUD_LOCATION` | `global` (`--vertex-location`) | Vertex AI location |
| `NODE_EXTRA_CA_CERTS` | `/etc/esmeralda/internal-ca.pem` (`--extra-ca-certs`) | Internal CA bundle for TLS verification when applicable |
| `FACTORY_SA_<AGENT>` | catalog `factory_projects` + `--factory-project` | One per agent (name upper case, dashes as underscores, e.g. `FACTORY_SA_ESMERALDA_ARCHITECT`): on a team project the email of that team's account for the agent (`fa-<team code>-<agent code>-<env>`); elsewhere the legacy per-agent account where one exists. The lead dispatches each child with `--service-account "$FACTORY_SA_<AGENT>"`, so nobody picks service accounts by hand |
| `ESMERALDA_BILLED_TEAM`, `ESMERALDA_BILLED_COST_CENTER` | catalog `factory_projects` | Team projects only: the team that pays for runs started in the project and its default cost centre (declared; gateway enforcement is planned, not active yet) |

Pass `--remove-github-token` if you want `sync_hub.py` to also verify that no project-level `GITHUB_TOKEN` secret is stored (so agents only ever get the short-lived GitHub App installation token, or no GitHub write access at all).

## Issue-Driven Loop (Upstream Issue → Fork PR)

The first loop is started by hand: a human picks an issue on the public upstream repository and starts an agent in the Hub UI. No webhooks or schedules are involved.

```mermaid
flowchart LR
    Human["Human picks upstream issue #N"] --> UI["Hub UI: start agent<br/>(template + task)"]
    UI --> Builder["esmeralda-builder"]
    UI --> Lead["esmeralda-lead"]
    Lead -->|"scion start -t <agent> --service-account $FACTORY_SA_<AGENT>"| Builder
    Lead --> Architect["esmeralda-architect<br/>(design note first)"]
    Builder -->|"read-only"| Up["upstream issue #N"]
    Builder -->|"push scion/agent-N + gh pr create"| Fork["PR on the fork (base main)"]
    Fork --> Reviewer["esmeralda-reviewer<br/>(review draft only)"]
    Fork --> SecRev["esmeralda-security-reviewer<br/>(IAM, gateways, data)"]
    SecRev --> Human2
    Reviewer --> Human2["Human reviews, merges on the fork,<br/>opens the upstream PR"]
```

**What each agent does**

| Agent (owner team) | Reads | Writes |
|---|---|---|
| `esmeralda-lead` (ai-coe) | Upstream issue `#N`, the code | A plan; starts the other agents with `scion start <name> -t <agent> --service-account "$FACTORY_SA_<AGENT>" --role baseline` from inside its container. Writes no code. |
| `esmeralda-architect` (architecture) | The issue, `contracts/`, the catalog, `esmeralda contracts` | A design note (`/tmp/design-<issue>.md`) the lead plans from. Edits no code. |
| `esmeralda-builder` (platform) | Upstream issue `#N` (`gh issue view N -R $ESMERALDA_UPSTREAM_REPO`, or the public REST API without a token) | One branch `scion/<agent>-<N>` on the clone's `origin` (the fork) and one PR there against `main`, linking the upstream issue (no closing keywords). Never pushes upstream, never merges. |
| `esmeralda-mcp-builder` (ai-coe) | The issue, `apps/services/_template`, an existing Garimpo MCP server | Like the builder, for MCP servers (service, catalog entry and callers, layer-5 unit, routing, docs). |
| `esmeralda-reviewer` (platform) | The PR on the fork and the upstream issue | A review draft in its final message (`/tmp/review-<pr>.md`); never posts, approves, or merges. |
| `esmeralda-security-reviewer` (security) | PRs touching IAM, gateways or data | A security review draft (least privilege, threat model, public-repository hygiene, `esmeralda guard`); never approves or merges. |
| `esmeralda-dev-tester` (platform) | An approved PR holding the `dev` slot | Approved Commands proposals for a human to approve; holds no credentials. |

`ESMERALDA_UPSTREAM_REPO` defaults to `google/esmeralda` in the templates' `env` and can be overridden with a project env var in the Hub (or by naming another `owner/repo` in the task). The fork is never configured: it is whatever repository the Scion project was created from.

**How the pieces work in Scion `v0.4.0-preview.5`**

- **GitHub token:** when the project is bound to a GitHub App installation, Scion injects a short-lived installation token (`GITHUB_TOKEN`, refreshed by `sciontool`), wires git through `sciontool credential-helper`, and wraps `gh` so it always uses the fresh token. The token only covers the project's own repository, which is why the upstream issue is read with `gh` or, failing that, the public REST API without a token, and why pushing upstream fails even if an agent tried.
- **Delegation (lead → builders):** an agent can start other agents in the same project with the `scion` CLI in its container; the CLI uses the agent's own Hub token and the injected `SCION_HUB_ENDPOINT` / `SCION_PROJECT_ID`. No experiment flag is needed (the separate `hub.agent_delegation` experiment is about user-to-agent grants, not sub-agents). Creating agents needs the agent role **`full`** (scope `project:agent:create`); a child gets at most its parent's role and at most the project's **Maximum Agent Role**. The lead starts children with `--role baseline`, which can report status but cannot start agents. If the lead was not started with `full`, `scion start` fails and the lead falls back to printing the plan plus ready-to-paste tasks for the human.
- **Per-agent identity:** the agent-create form (and `scion start --service-account`) lets you pick a registered GCP service account per agent; the project's **Default Service Account** applies otherwise. The lead passes `--service-account "$FACTORY_SA_<AGENT>"` (published by `sync_hub.py`); when a variable is missing it asks the human before falling back to the project default.

**Hub UI steps (once per fork)**

1. **Create the project from the fork:** **Projects → New Project**, **Workspace Type = Git Repository**, repository URL `https://github.com/<your-user>/esmeralda`, **Workspace Mode = Clone per agent**, leave **GitHub Token** blank.
2. **Install and bind the GitHub App:** install the App on the fork (Contents RW, Pull requests RW, Metadata RO; Issues are disabled on forks by default, so Issues permission is not needed), click **Discover from GitHub** under **Server Config → GitHub App → Installations** if it does not appear, then bind the installation to the project as a Hub admin: on the project's **GitHub** card click **Bind installation** (or run `scion project github bind --project <project>` from an interactive `scion hub auth login` session; a User Access Token needs both `project:update` and `hub_github_app:update`). Check with `scion project github status` or **Check** on the same card.
3. **Register service accounts:** in **Project Settings → Project Resources → GCP Service Accounts**, add and **Verify** the team's account for each agent (for `esmeralda-contributors`: `fa-ec-lead-<env>`, `fa-ec-arch-<env>`, `fa-ec-bld-<env>`, `fa-ec-mcpbld-<env>`, `fa-ec-rev-<env>`, `fa-ec-secrev-<env>`, `fa-ec-devtst-<env>`), then set **Default Service Account = Assign Service Account** with the team's builder account selected. Repeat on every team project with that team's accounts.
4. **Agent roles:** in **Project Settings**, keep **Maximum Agent Role** at `Full` if the lead should dispatch builders, and set **Default Agent Role** to `Baseline` so agents started by hand cannot start other agents; start the lead with role `Full` explicitly.
5. **Sync templates, skill and mappings:** run `sync_hub.py` (above) so each project has one template per agent, `esmeralda-rules` `1.1.0`, `FACTORY_SA_<AGENT>` and, for team projects, `ESMERALDA_BILLED_TEAM`.
6. **Start an agent:** **New Agent** in the project, pick the template (`esmeralda-builder` for a small issue, `esmeralda-lead` for a bigger one), pick the agent's own service account, and paste a task such as:
   - Builder: `Implement upstream issue #<N> from google/esmeralda. Push branch scion/<agent>-<N> to this project's repository and open a PR there against main linking the upstream issue. Do not push upstream, do not merge.`
   - Reviewer: `Review PR #<pr> on <your-user>/esmeralda against upstream issue #<N> (google/esmeralda). Produce the review draft only.`
   - Lead: `Plan upstream issue #<N> from google/esmeralda into builder-sized slices and dispatch esmeralda-builder agents (role baseline) for them; report the PR URLs.`

Merging on the fork and opening the final pull request on upstream stay human steps.
