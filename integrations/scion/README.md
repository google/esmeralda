# Esmeralda + Scion Governed Agent Factory

Declarative [Scion](https://github.com/GoogleCloudPlatform/scion) configuration for running a governed team of coding agents against the Esmeralda repository.

Every agent runs inside an isolated Scion container with:

- **Explicit GCP identity (`assign` mode):** agents impersonate a dedicated factory service account via Scion's metadata server emulation — no static keys, no host-VM passthrough.
- **Governed model traffic:** Gemini CLI routes Vertex AI requests through Esmeralda's Apigee `llm-gateway` (`GOOGLE_VERTEX_BASE_URL`), enforcing caller identity, per-role token quotas, and chargeback attribution.
- **Shared engineering guardrails:** the `esmeralda-rules` skill is published to the Hub Skill Bank and attached to every role template.
- **Human-in-the-loop gates:** upstream is read-only; a builder writes only a `scion/<agent>-<issue>` branch and a pull request on the project's own repository (a fork) with the GitHub App installation token, and nothing is merged or deployed to live environments without human approval.

## Directory Layout

```text
integrations/scion/
├── README.md
├── skills/
│   └── esmeralda-rules/
│       └── SKILL.md                  # Shared public-repo & verification rules
├── templates/
│   ├── esmeralda-builder/            # Implements one issue in an isolated clone
│   │   ├── scion-agent.yaml
│   │   ├── system-prompt.md
│   │   └── agents.md
│   ├── esmeralda-reviewer/           # Offline PR/diff review + test verification
│   │   ├── scion-agent.yaml
│   │   ├── system-prompt.md
│   │   └── agents.md
│   └── esmeralda-lead/               # Triage & wave-ordered roadmap dispatch
│       ├── scion-agent.yaml
│       ├── system-prompt.md
│       └── agents.md
└── scripts/
    └── sync_hub.py                   # Idempotent, declarative Hub sync script
```

## Container Image & Harness Configuration

Scion templates describe the **job** (role, prompts, skills, limits), not the container runtime environment. Environment keys such as `image` are ignored in `scion-agent.yaml` by Scion `v0.4.0-preview.5+`.

All three templates declare `default_harness_config: gemini-cli` and `model: gemini-3.7-flash` (passed through verbatim by Scion `v0.4.0-preview.5` when an agent is launched without an explicit `--model` override). To use the Esmeralda custom image (`localhost/scion/scion-gemini-cli-esmeralda:latest`) with pre-installed `uv`, Python, and Esmeralda tooling, configure the `image` field (and default `model: gemini-3.7-flash`) on your Hub/broker `gemini-cli` harness-config (or override with `--image` when launching an agent).

## Scion Hub UI Setup (GCP Identity & Assign Mode)

Before syncing templates or starting any agent, configure the Hub and project in the Scion Web UI so agents run fail-closed with an explicit GCP service account:

1. **Hub defaults (fail-closed + Gemini CLI):** In **Server Config → Agent Defaults**:
   - Set **Default GCP Identity Mode** to **`Block`** (not `Passthrough`) so unconfigured agents never inherit the Hub VM service account.
   - Set **Default Harness Config** to **`gemini-cli`**.
   - Set **Default Model** to **`Other (specify)`** and enter **`gemini-3.7-flash`** (the stock `Medium` alias resolves to `gemini-3.6-flash`, which may not be enabled in your Vertex AI project).
   - Click **Save**.
2. **Project creation:** Create the project with **Workspace Type = Git Repository**, **Workspace Mode = Clone per agent**, and leave **GitHub Token** blank for the read-only default.
3. **Register & verify the GCP Service Account (interactive admin step):** Delegated Scion User Access Tokens (`scion_pat_...`) intentionally cannot register new GCP Service Accounts (`gcp_service_account:manage` is restricted to interactive admin sessions). In **Project Settings → Project Resources → GCP Service Accounts** (scroll the tabs right with `>` if needed), click **Add Service Account**, enter the SA email (`sa-factory-agent@<factory-project-id>.iam.gserviceaccount.com`) and GCP project (`<factory-project-id>`), and click **Verify** (requires the Hub VM service account to hold `roles/iam.serviceAccountTokenCreator` on that SA).
4. **Enable Assign Mode on the project:** Back in **Project Settings**, change **Default Service Account** to **`Assign Service Account`** — a **Service Account** dropdown block then appears below it (refresh the page if the newly verified SA does not appear immediately). Select the verified SA and click **Save Configuration**.
5. **Harness image (`v0.4.0-preview.5`):** Point the `gemini-cli` harness-config (`config.yaml` → `image`) at the derived Esmeralda image (`localhost/scion/scion-gemini-cli-esmeralda:latest`), since Scion `v0.4.0-preview.5` reads container images from the harness-config rather than `scion-agent.yaml`.

## Quick Start

1. Authenticate your `scion` CLI to the target Hub (for an IAP-protected Hub, create a User Access Token in the Scion Web UI and export `SCION_HUB_TOKEN`, plus `SCION_TRANSPORT_MODE=iap` / `SCION_TRANSPORT_TOKEN_FILE`, or run on the Hub host against `http://127.0.0.1:8080` with `SCION_HUB_TOKEN`).
2. Preview what will be synced (nothing is modified and no agents are started):

```bash
python3 integrations/scion/scripts/sync_hub.py \
  --hub http://127.0.0.1:8080 \
  --project esmeralda \
  --vertex-project <your-vertex-gcp-project-id> \
  --service-account <factory-agent-sa>@<factory-gcp-project-id>.iam.gserviceaccount.com \
  --dry-run
```

3. Apply the configuration to the Hub:

```bash
python3 integrations/scion/scripts/sync_hub.py \
  --hub http://127.0.0.1:8080 \
  --project esmeralda \
  --vertex-project <your-vertex-gcp-project-id> \
  --service-account <factory-agent-sa>@<factory-gcp-project-id>.iam.gserviceaccount.com
```

Running `sync_hub.py` only registers configuration (project env vars, GCP service account in `assign` mode, `esmeralda-rules` skill, and the three role templates). It **never** starts any agents.

## Environment Variables Synced to the Project

| Variable | Default / Flag | Purpose |
|---|---|---|
| `GOOGLE_GENAI_USE_VERTEXAI` | `true` | Directs Gemini CLI to use the Vertex AI endpoint |
| `GOOGLE_VERTEX_BASE_URL` | `http://127.0.0.1:8787` (`--vertex-base-url`) | Local proxy / sidecar forwarding to Esmeralda's Apigee `llm-gateway` |
| `GOOGLE_CLOUD_PROJECT` | `--vertex-project` | Target GCP project header for Vertex AI routing |
| `GOOGLE_CLOUD_LOCATION` | `global` (`--vertex-location`) | Vertex AI location |
| `NODE_EXTRA_CA_CERTS` | `/etc/esmeralda/internal-ca.pem` (`--extra-ca-certs`) | Internal CA bundle for TLS verification when applicable |

Pass `--remove-github-token` if you want `sync_hub.py` to also verify that no project-level `GITHUB_TOKEN` secret is stored (so agents only ever get the short-lived GitHub App installation token, or no GitHub write access at all).

## Issue-Driven Loop (Upstream Issue → Fork PR)

The first loop is started by hand: a human picks an issue on the public upstream repository and starts an agent in the Hub UI. No webhooks or schedules are involved.

```mermaid
flowchart LR
    Human["Human picks upstream issue #N"] --> UI["Hub UI: start agent<br/>(template + task)"]
    UI --> Builder["esmeralda-builder"]
    UI --> Lead["esmeralda-lead"]
    Lead -->|"scion start -t esmeralda-builder"| Builder
    Builder -->|"read-only"| Up["upstream issue #N"]
    Builder -->|"push scion/agent-N + gh pr create"| Fork["PR on the fork (base main)"]
    Fork --> Reviewer["esmeralda-reviewer<br/>(review draft only)"]
    Reviewer --> Human2["Human reviews, merges on the fork,<br/>opens the upstream PR"]
```

**What each role does**

| Role | Reads | Writes |
|---|---|---|
| `esmeralda-builder` | Upstream issue `#N` (`gh issue view N -R $ESMERALDA_UPSTREAM_REPO`, or the public REST API without a token) | One branch `scion/<agent>-<N>` on the clone's `origin` (the fork) and one PR there against `main`, linking the upstream issue (no closing keywords). Never pushes upstream, never merges. |
| `esmeralda-lead` | Upstream issue `#N`, the code | A plan; starts one `esmeralda-builder` per slice (and optionally an `esmeralda-reviewer` per PR) with `scion start ... --role baseline` from inside its container. Writes no code. |
| `esmeralda-reviewer` | The PR on the fork and the upstream issue | A review draft in its final message (`/tmp/review-<pr>.md`); never posts, approves, or merges. |

`ESMERALDA_UPSTREAM_REPO` defaults to `google/esmeralda` in the templates' `env` and can be overridden with a project env var in the Hub (or by naming another `owner/repo` in the task). The fork is never configured: it is whatever repository the Scion project was created from.

**How the pieces work in Scion `v0.4.0-preview.5`**

- **GitHub token:** when the project is bound to a GitHub App installation, Scion injects a short-lived installation token (`GITHUB_TOKEN`, refreshed by `sciontool`), wires git through `sciontool credential-helper`, and wraps `gh` so it always uses the fresh token. The token only covers the project's own repository, which is why the upstream issue is read with `gh` or, failing that, the public REST API without a token, and why pushing upstream fails even if an agent tried.
- **Delegation (lead → builders):** an agent can start other agents in the same project with the `scion` CLI in its container; the CLI uses the agent's own Hub token and the injected `SCION_HUB_ENDPOINT` / `SCION_PROJECT_ID`. No experiment flag is needed (the separate `hub.agent_delegation` experiment is about user-to-agent grants, not sub-agents). Creating agents needs the agent role **`full`** (scope `project:agent:create`); a child gets at most its parent's role and at most the project's **Maximum Agent Role**. The lead starts builders with `--role baseline`, which can report status but cannot start agents. If the lead was not started with `full`, `scion start` fails and the lead falls back to printing the plan plus ready-to-paste builder tasks for the human.
- **Per-role identity:** the agent-create form (and `scion start --service-account`) lets you pick a registered GCP service account per agent; the project's **Default Service Account** applies otherwise. The lead passes `--service-account "$ESMERALDA_BUILDER_SA"` / `"$ESMERALDA_REVIEWER_SA"` only when those project env vars are set.

**Hub UI steps (once per fork)**

1. **Create the project from the fork:** **Projects → New Project**, **Workspace Type = Git Repository**, repository URL `https://github.com/<your-user>/esmeralda`, **Workspace Mode = Clone per agent**, leave **GitHub Token** blank.
2. **Install and bind the GitHub App:** install the App on the fork (Contents RW, Pull requests RW, Metadata RO; Issues are disabled on forks by default, so Issues permission is not needed), click **Discover from GitHub** under **Server Config → GitHub App → Installations** if it does not appear, then bind the installation to the project as a Hub admin: on the project's **GitHub** card click **Bind installation** (or run `scion project github bind --project <project>` from an interactive `scion hub auth login` session; a User Access Token needs both `project:update` and `hub_github_app:update`). Check with `scion project github status` or **Check** on the same card.
3. **Register service accounts:** in **Project Settings → Project Resources → GCP Service Accounts**, add and **Verify** each role's account (builder, reviewer, lead, dev-tester), then set **Default Service Account = Assign Service Account** with the builder account selected.
4. **Agent roles:** in **Project Settings**, keep **Maximum Agent Role** at `Full` if the lead should dispatch builders, and set **Default Agent Role** to `Baseline` so agents started by hand cannot start other agents; start the lead with role `Full` explicitly.
5. **Sync templates and skill:** run `sync_hub.py` (above) so the Hub has the issue-driven templates and `esmeralda-rules` `1.1.0`.
6. **Start an agent:** **New Agent** in the project, pick the template (`esmeralda-builder` for a small issue, `esmeralda-lead` for a bigger one), pick the role's service account, and paste a task such as:
   - Builder: `Implement upstream issue #<N> from google/esmeralda. Push branch scion/<agent>-<N> to this project's repository and open a PR there against main linking the upstream issue. Do not push upstream, do not merge.`
   - Reviewer: `Review PR #<pr> on <your-user>/esmeralda against upstream issue #<N> (google/esmeralda). Produce the review draft only.`
   - Lead: `Plan upstream issue #<N> from google/esmeralda into builder-sized slices and dispatch esmeralda-builder agents (role baseline) for them; report the PR URLs.`

Merging on the fork and opening the final pull request on upstream stay human steps.
