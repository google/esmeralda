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
├── approved-commands/                     # dev command contract for esmeralda-dev-tester
├── mcp/                                   # localhost OIDC bridge to the Envoy MCP adapter
└── triggers/                              # GitHub App setup, event and schedule triggers
```

The Hub is synced from the catalog by the `esmeralda` CLI (`esmeralda factory status | sync | start`, code in `packages/esmeralda/src/esmeralda/ops/factory.py`), not by a script in this folder.

A guard test (`tests/security/test_factory_identities.py`) fails when an agent directory has no catalog declaration or the reverse, when an owner team doesn't exist, or when two agents share a service account id.

## Container Image & Harness Configuration

Scion templates describe the **job** (role, prompts, skills, limits), not the container runtime environment. Environment keys such as `image` are ignored in `scion-agent.yaml` by Scion `v0.4.0-preview.5+`.

All agent templates declare `default_harness_config: gemini-cli` and `model: gemini-3.7-flash` (passed through verbatim by Scion `v0.4.0-preview.5` when an agent is launched without an explicit `--model` override). To use the Esmeralda custom image (`localhost/scion/scion-gemini-cli-esmeralda:latest`) with pre-installed `uv`, Python, and Esmeralda tooling, configure the `image` field (and default `model: gemini-3.7-flash`) on your Hub/broker `gemini-cli` harness-config (or override with `--image` when launching an agent).

## Scion Hub UI Setup (GCP Identity & Assign Mode)

Before syncing or starting any agent, configure the Hub in the Scion Web UI so agents run fail-closed with an explicit GCP service account:

1. **Hub defaults (fail-closed + Gemini CLI):** In **Server Config → Agent Defaults**:
   - Set **Default GCP Identity Mode** to **`Block`** (not `Passthrough`) so unconfigured agents never inherit the Hub VM service account.
   - Set **Default Harness Config** to **`gemini-cli`**.
   - Set **Default Model** to **`Other (specify)`** and enter **`gemini-3.7-flash`** (the stock `Medium` alias resolves to `gemini-3.6-flash`, which may not be enabled in your Vertex AI project).
   - Click **Save**.
2. **Project creation:** Create each team's project (slug = its `team.yaml` `factory.scion_project`) with **Workspace Type = Git Repository**, **Workspace Mode = Clone per agent**, and leave **GitHub Token** blank for the read-only default.
3. **Agents' GCP service accounts, only if `sync` can't register them:** Scion User Access Tokens (`scion_pat_...`) intentionally cannot register GCP service accounts (`gcp_service_account:manage` is kept for interactive admin sessions), so with `--auth tunnel` `esmeralda factory sync` reports the accounts it could not register. Add each in **Project Settings → Project Resources → GCP Service Accounts** (scroll the tabs right with `>` if needed): **Add Service Account** with its email (`fa-<team code>-<agent code>-<env>@<factory-project-id>.iam.gserviceaccount.com`, for example `fa-ec-arch-dev@...`; the list is `catalog/.resolved/<env>.json` `factory_projects.<project>.agents`) and GCP project (`<factory-project-id>`). Then run `sync` again: it verifies them (the hub's service account holds `roles/iam.serviceAccountTokenCreator` on each, granted by layer 3) and sets **Assign Service Account** with the team's lead account as default.
4. **Harness image (`v0.4.0-preview.5`):** Point the `gemini-cli` harness-config (`config.yaml` → `image`) at the derived Esmeralda image (`localhost/scion/scion-gemini-cli-esmeralda:latest`), since Scion `v0.4.0-preview.5` reads container images from the harness-config rather than `scion-agent.yaml`.

## Quick Start

1. Give the CLI a way into the IAP-protected Hub, in the user-local env file `~/.config/esmeralda/env` (never the repository): `ESMERALDA_SCION_HUB_TOKEN=<User Access Token>` (create it in the Scion Web UI; the CLI reaches the Hub through an IAP SSH tunnel to the VM, so you need IAP TCP forwarding and OS Login on it), or the IAP programmatic OAuth client (`ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_ID` / `_SECRET`, see [6.1](../../docs/src/5-integrations/scion-factory.md#sync-the-hub-from-the-catalog)). The Hub URL, VM and factory project come from the Terraform outputs.
2. See the drift and preview the sync (nothing is modified and no agents are started). The agents and the teams' Scion projects come from `catalog/.resolved/<env>.json`:

```bash
uv run --frozen esmeralda factory status --env dev
uv run --frozen esmeralda factory sync --env dev --dry-run
```

3. Apply it: `uv run --frozen esmeralda factory sync --env dev` (`--team <team>` for one team). A second run changes nothing.

`sync` only writes configuration on each team project: the env vars below, the agents' service accounts (registered, verified, the lead's as the **Assign** default), `defaultHarnessConfig`, the agent roles (maximum `full`, default `baseline`), the `esmeralda-rules` skill (published and auto-injected), and one template per catalog agent. It **never** starts agents. `status` also flags a stored project `GITHUB_TOKEN` secret (agents should only get the short-lived GitHub App installation token). `uv run --frozen esmeralda factory sync --env dev --dry-run --offline` prints the desired state without contacting the Hub.

## Environment Variables Synced to the Project

| Variable | Value | Purpose |
|---|---|---|
| `GOOGLE_GENAI_USE_VERTEXAI` | `true` | Directs Gemini CLI to use the Vertex AI endpoint |
| `GOOGLE_VERTEX_BASE_URL` | `http://127.0.0.1:8787` (`--vertex-base-url`) | Local proxy / sidecar forwarding to Esmeralda's Apigee `llm-gateway` |
| `GOOGLE_CLOUD_PROJECT` | layer-1 `cx_agents_project_id` (`--vertex-project`) | Model project in the Vertex AI path (an `llm-gateway` `model_projects` entry) |
| `GOOGLE_CLOUD_LOCATION` | `global` | Vertex AI location |
| `NODE_EXTRA_CA_CERTS` | `/etc/esmeralda/internal-ca.pem` | Internal CA bundle for TLS verification when applicable |
| `FACTORY_SA_<AGENT>` | catalog `factory_projects` + layer-1 `factory_project_id` | One per agent (name upper case, dashes as underscores, e.g. `FACTORY_SA_ESMERALDA_ARCHITECT`): the email of the team's account for the agent (`fa-<team code>-<agent code>-<env>`). The lead dispatches each child with `--service-account "$FACTORY_SA_<AGENT>"`, so nobody picks service accounts by hand |
| `ESMERALDA_BILLED_TEAM`, `ESMERALDA_BILLED_COST_CENTER` | catalog `factory_projects` | The team that pays for runs started in the project and its default cost centre (declared; gateway enforcement is planned, not active yet) |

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
    Fork --> Reviewer["esmeralda-reviewer<br/>(review comment only)"]
    Fork --> SecRev["esmeralda-security-reviewer<br/>(IAM, gateways, data)"]
    SecRev --> Human2
    Reviewer --> Human2["Human reviews, merges on the fork,<br/>opens the upstream PR"]
