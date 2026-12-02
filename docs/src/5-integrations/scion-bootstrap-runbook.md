---
title: "Scion-on-VM bootstrap runbook"
description: "End-to-end, step-by-step runbook to stand up the governed agent factory with a single-node Scion Hub VM on Esmeralda's Shared VPC, including every manual step that is not automated yet."
---

# 6.2 Scion-on-VM Bootstrap Runbook

This runbook rebuilds the agent factory exactly as it runs in our `dev` environment today: a single-node **Scion Hub on one VM** with no public IP, attached to Esmeralda's Shared VPC, reachable only through a Cloud Run reverse proxy behind IAP, with Gemini CLI sandboxes whose model calls go through the Apigee `llm-gateway` and are billed to team `factory`. For the architecture and the repository components, read [6.1 Governed Agent Factory](scion-factory.md) first.

The Terraform part is automated. The hub installation and the Hub UI configuration are **manual today**, and this page lists every one of those steps, including the workarounds.

> [!WARNING]
> **What was verified, and what was not.** Each step carries one of these labels:
>
> * **Verified live**: done in our `dev` environment, and the result checked (plan 0/0/0, HTTP status, BigQuery row).
> * **Done live by hand**: done in `dev` through the UI or a shell, but not re-run from this page.
> * **Not verified**: derived from the Terraform or from Scion's documentation, never run as written here.
>
> Nobody has yet run this page top to bottom on a fresh environment. If you are the first, expect small gaps, and please open an issue or a PR with what you find.

---

## 0. What you end up with

```mermaid
flowchart LR
    User["Browser (org user)"] -->|"IAP"| Proxy["Cloud Run IAP proxy<br/>(Direct VPC egress)"]
    subgraph Factory["Factory project (layer 1)"]
        Proxy
        VM["Hub VM, no public IP<br/>scion binary + SQLite + Docker broker"]
        Sandbox["Agent sandboxes (containers)<br/>Gemini CLI + llm_gateway_proxy.py"]
        VM --- Sandbox
    end
    Proxy -->|"tcp:8080 (layer-2 firewall)"| VM
    Sandbox -->|"OIDC ID token of a role SA (assign mode)"| EP["Internal entry point<br/>apigee.&lt;domain&gt;/llm"]
    EP --> Apigee["Apigee llm-gateway<br/>allowed_callers + caller_workloads"]
    Apigee --> Vertex["Vertex AI"]
    Apigee -.->|"esmeralda.usage"| BQ[("BigQuery esmeralda_usage_&lt;env&gt;<br/>billed_team = factory")]
```

| Piece | Owner | Created by |
| :--- | :--- | :--- |
| Factory project, APIs, Cloud Run service agent | Terraform, layer 1 | `esmeralda apply layer-1-projects` |
| Shared VPC attachment, factory subnet, subnet `networkUser` for the Cloud Run service agent, `tcp:8080` firewall to the hub tag | Terraform, layer 2 | `esmeralda apply layer-2-networking` |
| One service account per factory role, the hub's own service account, and `serviceAccountTokenCreator` on each role account for it | Terraform, layer 3 | `esmeralda apply layer-3-security` |
| Role accounts in `allowed_callers` and `caller_workloads` (`esmeralda-<role>`) | Terraform, layer 5 | `esmeralda apply .../llm-gateway` |
| Role accounts in `principal_teams` (team `factory`) | Terraform, layer 5 | `esmeralda apply iap-egress` |
| Hub VM, data disk, Cloud Run IAP proxy and its service account (`integrations.scion.hub.vm`) | Terraform, layer 5 | `esmeralda apply layer-5-workloads/factories/scion-hub` (section 3) |
| Harness and IAP proxy images | Cloud Build | `esmeralda build scion`, deployed by digest (section 3) |
| Hub settings, experiments, project, GitHub App | **Out of band** | Hub web UI (section 5) |

> [!NOTE]
> Until the Terraform-managed hub (section 3) landed, the hub VM, its service account and the proxy came from Scion's own installer with local changes, and the harness was built by hand on the VM. That path is kept as [Appendix A](#appendix-a-legacy-scions-single-node-vm-installer) for environments that already run such a hub.

---

## 1. Prerequisites and the `env.yaml` toggle

### 1.1 Prerequisites

