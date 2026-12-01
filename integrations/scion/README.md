# Esmeralda + Scion Governed Agent Factory

Declarative [Scion](https://github.com/GoogleCloudPlatform/scion) configuration for running a governed team of coding agents against the Esmeralda repository.

Every agent runs inside an isolated Scion container with:

- **Explicit GCP identity (`assign` mode):** agents impersonate a dedicated factory service account via Scion's metadata server emulation — no static keys, no host-VM passthrough.
- **Governed model traffic:** Gemini CLI routes Vertex AI requests through Esmeralda's Apigee `llm-gateway` (`GOOGLE_VERTEX_BASE_URL`), enforcing caller identity, per-role token quotas, and chargeback attribution.
- **Shared engineering guardrails:** the `esmeralda-rules` skill is published to the Hub Skill Bank and attached to every role template.
- **Human-in-the-loop gates:** agents default to read-only GitHub access (no write token required) and never push, merge, or deploy to live environments without human approval.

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

Pass `--remove-github-token` if you want `sync_hub.py` to also verify that no project-level `GITHUB_TOKEN` secret is stored (enforcing the read-only GitHub default).