```

**What each agent does**

| Agent (owner team) | Reads | Writes |
|---|---|---|
| `esmeralda-lead` (ai-coe) | Upstream issue `#N`, the code | A plan; starts the other agents with `scion start <name> -t <agent> --service-account "$FACTORY_SA_<AGENT>" --role baseline` from inside its container. Writes no code. |
| `esmeralda-architect` (architecture) | The issue, `contracts/`, the catalog, `esmeralda contracts` | A design note (`/tmp/design-<issue>.md`) the lead plans from. Edits no code. |
| `esmeralda-builder` (platform) | Upstream issue `#N` (`gh issue view N -R $ESMERALDA_UPSTREAM_REPO`, or the public REST API without a token) | One branch `scion/<agent>-<N>` on the clone's `origin` (the fork) and one PR there against `main`, linking the upstream issue (no closing keywords). Writes the acceptance tests first and pushes them alone as its first commit, failing on the unmodified code (red first). Never pushes upstream, never merges. |
| `esmeralda-mcp-builder` (ai-coe) | The issue, `apps/services/_template`, an existing Garimpo MCP server | Like the builder (red first too), for MCP servers (service, catalog entry and callers, layer-5 unit, routing, docs). |
| `esmeralda-reviewer` (platform) | The PR on the fork and the upstream issue | A structured review, posted as one comment on the fork PR (`gh pr comment`) and in the run's conversation. Re-runs the acceptance tests against `main` and blocks a PR that isn't proven red first. Never approves or merges. |
| `esmeralda-security-reviewer` (security) | PRs touching IAM, gateways or data | A security review draft (least privilege, threat model, public-repository hygiene, `esmeralda guard`); never approves or merges. |
| `esmeralda-dev-tester` (platform) | An approved PR holding the `dev` slot | Approved Commands proposals for a human to approve; holds no credentials. |