* An Esmeralda environment already deployed through layer 5 (see the deployment guide), with **Apigee enabled and the `llm-gateway` capability unit applied**. Today the factory reaches models only through `llm-gateway`; the plan has no Apigee-free path for it yet.
* A free billing-account project slot: layer 1 creates one more project (`<prefix>-factory-<suffix>`).
* A deployer identity that can create projects (as for the other layer-1 projects), administer the Shared VPC (as for layer 2), and, for the hub install, has **Owner** on the factory project (or Editor + `roles/resourcemanager.projectIamAdmin` + `roles/run.admin`, as Scion documents) **and `roles/compute.networkUser` on the factory subnet in the network host project** (layer 2 grants `networkUser` only to the factory's Cloud Run service agent, not to the deployer). In our `dev`, the deployer is an organization administrator, so this was implicit. *(Not verified with a narrower deployer.)*
* Quota for one `e2-standard-4` VM and one Cloud Run service in the region.
* Users of the Hub UI must belong to the organization (IAP uses the Google-managed OAuth client, so no OAuth brand is needed).
* `gcloud` (with the `beta` component), `jq`, and a local clone of [Scion](https://github.com/GoogleCloudPlatform/scion) on the machine that runs the install.

### 1.2 Turn the integration on

In `infrastructure/live/<env>/env.yaml`, add `"scion"` to `integrations.enabled` and fill the `scion` block:

```hcl
integrations = {
  enabled = ["scion"]
  scion = {
    runtime     = "vm"            # the only wired path; "gke" fails the plan on purpose
    subnet_cidr = "<factory-subnet-cidr>"  # a free /24 on the Shared VPC
    hub = {
      network_tag        = "scion-hub-<hub-name>"  # tag of the hub VM (layer-2 tcp:8080 rule)
      service_account_id = "scion-hub-<hub-name>"  # layer 3 creates the hub's service account
      vm = {                                       # the Terraform-managed hub VM (section 3)
        enabled       = true
        name          = "<hub-name>"
        zone          = "<zone>"
        machine_type  = "e2-standard-4"
        boot_disk_gb  = 50
        data_disk_gb  = 200
        scion_version = "v0.4.0-preview.5"
        scion_sha256  = "<sha256 of scion-linux-amd64.tar.gz from the release's SHA256SUMS>"
        harness_image = "scion-gemini-cli"
        proxy_image   = "scion-hub-iap-proxy"
      }
    }
  }
}
```

| Field | Environment-specific? | Value |
| :--- | :--- | :--- |
| `subnet_cidr` | **Yes** | A `/24` that overlaps none of your Shared VPC ranges (core, proxy-only, PSC, PSC interface, PSA, partner NAT). Check with `gcloud compute networks subnets list --project=<net-host-project-id>`. |
| `hub.network_tag` | **Yes** | The hub VM's network tag; the layer-2 firewall rule targets it. |
| `hub.service_account_id` | **Yes** | Account ID (the part before `@`) of the hub's service account. Layer 3 **creates** it in the factory project, with `serviceAccountTokenCreator` on each factory agent account, logging / monitoring / trace writer and repository-scoped Artifact Registry reader. For an environment whose hub account an earlier out-of-band install created, set `hub.adopt_existing_service_account = true`: layer 3 imports it once instead of creating it. |
| `hub.vm` | **Yes** | The Terraform-managed hub (section 3). `hub.vm.service_account_id` (optional) runs the VM as a second account with the same grants, to stand up a second hub next to the first (a test or a blue/green cutover). |

The factory's agents are not listed in `env.yaml`: each is declared by its owner team in `catalog/teams/<team>/factory/<agent>.yaml` (see [6.1](scion-factory.md#2-team-owned-factory-agents-identities-finops)). Turn the factory on in the catalog too, so the agents compile into `factory_agents` (one layer-3 service account each) and `principal_teams` (their owner teams), and regenerate the resolved catalog. `make test-guards` fails when the toggle and this override disagree:

```yaml
# catalog/environments/<env>.yaml, under overrides
policy:
  factory:
    enabled: true
```

Teams that start factory runs declare their own Scion project (the billing boundary) in `catalog/teams/<team>/team.yaml`:

```yaml
profile:
  team: <team>
  factory:
    scion_project: <team>-factory
    short: <team code>          # up to 6 characters: accounts fa-<team code>-<agent code>-<env>
```

Layer 3 then creates one service account per (team × agent) for that team (billed to it in
`principal_teams`), and both hub service accounts get `serviceAccountTokenCreator` on each.

```bash
uv run --frozen esmeralda catalog resolve --env <env> --write
make test-guards
```

*(Verified live: this is the configuration `dev` runs.)*

---

## 2. Apply order

The hub's service account is a layer-3 resource, and the token-creator bindings reference it, so there is no chicken-and-egg any more: a fresh environment applies in one pass.

```mermaid
flowchart LR
    L1["1. layer-1-projects"] --> L2["2. layer-2-networking"]
    L2 --> L3["3. layer-3-security<br/>(agent SAs + hub SA + bindings)"]
    L3 --> LLM["4. llm-gateway"]
    LLM --> IAP["5. iap-egress"]
    L3 --> HUB["6. factories/scion-hub<br/>(VM + IAP proxy)"]
```

```bash
uv run --frozen esmeralda build scion            # harness + IAP proxy images (Cloud Build)
uv run --frozen esmeralda apply layer-1-projects --env <env>
uv run --frozen esmeralda apply layer-2-networking --env <env>
uv run --frozen esmeralda apply layer-3-security --env <env>
uv run --frozen esmeralda apply layer-5-workloads/apigee/capabilities/llm-gateway --env <env>
uv run --frozen esmeralda apply layer-5-workloads/iap-egress --env <env>
uv run --frozen esmeralda apply layer-5-workloads/factories/scion-hub --env <env>
uv run --frozen esmeralda verify --env <env>
```

* Layer 3 creates the factory accounts only once layer 1 has output a factory project ID (`enable_agent_factory` is `false` until then), so planning layer 3 before layer 1 is harmless.
* The deployer needs `roles/compute.networkUser` on the factory subnet in the network host project to reserve the hub's internal address and create the VM there (layer 2 grants it only to the factory's Cloud Run service agent). An organization or Shared VPC administrator already has it; a narrower CI identity needs it granted.

*(Verified live in `dev` for layer 3 and `factories/scion-hub`: applied, re-planned 0/0/0. Layers 1, 2, `llm-gateway` and `iap-egress` were already applied, see Appendix A.)*

---

## 3. Deploy the hub with Terraform

With `integrations.scion.hub.vm.enabled = true`, the layer-5 unit `factories/scion-hub` ([`scion-hub-vm`](../../../infrastructure/modules/5-workloads/factories/scion-hub-vm/README.md)) creates:

* the VM `scion-hub-<name>`: Ubuntu 22.04 Shielded VM, no external IP, on the factory subnet with a reserved internal IP, tagged `hub.network_tag`, running as the layer-3 hub account, OS Login;
* a separate persistent data disk mounted at `/home/scion` (hub database, workspaces, local secrets), so replacing the VM keeps the hub state;
* the Cloud Run service `scion-hub-<name>-iap-proxy` with IAP enabled, Direct VPC egress on the factory subnet, its own service account with no project role, `run.invoker` for the IAP service agent only, and `iap.httpsResourceAccessor` for the members in `ESMERALDA_FACTORY_HUB_MEMBERS` (user-local env file, `user:<email>,group:<email>`; users also become hub admins).

The VM's startup script (re-run every 10 minutes, so metadata changes need no reboot) installs Docker, verifies and installs the pinned Scion release, writes `hub.env` (session secret generated on the VM) and `settings.yaml` (IAP proxy auth, `update_policy: disabled`, default identity mode **block**, telemetry defaults), runs the hub under systemd, seeds `GOOGLE_CLOUD_PROJECT` (an `llm-gateway` model project) and `GOOGLE_CLOUD_LOCATION=global` as hub env vars, and pulls two images **by digest**, adding the internal Root CA in a local layer: the harness, tagged `localhost/scion/scion-gemini-cli:latest` and `:<scion version>` (both names the stock `gemini-cli` harness-config resolves to), and the shell image, tagged `localhost/scion/scion-base:latest` and `:<scion version>` (the stock `shell` harness-config's image, used by the execution containers in 5.6).