`ESMERALDA_UPSTREAM_REPO` defaults to `google/esmeralda` in the templates' `env` and can be overridden with a project env var in the Hub (or by naming another `owner/repo` in the task). The fork is never configured: it is whatever repository the Scion project was created from.

**How the pieces work in Scion `v0.4.0-preview.5`**

- **GitHub token:** when the project is bound to a GitHub App installation, Scion injects a short-lived installation token (`GITHUB_TOKEN`, refreshed by `sciontool`) and wraps `gh` so it always uses the fresh token. git gets the same token from `sciontool credential-helper`, which the harness's `entrypoint-wrapper.sh` sets for `https://github.com` through `GIT_CONFIG_PARAMETERS`: gemini-cli runs every shell command with an empty `credential.helper` appended to `GIT_CONFIG_COUNT` (and the system config off), which wipes any helper in `/etc/gitconfig` or `~/.gitconfig`, so without it the first `git push` fails with `could not read Username`. The token only covers the project's own repository, which is why the upstream issue is read with `gh` or, failing that, the public REST API without a token, and why pushing upstream fails even if an agent tried.
- **Delegation (lead → builders):** an agent can start other agents in the same project with the `scion` CLI in its container; the CLI uses the agent's own Hub token and the injected `SCION_HUB_ENDPOINT` / `SCION_PROJECT_ID`. No experiment flag is needed (the separate `hub.agent_delegation` experiment is about user-to-agent grants, not sub-agents). Creating agents needs the agent role **`full`** (scope `project:agent:create`); a child gets at most its parent's role and at most the project's **Maximum Agent Role**. The lead starts children with `--role baseline`, which can report status but cannot start agents. If the lead was not started with `full`, `scion start` fails and the lead falls back to printing the plan plus ready-to-paste tasks for the human.
- **Per-agent identity:** the agent-create form (and `scion start --service-account`) lets you pick a registered GCP service account per agent; the project's **Default Service Account** applies otherwise. The lead passes `--service-account "$FACTORY_SA_<AGENT>"` (published by `esmeralda factory sync`); when a variable is missing it asks the human before falling back to the project default.
- **How the lead runs the loop:** it reads the issue body and comments, makes one slice per concrete ask with acceptance tests that fail on `main` (never a slice that already passes), and puts everything a child needs in its `scion start` task (deliverable, owned files, acceptance tests, "do not" rules). It posts the plan, each slice's status and the final report in one Hub conversation, so humans can follow the run in the UI. Every agent posts inline, `scion message conv:<id> '<text>'`: a heredoc (into a `/tmp` file for `--body-file`, or into `scion message -`) gets split into words by gemini-cli's untrusted-flag check, and a flag-like word seen in earlier tool output (such as `--frozen`) stalls the agent on a confirmation prompt. After dispatching it signals `sciontool status blocked` and ends its turn; the Hub wakes it with each child's notifications, so it never polls `scion look` / `scion list`.
- **Shell confirmations:** gemini-cli asks to confirm a shell command whose arguments appeared in earlier tool output ("Untrusted Command Flags Detected"), even in yolo mode, and the child waits (`WAITING_FOR_INPUT`). The lead reads the exact command once with `scion look` and approves it (`scion keys <agent> Enter`) only when it is read-only or stays inside the workspace and the declared toolchain; anything touching credentials, pushing elsewhere than the fork branch or reaching other hosts goes to the human (`sciontool status ask_user`).
- **Commit attribution and CLA:** agents never add `Co-authored-by:` trailers with `agent@scion.dev` or any unsigned email (`cla/google` checks every `Co-authored-by:` email trailer); credit the factory in plain text in the PR body instead.
- **Run limits** (`scion-agent.yaml`; `0` = no limit in the `v0.4.0-preview.5` schema):

  | Template | `max_turns` | `max_model_calls` | `max_duration` |
  |---|---|---|---|
  | `esmeralda-lead` | 0 | 600 | 3h |
  | `esmeralda-builder`, `esmeralda-mcp-builder` | 0 | 400 | 60m |
  | `esmeralda-reviewer`, `esmeralda-security-reviewer`, `esmeralda-architect` | 0 | 250 | 45m |
  | `esmeralda-dev-tester` | 0 | 150 | 2h |

  `max_turns` counts ended model turns, and a factory agent works through one long task turn, so it is off. `max_model_calls` is inflated about 2.5× today: `sciontool` counts every `AfterModel` hook event and gemini-cli sends several per request (upstream issue pending), so 400 counted calls is about 160 real requests. `max_duration` is the real cost bound. The lead's duration is three builder runs, because it must outlive its children to receive their notifications. Builders don't install toolchains (`uv`, Terraform and `gh` are in the harness image), run the narrowest tests first, and push a WIP commit early so partial work survives a limit stop.