Images: `uv run --frozen esmeralda build scion` builds, in Cloud Build, Scion's `core-base` → `scion-base` (the release's own binaries, checked against its `SHA256SUMS`) → `gemini-cli` image for the pinned release, Esmeralda's layers on top (`apps/harnesses/scion-gemini-cli`), and the IAP proxy (`extras/cloudrun-iap-proxy`), into the layer-0 repository. Esmeralda's layers add a pinned toolchain, each download checked against a SHA-256 in the Dockerfile: `uv`, Terraform (at least 1.12.2, which layer 2 needs), Terragrunt and `gh`. The harness also gets the `llm-gateway` auth-swap proxy; the shell image (pushed as `scion-base`) gets only the toolchain. Keep `_SCION_VERSION` in `.cloudbuild/scion-gemini-cli.yaml` and `.cloudbuild/scion-hub-iap-proxy.yaml` equal to `hub.vm.scion_version` (`make test-guards` checks it).

No credential is in either image. `gh` authenticates at runtime: when the project's GitHub App installation is bound (5.5), the hub injects a short-lived installation token for the project's repository as `GITHUB_TOKEN`, `sciontool` refreshes it before it expires, and Scion's `gh` wrapper (`/usr/bin/gh`) passes the current token to the real binary. Don't set `GH_TOKEN` in project or template env vars: the wrapper treats it as an override and stops using the refreshed App token. Without a bound installation, `gh` runs unauthenticated.

**Telemetry** (`hub.vm.agent_telemetry`, on by default): `settings.yaml` turns on Scion telemetry with a GCP destination in the factory project, so the hub UI shows logs, token usage and metrics.

* Each agent's `sciontool` exports the agent's logs, metrics and traces to Cloud Logging, Monitoring and Trace with the agent's own service account. Layer 3 grants each factory agent account `roles/logging.logWriter`, `roles/monitoring.metricWriter` and `roles/cloudtrace.agent` on the factory project only.
* The gemini-cli provisioner points gemini-cli's native telemetry at `sciontool`'s collector on `127.0.0.1:4317`. Token usage comes from it. Prompts are never exported.
* The hub sends its own logs to Cloud Logging (`cloud_logging`).
* The Logs and Metrics tabs read these back with the hub's account. Layer 3 grants the hub accounts `roles/logging.viewer` and `roles/monitoring.viewer` on the factory project.
* Leave each Scion project's telemetry on **Use hub default**.

Open the hub at the proxy URL (`uv run --frozen esmeralda status --env <env> --unit layer-5-workloads/factories/scion-hub --output hub_url`).

*(Verified live in `dev` on a second hub next to the existing one: release verified and installed, `/healthz` healthy with the co-located broker, the proxy answers unauthenticated requests with the IAP sign-in redirect and has no `allUsers` binding, the harness ran from the Artifact Registry digest, and a harness container's `llm_gateway_proxy.py`, minting tokens for the builder account through the hub account's token-creator grant, got HTTP 200 from `llm-gateway`.)*

---

## 5. Hub UI configuration (manual today)

> **Manual today:** Terraform provisions the VM, IAM, and IAP proxy, and `esmeralda factory sync` reconciles env vars, skills, templates, and project settings from the catalog — but the steps below still have to be performed **manually in the Hub web UI** once per hub/project (through the IAP proxy URL, signed in as an `admin_email` user).

| Step | Automated or manual today | Where |
|---|---|---|
| Experiments (`hub.conduit`, `hub.exec_containers`, `hub.command_requests`) | **Manual** | Admin → Server Config → Experiments |
| Project creation (`<team>` slug, Git repo, Clone per agent) | **Manual** | Projects → New Project |
| GitHub App setup + project installation binding | **Manual** | Admin → Server Config → GitHub App + Project → GitHub |
| Registering team GCP service accounts (when using a Scion token) | **Manual** | Project Settings → Project Resources → GCP Service Accounts |
| Project default model (`gemini-3.7-flash`) | **Manual** | Project Settings → Configuration → General |
| Env vars, `FACTORY_SA_*`, `esmeralda-rules` skill, 7 agent templates, roles, Assign mode | **Automated** | `uv run --frozen esmeralda factory sync --env <env>` |
| Human execution container (`dev-exec`) + ADC login | **Manual** | New Agent (`shell`, GCP Identity `Block`) + Profile → Settings + IAP SSH |

### 5.1 Experiments

**Admin → Server Config → Experiments**:
* **Required for approved commands (`esmeralda-dev-tester` + `dev-exec`):** enable `hub.conduit`, `hub.exec_containers`, and `hub.command_requests`.
* **Optional:** `hub.triggers` and `hub.github_triggers` (only needed if you plan to schedule or trigger runs automatically; not required for manual/lead-driven issue loops).
* **Keep off:** `hub.port_view` (does not work behind IAP).

Reload the browser page (`F5`) after saving so the front-end refreshes its feature flags (for example, the **Execution container** card in Profile Settings only appears once the browser sees `hub.exec_containers` enabled).

### 5.2 Server & project defaults for agents

* **Admin → Server Config** (hub defaults):
  * **Default GCP identity mode: Block.** Never Passthrough: passthrough would hand every sandbox the hub VM's own service account.
  * **Default harness config: `gemini-cli`.**
* **Project Settings → Configuration → General** (after creating the project in 5.3):
  * **Default Model:** select or enter `gemini-3.7-flash` and click **Save Configuration**. Setting this at the project level survives hub restarts (unlike editing the `medium` alias in the stock `gemini-cli` harness-config).
* **Project Settings → Configuration → Auth & Security**:
  * **Default Agent Role:** `Baseline — Standard access`
  * **Maximum Agent Role:** `Full — Full access (admin only)` (required so `esmeralda-lead` can dispatch child agents with `--role baseline`; `esmeralda factory sync` also enforces these).

*(Done live by hand.)*

### 5.3 Project

**Projects → New Project**, one per team that runs the factory, with the slug from its `team.yaml` `factory.scion_project` (`esmeralda factory status --env <env>` lists the missing ones):
* **Workspace Type:** `Git Repository`, with the HTTPS URL of your repository (we use a fork for the issue loop).
* **Workspace Mode:** `Clone per agent`.
* **GitHub Token:** leave empty when the GitHub App (5.5) provides installation tokens; for a quick test against a public repository, an unauthenticated clone also works.

*(Done live by hand.)*

### 5.4 Sync the team projects (`esmeralda factory sync`)

The rest of each team project comes from the catalog.