**Hub UI steps (once per fork)**

1. **Create the project from the fork:** **Projects → New Project**, **Workspace Type = Git Repository**, repository URL `https://github.com/<your-user>/esmeralda`, **Workspace Mode = Clone per agent**, leave **GitHub Token** blank.
2. **Install and bind the GitHub App:** install the App on the fork (Contents RW, Pull requests RW, Metadata RO; Issues are disabled on forks by default, so Issues permission is not needed), click **Discover from GitHub** under **Server Config → GitHub App → Installations** if it does not appear, then bind the installation to the project as a Hub admin: on the project's **GitHub** card click **Bind installation** (or run `scion project github bind --project <project>` from an interactive `scion hub auth login` session; a User Access Token needs both `project:update` and `hub_github_app:update`). Check with `scion project github status` or **Check** on the same card.
3. **Sync the project:** run `uv run --frozen esmeralda factory sync --env <env>` (above) so each team project has one template per agent, `esmeralda-rules` `1.2.0`, `FACTORY_SA_<AGENT>`, `ESMERALDA_BILLED_TEAM`, the team's service accounts registered and verified with the lead's as the **Assign** default, and the agent roles (**Maximum Agent Role** `full` so the lead can dispatch builders, **Default Agent Role** `baseline` so agents started without a role cannot start other agents). Add the accounts in the UI only if `sync` reports it could not register them.
4. **Start an agent:** `uv run --frozen esmeralda factory start --env <env> --team <team> --agent esmeralda-builder --issue <N>` (the lead gets role `full`; `--task` adds instructions, `--dry-run` shows the request) prints the run's link. From the UI instead: **New Agent** in the project, pick the template (`esmeralda-builder` for a small issue, `esmeralda-lead` for a bigger one, with role `Full`), pick the agent's own service account, and paste a task such as:
   - Builder: `Implement upstream issue #<N> from google/esmeralda. Push branch scion/<agent>-<N> to this project's repository and open a PR there against main linking the upstream issue. Do not push upstream, do not merge.`
   - Reviewer: `Review PR #<pr> on <your-user>/esmeralda against upstream issue #<N> (google/esmeralda). Produce the review draft only.`
   - Lead: `Plan upstream issue #<N> from google/esmeralda into builder-sized slices and dispatch esmeralda-builder agents (role baseline) for them; report the PR URLs.`

Merging on the fork and opening the final pull request on upstream stay human steps.