1. **Register the team's GCP service accounts (required when authenticating with a Scion token):** Scion User Access Tokens (`scion_pat_...`) intentionally cannot register new GCP service accounts (`gcp_service_account:manage` is restricted to interactive admin sessions). In **Project Settings → Project Resources → GCP Service Accounts** (scroll the resource tabs right with `>` if needed), click **+ Register Existing** for each of the team's agent accounts (`fa-<team code>-<agent code>-<env>@<factory-project-id>.iam.gserviceaccount.com`, GCP project `<factory-project-id>`), then click **Verify** on each. Verification succeeds only after layer 3 has granted the hub's account `roles/iam.serviceAccountTokenCreator` on each account.
2. **Create a short-lived Scion User Access Token** (until the IAP programmatic OAuth client is configured; see [6.1](scion-factory.md#sync-the-hub-from-the-catalog)): in **Profile → Access Tokens**, select the team project, pick a short expiration (e.g. 1–7 days), and grant one of the minimal scope sets below (verified against Scion `v0.4.0-preview.5`):
   * **Read-only (`status`, `sync --dry-run`, `logs`, `conversations`):** `project:list`, `project:read`, `gcp_service_account:list`, `gcp_service_account:read`, `template:list`, `template:read`, `skill:list`, `skill:read`, `agent:list`, `agent:read`, `inbox:read`.
   * **Full CLI operator (`sync`, `start --role baseline`, `logs`, `conversations`, cleanup — 13 checkboxes using Scion's umbrella aliases):**
     * **Umbrella aliases (3):** `agent:manage` (`create`/`delete`/`lifecycle`/`list`/`message`/`read`), `template:manage` (`create`/`delete`/`list`/`read`/`update`), `skill:manage` (`create`/`delete`/`list`/`read`/`register`/`update`). *(`project:manage` is not an umbrella alias — it only manages project membership and is not needed.)*
     * **Project (3):** `project:list`, `project:read`, `project:update` *(project env vars use `project:read`/`project:update`; there is no separate `env:*` scope)*.
     * **Service accounts (4):** `gcp_service_account:list`, `gcp_service_account:read`, `gcp_service_account:verify`, `gcp_service_account:assign`.
     * **Harness config (2):** `harness_config:list`, `harness_config:read` *(required for User Access Tokens to create `baseline` agents via `factory start`)*.
     * **Inbox (1):** `inbox:read` *(for `factory conversations` and hub notifications, section 7)*.
     * **Optional (+1, for `factory look` live terminal capture):** `agent:attach` *(not included in `agent:manage`)*.
   * Save it in your user-local env file (`~/.config/esmeralda/env`, never in the repository) as `ESMERALDA_SCION_HUB_TOKEN=scion_pat_...`.
3. **Preview, sync, and verify zero drift:**

```bash
uv run --frozen esmeralda factory sync --env dev --dry-run
uv run --frozen esmeralda factory sync --env dev
uv run --frozen esmeralda factory status --env dev
```

`sync` publishes the model gateway env vars (`GOOGLE_CLOUD_PROJECT` is the layer-1 CX agents project, a `model_projects` entry of `llm-gateway`; `GOOGLE_CLOUD_LOCATION=global`), `ESMERALDA_BILLED_TEAM` / `ESMERALDA_BILLED_COST_CENTER`, `FACTORY_SA_<AGENT>`, the `esmeralda-rules` skill (with auto-inject), one template per agent, and turns on **Assign Service Account** with the team's lead account as default. `status` should report `0 drift item(s) — In sync.` Run `status` again after a hub restart. *(Verified live in `dev` against the Terraform-managed hub.)*

### 5.5 GitHub App

1. In GitHub, create a GitHub App with the least privilege: **Contents** read and write, **Pull requests** read and write, **Metadata** read (plus **Issues** only if you target the upstream repo directly; forks disable Issues by default). Nothing else (no administration, no merge rights).
2. **Setup URL:** `https://<hub-proxy-url>/github-app/setup`.
3. **Webhook: leave it disabled.** GitHub cannot deliver webhooks to a hub behind IAP (it can't pass the IAP login), so event triggers do not fire in this topology. Delivering them would need a separate, non-IAP ingress that forwards only `POST /api/v1/webhooks/github` and checks the HMAC signature; see [`integrations/scion/triggers/README.md`](../../../integrations/scion/triggers/README.md).
4. Generate a private key (`.pem`).
5. In the Hub, **Admin → Server Config → GitHub App Configuration**: enter the App ID, paste the PEM, save, and delete the local `.pem`.
6. Restart the hub once if needed so the token minter picks up the key: `sudo systemctl restart scion-hub.service`.
7. Install the App on the target repository (or personal fork).
8. Back in the Hub, under **Installations**, click **Discover from GitHub** and confirm the installation appears as `active`.
9. **Bind the installation to the project:** open **Projects → `<project>` → GitHub → Connection**, click **Bind installation**, select the installation, and confirm status is **Connected / Active**. Back in **Admin → Server Config → Project Associations**, click **Refresh** and confirm the project appears with `admin_binding`, `WRITE: yes`, and `STATUS: authorized`.

*(Done live by hand, on a fork; webhook delivery not available behind IAP, as described.)*

### 5.6 Approved Commands: the human's execution container

For `esmeralda-dev-tester`'s human-approved commands (see [`integrations/scion/approved-commands/README.md`](../../../integrations/scion/approved-commands/README.md)), each approver starts a personal **shell** execution container (for example `dev-exec`):

> **Execution container image:** the built-in `shell` harness runs `localhost/scion/scion-base:latest` (or `:<scion-version>`). `converge.sh` provides both tags from Esmeralda's `scion-base` image (`hub.vm.shell_image`): Scion's `scion-base` for the pinned release plus the same pinned toolchain as the harness (`uv`, Terraform, Terragrunt, `gh`), built by `esmeralda build scion`, pulled by digest and given the internal Root CA. No manual tag is needed. `docker image inspect -f '{{ index .Config.Labels "dev.esmeralda.source" }}' localhost/scion/scion-base:latest` on the VM shows the Artifact Registry digest it comes from. A container created before the image changed keeps its old image until it is recreated.

1. **Create the container:** **Projects → `<project>` → New Agent**:
   * **Agent Name:** `dev-exec`
   * **Harness Config:** choose **Other...** and enter `shell` (or select **Execution container (shell)** once the UI refreshes after enabling `hub.exec_containers`).
   * **Additional Options → Auth & Security → GCP Identity:** change from `Assign Service Account` to **`Block`** so the container never inherits the project's default agent service account and only acts with your human ADC credentials.
2. **Register as your execution container:** open **Profile → Settings** (`/profile/settings`), locate the **Execution container** card (reload the page with `F5` if it does not appear after enabling `hub.exec_containers`), and select `dev-exec` (or run `scion exec-container set dev-exec` from an authenticated CLI).
3. **Log in to Google Cloud inside the container:** the Hub's web terminal is awkward for this (`Shift`-drag copies tmux pane borders, and `Ctrl+V` drops leading characters). Run the one-time login over IAP SSH instead; the trailing `-- -t` allocates a TTY so `docker exec -it` works:

```bash
gcloud compute ssh scion-hub-<hub-name> --zone=<zone> --project=<factory-project-id> --tunnel-through-iap \
  --command="sudo docker exec -it -u scion <project>--dev-exec gcloud auth application-default login --no-launch-browser" -- -t
gcloud compute ssh scion-hub-<hub-name> --zone=<zone> --project=<factory-project-id> --tunnel-through-iap \
  --command="sudo docker exec -u scion <project>--dev-exec gcloud auth application-default set-quota-project <quota-project-id>"
```

*(Done live by hand.)*

---

## 6. Verification

1. **Hub health** (on the VM): `curl -s http://localhost:8080/healthz` reports healthy. Through the proxy URL, the browser shows the IAP login and then the Hub UI. *(Verified live.)*
2. **Esmeralda still green:** `uv run --frozen esmeralda verify --env <env>` passes. *(Verified live after the layer-3, `llm-gateway` and `iap-egress` applies.)*
3. **A governed model call returns 200.** From the VM (or a sandbox), mint an ID token for a team's agent account with the email claim and call `llm-gateway`:
   ```bash
   gcloud auth print-identity-token \
     --impersonate-service-account=fa-<team-code>-bld-<env>@<factory-project-id>.iam.gserviceaccount.com \
     --audiences=https://apigee.<domain> --include-email
   ```
   ```bash
   curl -sS --cacert internal-ca.pem -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
     -d '{"contents":[{"role":"user","parts":[{"text":"Say hi"}]}]}' \
     https://apigee.<domain>/llm/v1beta1/projects/<model-project-id>/locations/global/publishers/google/models/gemini-3.7-flash:generateContent
   ```
   Expect HTTP 200. Typical failures: 401 (token without email, wrong audience, expired), 403 `caller_not_allowed` (`llm-gateway` not applied after layer 3), 403 `target_not_allowed` (project not in `model_projects`, location or model not allowed), 429 (role token quota). Then start an agent from the UI and give it a prompt: the sandbox's `llm_gateway_proxy.py` does the same exchange. *(Verified live: HTTP 200 for the builder account, including `:streamGenerateContent?alt=sse`.)*
4. **The usage row is billed to team `factory`.** In BigQuery, dataset `esmeralda_usage_<env>` in the governance project:
   ```sql
   SELECT * FROM `<governance-project-id>.esmeralda_usage_<env>.vw_usage_billable`
   WHERE billed_team = 'factory'
   LIMIT 10
   ```
   Expect `billed_team = factory` with attribution `principal_table`; the matching raw row in `usage_events` has workload `esmeralda-builder` and `caller_verified = true`. *(Verified live, for the builder account.)*

---

## 7. Debugging agents

When a run stops early or produces nothing, start from the Hub UI, then use the `esmeralda factory` debugging commands. They are read-only, reuse the `--auth` of `factory status` (section 5.4), and need no Scion CLI.

### 7.1 What the Hub UI shows

| Tab | Shows | Note |
| :--- | :--- | :--- |
| **Status** | Phase (running, stopped), activity (working, waiting for input, limits exceeded), exit code, model-call and turn counters | The counters come from the agent's hooks. A gemini-cli run can count several model calls per request, and turns stay at `0` until the agent ends its first turn |
| **Logs** | Cloud Logging entries for the agent | Empty unless the hub can query Cloud Logging and the agents export telemetry. `esmeralda factory logs` reads the agent's `agent.log` instead, which is always there |
| **Messages** | Hub notifications: state changes, input needed, limits exceeded | These are notifications, not a conversation |
| **Chat** | Conversations (direct and project groups) | Often empty, see below |
| **Terminal** (look, attach) | The agent's live tmux session | Only while the agent runs |

**Why the chat can be empty.** A lead delegates by starting each child with `scion start <name> ... "<task>"`. The task becomes the child's initial prompt (`appliedConfig.task`), not a chat message, so a run can dispatch several agents without a single chat message. The task given to the lead at creation does not open a direct conversation either. To see who started whom and with what brief, use `esmeralda factory conversations`, which prints each agent's creator, lineage and initial task.

**Look and attach need a running agent.** A stopped container has no tmux session. For a stopped agent, read its `agent.log` (`factory logs`) or run the post-mortem (`factory inspect`).

### 7.2 The commands

```bash
uv run --frozen esmeralda factory logs <agent> --env <env> [--tail 200]
uv run --frozen esmeralda factory look <agent> --env <env> [--lines 100]
uv run --frozen esmeralda factory conversations [<agent>] --env <env> [--team <team>] [--full]
uv run --frozen esmeralda factory inspect <agent> --env <env> [--team <team>] [--no-workspace]
```

| Command | What it shows | Works on a stopped agent |
| :--- | :--- | :--- |
| `logs` | The agent's `agent.log` through the hub (hub → broker), the same file `scion logs` reads: provisioning, the model and tool events from the hooks, status changes and the exit reason | Yes |
| `look` | The agent's current terminal (`scion look`); for a suspended agent, the screen the hub saved | No: prints why and exits `1` |
| `conversations` | Every agent of the team project with its phase, template, creator, lineage and initial task, the project's conversations and their messages, and your hub notifications | Yes |
| `inspect` | A post-mortem over IAP SSH to the hub VM (below) | Yes, it is meant for stopped agents |

Reading conversations and notifications with a Scion access token needs its `inbox:read` scope. Without it, `conversations` still prints the agents and their tasks, with a warning.

`inspect` is strictly read-only. It reaches the hub VM with `gcloud compute ssh --tunnel-through-iap` (VM, zone and project come from the Terraform outputs), lists the agent's container, and uses only `docker cp` and `docker logs`: it never starts a container and never runs anything inside one. It copies:

* the gemini-cli session history (the `chats/session-*.jsonl` files in the agent's gemini-cli home), `task.md`, `session-metrics.json` and the container log. The Scion token and harness secrets are never copied;
* unless `--no-workspace`, the git state of `/workspace`: `git status`, `log`, `stash`, the uncommitted diff (new files included) and the diff of commits ahead of `origin`. Git runs on a throwaway copy on the VM, with heavy caches (`.venv`, `.terraform`, ...) left out and the copy's git config replaced, so nothing in the agent's repository can run. The copy streams the whole workspace and can take a minute or two.

The files land in `~/.cache/esmeralda/factory-inspect/<agent>/<UTC time>/` (mode `0700`; `--out` elsewhere, never inside the repository), next to a `summary.json`. The printed summary has the model responses and tokens, the tool calls by tool, the last actions, any tool call waiting for a shell confirmation or never finished, the exit reason, and the changed files and commits.

*(Verified live in `dev` on two stopped agents: `logs`, `conversations` and `inspect` return their data, and `look` prints the not-running message.)*

---

## 8. Teardown

*(Not verified: we have not torn down the factory yet.)*

**Export each run's conversation before you delete its agents** (at teardown, and after any run you clean up): deleting an agent drops its messages from the hub, so the plan, the slice status lines and the review verdicts go with it. Download the conversation from the Hub UI (**Chat**, open the conversation, download), or save the output of `uv run --frozen esmeralda factory conversations --env <env> --full` where your version of the CLI has that command. Keep the export outside the repository.

1. **Hub and proxy (Terraform, section 3):** while `hub.vm.enabled` is still `true`, run `terragrunt destroy` in `infrastructure/live/<env>/layer-5-workloads/factories/scion-hub` (an excluded unit is skipped, so destroy first), then set `hub.vm.enabled = false`. This deletes the VM, the data disk (and the hub database on it) and the proxy. **Hub and proxy (legacy installer, Appendix A):** run the same changed installer with `--delete` and the same config and environment variables:
   ```bash
   <patched-scion>/scripts/single-node-vm/deploy.sh --delete --config <config.json>
   ```
   It removes the VM, the Cloud Run proxy and their service accounts. Local images go with the VM disk. Check afterwards that nothing named `scion-hub-<hub-name>*` is left in the factory project, and that it did not try to delete NAT or firewall resources it never created.
2. **Terraform:** set `integrations.enabled = []` in `env.yaml`, set `factory-llm` back to `example: true` (remove the override), run `uv run --frozen esmeralda catalog resolve --env <env> --write`, then plan and apply in **reverse** order, with the destroy guard's `--allow-destroy`: `iap-egress`, `llm-gateway`, `layer-3-security`, `layer-2-networking`, `layer-1-projects`. Layer 1 deletes the factory project (`deletion_policy = "DELETE"`), which the project then keeps in its 30-day pending-deletion state.

---

## 9. Known gaps and what will be automated

| Gap today | Planned |
| :--- | :--- |
| `runtime = "gke"` is not wired | [`scion-gke`](../../../infrastructure/modules/5-workloads/factories/scion-gke/README.md) is the longer-term path and fails the plan until it is wired |
| The harness-config record on the hub still names the local tag; the VM re-tags the Artifact Registry digest (plus the CA layer) under it | Point the hub's `gemini-cli` harness-config straight at the digest once `esmeralda factory sync` owns harness-configs |
| Hub server settings, experiments, project creation and harness config are clicked in the UI, and a hub restart resets the harness config (team projects themselves are synced by `esmeralda factory sync`) | Extend `esmeralda factory sync` to own them declaratively and re-apply after restarts |
| `esmeralda factory` reaches the hub through an IAP SSH tunnel with a Scion token, which cannot register GCP service accounts | Allow an IAP programmatic OAuth client on the hub proxy (Terraform) so `--auth iap` acts as the signed-in admin with no Scion token |
| GitHub webhooks can't reach a hub behind IAP | A dedicated webhook ingress that accepts only signed `POST /api/v1/webhooks/github` |
| The factory reaches models only through Apigee `llm-gateway` | A path for environments without Apigee |

---

## Appendix A. Legacy: Scion's single-node VM installer

How `dev` first ran the hub, before section 3 existed: Scion's installer with local Shared VPC changes, and the harness built by hand on the VM. Kept for environments that still run such a hub; new environments use section 3. With this path, set `hub.adopt_existing_service_account = true` so layer 3 adopts the account the installer created.

### A.1 Deploy the hub with Scion's single-node VM installer

#### A.1.1 Pin the release

Use a tagged Scion release, not the nightly channel, and turn auto-update off:

```bash
git -C <scion-clone> fetch --tags
git -C <scion-clone> checkout v0.4.0-preview.5
```

`dev` runs `v0.4.0-preview.5`. Building images on the VM needs at least `v0.3.0-preview.4`, and the release must publish `SHA256SUMS`. Check what is running: the hub's `/healthz` reports `scionVersion` (or run `scion version` on the VM). *(Verified live: `/healthz` reports `v0.4.0-preview.5`. Note: the local changes in 3.2 were made to an installer copy from a newer nightly checkout than the tag; apply them to the `deploy.sh` of the tag you deploy.)*

#### A.1.2 What to change in `deploy.sh` for a Shared VPC

Scion's `scripts/single-node-vm/deploy.sh` assumes a network named `default` **in the target project**, and creates its own Cloud Router, Cloud NAT and firewall rules there. Esmeralda's projects are Shared VPC service projects, and the factory project is created with `auto_create_network = true`, so it **does** have a local `default` VPC: the unchanged script would succeed on the wrong network, create a NAT there, and its sandboxes could neither resolve nor reach `*.<domain>`.

We changed a local copy of the script by hand (it is not published as a fork). The changes, described generically, are:

| Spot in the script | Upstream behavior | Change for a Shared VPC |
| :--- | :--- | :--- |
| Network check (before any resource is created) | Requires a `default` network in the project | When a host project is given, check that the factory subnet exists in the host project and region instead, and use the full URIs `projects/<net-host-project-id>/global/networks/<shared-vpc>` and `projects/<net-host-project-id>/regions/<region>/subnetworks/<factory-subnet>` for everything below |
| Cloud Router / Cloud NAT | Looks for, or creates, a NAT for `default` | Skip it entirely. Esmeralda's NAT covers all subnets of the Shared VPC (`ALL_SUBNETWORKS_ALL_IP_RANGES`), so the VM already has egress for package and image downloads |
| IAP SSH firewall rule and `tcp:8080` firewall rule | Created in the project's `default` network | Skip both. Firewall rules of a Shared VPC live in the host project, and Terraform owns them: layer 2 creates the `tcp:8080` rule from the factory subnet to `hub.network_tag`, and IAP SSH is already allowed network-wide |
| `gcloud compute instances create` | `--network=default --subnet=default` | `--network=<network URI> --subnet=<subnet URI>` (keep `--no-address`) |
| `gcloud beta run deploy` of the IAP proxy | `--network=default --subnet=default` | The same URIs, so the proxy's Direct VPC egress lands on the factory subnet |

In our copy, the switch is three environment variables (host project, network name, subnet name); when they are unset the script behaves as upstream. Keep such a copy **outside** your repository: it is a modified third-party script.

Layer 2 names the factory subnet `sb-esmeralda-factory-<env>`; get the network name from `uv run --frozen esmeralda status --env <env> --unit layer-2-networking`.

*(Done live by hand: the hub VM and the proxy run on the factory subnet with no public IP.)*

#### A.1.3 Installer config and run

A config file (also outside the repo), with placeholders:

```json
{
  "hub_name": "<hub-name>",
  "project_id": "<factory-project-id>",
  "region": "<region>",
  "machine_size": "small",
  "disk_size_gb": 200,
  "chat_plugins": [],
  "container_images": { "source": "build", "registry": "", "force_rebuild": false },
  "admin_email": "<your-org-email>",
  "hub_sa_minting": false,
  "update_policy": "disabled",
  "release_channel": ""
}
```

* `machine_size: small` is an `e2-standard-4`; 200 GB is the smallest disk the installer offers.
* `hub_sa_minting: false` keeps `roles/iam.serviceAccountAdmin` **off** the hub's service account. The factory uses Esmeralda's per-role accounts in **assign** mode instead of letting the hub mint accounts.
* `update_policy: disabled` keeps the pinned version (the default channel is `nightly`).

```bash
<patched-scion>/scripts/single-node-vm/deploy.sh --version v0.4.0-preview.5 \
  --config <config.json> --update-policy disabled
```

It takes about 15 to 25 minutes (it also builds the default images on the VM). It creates the VM `scion-hub-<hub-name>` (Ubuntu, Shielded VM, no external IP), the service account `scion-hub-<hub-name>@<factory-project-id>.iam.gserviceaccount.com` (logging, monitoring, trace, Artifact Registry writer, Vertex AI user), the hub as the systemd unit `scion-hub.service` with embedded SQLite on the VM disk and a co-located Docker broker, and the Cloud Run service `scion-hub-<hub-name>-iap-proxy` with IAP on, Direct VPC egress, and no unauthenticated access. Open the Hub UI at the proxy's `run.app` URL.

Now set `integrations.scion.hub.service_account_id = "scion-hub-<hub-name>"` and `hub.adopt_existing_service_account = true`, and apply layer 3 (section 2).

---

### A.2 Harness image built on the VM: CA and tag gotchas

The VM build only produces Scion's `core-base`, `scion-base` and the default harness image. Gemini CLI needs its own build, then Esmeralda's derived image ([`apps/harnesses/scion-gemini-cli/`](../../../apps/harnesses/scion-gemini-cli/README.md)) that starts `llm_gateway_proxy.py`. Run these **on the VM** (`gcloud compute ssh scion-hub-<hub-name> --zone=<zone> --project=<factory-project-id> --tunnel-through-iap`):

1. **Build the stock Gemini CLI harness** with the same driver the installer uses:
   ```bash
   sudo bash /opt/scion-image-build/build-release-images.sh v0.4.0-preview.5 \
     --src-dir /opt/scion-image-src/v0.4.0-preview.5 --also-tag latest --force-latest \
     -- --builder local-docker --registry localhost/scion --target scion-gemini-cli
   ```
   This yields `localhost/scion/scion-gemini-cli:v0.4.0-preview.5` and `:latest`. About 10 minutes.
2. **Build Esmeralda's derived image** from a copy of `apps/harnesses/scion-gemini-cli/` on the VM:
   ```bash
   sudo docker build --build-arg BASE_IMAGE=localhost/scion/scion-gemini-cli:latest \
     -t localhost/scion/scion-gemini-cli-esmeralda:latest <copy-of-apps/harnesses/scion-gemini-cli>
   ```
3. **Add the internal Root CA.** Sandboxes call `https://apigee.<domain>`, whose certificate comes from Esmeralda's internal CA. Get the PEM from the layer-3 output (`uv run --frozen esmeralda status --env <env> --unit layer-3-security`, output `internal_ca_cert_pem`), copy it to the VM (`gcloud compute scp ... --tunnel-through-iap`), and bake it in a **local, untracked** build on the VM: a two-line Dockerfile `FROM localhost/scion/scion-gemini-cli-esmeralda:latest` + `COPY internal-ca.pem /etc/esmeralda/internal-ca.pem`, tagged back as `localhost/scion/scion-gemini-cli-esmeralda:latest`. Never commit the PEM. (Mounting it at runtime also works, but the hosted broker's mounts are another manual setting.)
4. **Point the harness config at the image.** Edit `/home/scion/.scion/harness-configs/gemini-cli/config.yaml` on the VM: set `image: localhost/scion/scion-gemini-cli-esmeralda:latest`, `model: gemini-3.7-flash`, and point the `medium` alias at `gemini-3.7-flash` (upstream maps it to an older model).
5. **Gotcha: the broker launched the stock versioned tag anyway.** In `dev`, the hosted broker started `localhost/scion/scion-gemini-cli:v0.4.0-preview.5` regardless of the edited `image`. The workaround is to make that tag point at the Esmeralda image:
   ```bash
   sudo docker tag localhost/scion/scion-gemini-cli-esmeralda:latest \
     localhost/scion/scion-gemini-cli:v0.4.0-preview.5
   ```
   This overwrites the stock tag. If you rebuild later, rebuild step 1 first (or pin `BASE_IMAGE` to the stock image digest), or the derived image ends up layered on itself.
6. **Gotcha: a hub restart resets the harness config.** The hub keeps a copy of harness configs in its database and, on `sudo systemctl restart scion-hub.service`, re-syncs it to the upstream defaults (the `medium` alias goes back to the older model). After every restart, re-check **Hub Resources → Harness Configs → `gemini-cli`** in the UI, and keep `model: gemini-3.7-flash` explicit in the agent templates (`apps/factory/agents/*/scion-agent.yaml`) so agents don't depend on the alias.

*(Done live by hand: steps 1 to 6 in `dev`. Verified live: the harness config at `/home/scion/.scion/harness-configs/gemini-cli/config.yaml` with `image`, `model` and the `medium` alias set as in step 4. Cloud Build of the image, `.cloudbuild/scion-gemini-cli.yaml`, is the intended path but was not used for the VM.)*

---

**Next:** back to **[6.1 Governed Agent Factory](scion-factory.md)**, or continue to **[7.1 Make Targets](../reference/make-targets.md)**.
