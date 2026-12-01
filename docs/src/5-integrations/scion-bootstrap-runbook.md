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
| One service account per factory role, and `serviceAccountTokenCreator` on each for the hub's service account | Terraform, layer 3 | `esmeralda apply layer-3-security` |
| Role accounts in `allowed_callers` and `caller_workloads` (`esmeralda-<role>`) | Terraform, layer 5 | `esmeralda apply .../llm-gateway` |
| Role accounts in `principal_teams` (team `factory`) | Terraform, layer 5 | `esmeralda apply iap-egress` |
| Hub VM, hub service account, Cloud Run IAP proxy and its service account | **Out of band** | Scion's `scripts/single-node-vm/deploy.sh`, changed by hand (section 3) |
| Harness images on the VM | **Out of band** | Docker on the VM (section 4) |
| Hub settings, experiments, project, GitHub App | **Out of band** | Hub web UI (section 5) |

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
      network_tag        = "scion-hub-<hub-name>"  # tag deploy.sh puts on the hub VM
      service_account_id = ""                      # set to "scion-hub-<hub-name>" AFTER the hub is deployed (section 2)
    }
    roles = ["builder", "reviewer", "lead", "dev-tester"]
  }
}
```

| Field | Environment-specific? | Value |
| :--- | :--- | :--- |
| `subnet_cidr` | **Yes** | A `/24` that overlaps none of your Shared VPC ranges (core, proxy-only, PSC, PSC interface, PSA, partner NAT). Check with `gcloud compute networks subnets list --project=<net-host-project-id>`. |
| `hub.network_tag` | **Yes** | Scion's VM installer names the VM, its network tag and its service account `scion-hub-<hub_name>` (`hub_name` from the installer config; the account ID is cut to 30 characters). Set the tag to that value so the layer-2 firewall rule targets the VM. |
| `hub.service_account_id` | **Yes** | The account ID (the part before `@`) of the hub VM's service account, `scion-hub-<hub_name>`. Layer 3 builds the email as `<id>@<factory-project-id>.iam.gserviceaccount.com`. Leave it `""` until that account exists (section 2). |
| `roles` | No | Any subset of the four roles. Each must also be a caller in `catalog/teams/factory/callers.yaml`. |

Then clear the catalog `example` flag so the role accounts compile into `principal_teams`, and regenerate the resolved catalog. `make test-guards` fails when the toggle and this override disagree:

```yaml
# catalog/environments/<env>.yaml, under overrides.targets
factory-llm:
  example: false
```

```bash
uv run --frozen esmeralda catalog resolve --env <env> --write
make test-guards
```

*(Verified live: this is the configuration `dev` runs.)*

---

## 2. Apply order, and the chicken-and-egg

The layer-3 `serviceAccountTokenCreator` bindings name the **hub's** service account as their member, and that account is created by Scion's installer, not by Terraform. The installer, in turn, needs the factory project (layer 1) and the subnet, firewall and Cloud Run service agent IAM (layer 2). So the order is:

```mermaid
flowchart LR
    L1["1. layer-1-projects"] --> L2["2. layer-2-networking"]
    L2 --> HUB["3. Deploy the hub VM<br/>(creates scion-hub-&lt;name&gt; SA)"]
    HUB --> L3["4. layer-3-security<br/>(hub.service_account_id set)"]
    L3 --> LLM["5. llm-gateway"]
    LLM --> IAP["6. iap-egress"]
```

```bash
uv run --frozen esmeralda plan layer-1-projects --env <env>
uv run --frozen esmeralda apply layer-1-projects --env <env>
uv run --frozen esmeralda plan layer-2-networking --env <env>
uv run --frozen esmeralda apply layer-2-networking --env <env>
# 3. deploy the hub (section 3), then set integrations.scion.hub.service_account_id
uv run --frozen esmeralda plan layer-3-security --env <env>
uv run --frozen esmeralda apply layer-3-security --env <env>
uv run --frozen esmeralda apply layer-5-workloads/apigee/capabilities/llm-gateway --env <env>
uv run --frozen esmeralda apply layer-5-workloads/iap-egress --env <env>
uv run --frozen esmeralda verify --env <env>
```

What the Terraform in `factory_identities.tf` and the layer-3 `terragrunt.hcl` actually does, so you can choose:

* Layer 3 creates the role accounts only once layer 1 has output a factory project ID (`enable_agent_factory` is `false` until then), so planning layer 3 before layer 1 is harmless.
* The token-creator bindings exist only when `hub.service_account_id` is non-empty. Terraform does **not** check that the account exists: it builds the email from the ID and the factory project ID.
* If you set `hub.service_account_id` **before** the hub is deployed, the plan succeeds but the apply of `google_service_account_iam_member.factory_hub_token_creator` is expected to fail, because the IAM API rejects a policy whose member is a service account that does not exist. *(Not verified: in `dev` the bindings were applied after the hub existed.)*
* So either keep `service_account_id = ""` and apply layer 3 early (the role accounts get created, without bindings), then set it and re-apply layer 3 after the hub install; or apply layer 3 only after the hub install, as in the diagram. Both end in the same state. `llm-gateway` and `iap-egress` need the role accounts (layer 3 outputs), not the bindings.

*(Verified live: in `dev` the units were applied as layer 1 → layer 2 → hub install → layer 3 with bindings → `llm-gateway` → `iap-egress`, and all of them re-plan 0/0/0.)*

---

## 3. Deploy the hub with Scion's single-node VM installer

### 3.1 Pin the release

Use a tagged Scion release, not the nightly channel, and turn auto-update off:

```bash
git -C <scion-clone> fetch --tags
git -C <scion-clone> checkout v0.4.0-preview.5
```

`dev` runs `v0.4.0-preview.5`. Building images on the VM needs at least `v0.3.0-preview.4`, and the release must publish `SHA256SUMS`. Check what is running: the hub's `/healthz` reports `scionVersion` (or run `scion version` on the VM). *(Verified live: `/healthz` reports `v0.4.0-preview.5`. Note: the local changes in 3.2 were made to an installer copy from a newer nightly checkout than the tag; apply them to the `deploy.sh` of the tag you deploy.)*

### 3.2 What to change in `deploy.sh` for a Shared VPC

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

### 3.3 Installer config and run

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

Now set `integrations.scion.hub.service_account_id = "scion-hub-<hub-name>"` and continue with layer 3 (section 2).

---

## 4. Harness image: build, CA, and the tag gotchas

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
6. **Gotcha: a hub restart resets the harness config.** The hub keeps a copy of harness configs in its database and, on `sudo systemctl restart scion-hub.service`, re-syncs it to the upstream defaults (the `medium` alias goes back to the older model). After every restart, re-check **Hub Resources → Harness Configs → `gemini-cli`** in the UI, and keep `model: gemini-3.7-flash` explicit in the role templates (`integrations/scion/templates/*/scion-agent.yaml`) so agents don't depend on the alias.

*(Done live by hand: steps 1 to 6 in `dev`. Verified live: the harness config at `/home/scion/.scion/harness-configs/gemini-cli/config.yaml` with `image`, `model` and the `medium` alias set as in step 4. Cloud Build of the image, `.cloudbuild/scion-gemini-cli.yaml`, is the intended path but was not used for the VM.)*

---

## 5. Hub UI configuration

All in the Hub web UI (through the IAP proxy URL), signed in as the `admin_email` user.

### 5.1 Experiments

**Admin → Server Config → Experiments**: enable `hub.triggers`, `hub.github_triggers`, `hub.conduit`, `hub.exec_containers` and `hub.command_requests`. Keep `hub.port_view` off behind IAP.

*(Done live, but in `dev` we set these directly in the hub's database rather than through the UI; the UI path is Scion's documented one and was not clicked through by us.)*

### 5.2 Server defaults for agents

**Admin → Server Config**, agent defaults:

* **Default GCP identity mode: Block.** Never Passthrough: passthrough would hand every sandbox the hub VM's own service account.
* **Default harness config: `gemini-cli`.**
* **Default model:** choose **Other** and type `gemini-3.7-flash`.

*(Done live by hand.)*

### 5.3 Project

**New Project**: source **Git**, workspace **clone per agent**, the HTTPS URL of your repository (we used a fork). Leave the token empty when the GitHub App (5.5) provides installation tokens; for a quick test against a public repository, an unauthenticated clone also works. *(Done live by hand.)*

### 5.4 Role service accounts (assign mode)

In **Project Settings → Project Resources → GCP Service Accounts**, register each role account (`sa-factory-<role>-<env>@<factory-project-id>.iam.gserviceaccount.com`, the layer-3 outputs) and click **Verify**: verification succeeds only after layer 3 has granted the hub's account `serviceAccountTokenCreator` on it. Then turn on **Assign Service Account** for the project and make one of them the **default** (we use the builder's). Role templates can name another role account. *(Verified live: a sandbox in assign mode got an ID token for the builder account, see section 6.)*

Optional: sync the skill, project environment variables and role templates declaratively with [`integrations/scion/scripts/sync_hub.py`](../../../integrations/scion/scripts/sync_hub.py) (`--dry-run` first, as in [6.1](scion-factory.md)). The model calls need `GOOGLE_CLOUD_PROJECT` set to a project listed in the `llm-gateway` `model_projects` (today the agent projects, for example `esm-<env>-cx-agents-<sfx>`), and `GOOGLE_CLOUD_LOCATION=global`.

### 5.5 GitHub App

1. In GitHub, create a GitHub App with the least privilege: **Contents** read and write, **Pull requests** read and write, **Issues** read and write, **Metadata** read; nothing else (no administration, no merge rights).
2. **Setup URL:** `https://<hub-proxy-url>/github-app/setup`.
3. **Webhook: leave it inactive.** GitHub cannot deliver webhooks to a hub behind IAP (it can't pass the IAP login), so event triggers do not fire in this topology. Delivering them would need a separate, non-IAP ingress that forwards only `POST /api/v1/webhooks/github` and checks the HMAC signature; see [`integrations/scion/triggers/README.md`](../../../integrations/scion/triggers/README.md).
4. Generate a private key (`.pem`).
5. In the Hub, **Admin → Server Config → GitHub App**: enter the App ID, paste the PEM, set the public installation URL `https://github.com/apps/<app-slug>/installations/new`, save, and delete the local `.pem`.
6. Restart the hub once so the token minter picks up the key: `sudo systemctl restart scion-hub.service` (then re-check the harness config, section 4 step 6).
7. Install the App on the target repository. If your organization requires an admin to approve App installs, install it on a personal fork first.
8. Back in the Hub, **Installations → Discover from GitHub** (or follow the Setup URL redirect).

*(Done live by hand, on a fork; webhook delivery not available behind IAP, as described.)*

### 5.6 Approved Commands: the human's execution container

For `esmeralda-dev-tester`'s human-approved commands (see [`integrations/scion/approved-commands/README.md`](../../../integrations/scion/approved-commands/README.md)), each approver starts a personal **shell** execution container, for example `dev-exec`, registers it under **Profile → Agent Executions** (`scion exec-container set dev-exec`), and logs in to Google Cloud inside it.

The Hub's web terminal is awkward for this: a `Shift`-drag selection copies tmux pane borders, and `Ctrl+V` paste drops leading characters, so pasting the login URL and code fails. Do the one-time login from a workstation terminal over IAP SSH instead. The trailing `-- -t` allocates a TTY so `docker exec -it` works:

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
3. **A governed model call returns 200.** From the VM (or a sandbox), mint an ID token for a role account with the email claim and call `llm-gateway`:
   ```bash
   gcloud auth print-identity-token \
     --impersonate-service-account=sa-factory-builder-<env>@<factory-project-id>.iam.gserviceaccount.com \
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

## 7. Teardown

*(Not verified: we have not torn down the factory yet.)*

1. **Hub and proxy:** run the same changed installer with `--delete` and the same config and environment variables:
   ```bash
   <patched-scion>/scripts/single-node-vm/deploy.sh --delete --config <config.json>
   ```
   It removes the VM, the Cloud Run proxy and their service accounts. Local images go with the VM disk. Check afterwards that nothing named `scion-hub-<hub-name>*` is left in the factory project, and that it did not try to delete NAT or firewall resources it never created.
2. **Terraform:** set `integrations.enabled = []` in `env.yaml`, set `factory-llm` back to `example: true` (remove the override), run `uv run --frozen esmeralda catalog resolve --env <env> --write`, then plan and apply in **reverse** order, with the destroy guard's `--allow-destroy`: `iap-egress`, `llm-gateway`, `layer-3-security`, `layer-2-networking`, `layer-1-projects`. Layer 1 deletes the factory project (`deletion_policy = "DELETE"`), which the project then keeps in its 30-day pending-deletion state.

---

## 8. Known gaps and what will be automated

| Gap today | Planned |
| :--- | :--- |
| The hub VM, its service account and the IAP proxy come from a hand-changed third-party script, outside Terraform, so `esmeralda apply/destroy` neither creates nor removes them | Create the hub VM and proxy in Terraform under `integrations.scion.runtime = "vm"` (the hub service account then exists before layer 3, which removes the chicken-and-egg). `runtime = "gke"` ([`scion-gke`](../../../infrastructure/modules/5-workloads/factories/scion-gke/README.md)) is the longer-term path and fails the plan until it is wired |
| Harness images are built by hand on the VM, with a CA baked locally and a re-tag of the stock image | Build the harness with Cloud Build (`.cloudbuild/scion-gemini-cli.yaml`) into the layer-0 Artifact Registry and launch it by digest, with the CA mounted at runtime |
| Hub settings, experiments, project, role service accounts and harness config are clicked in the UI, and a hub restart resets the harness config | Extend [`sync_hub.py`](../../../integrations/scion/scripts/sync_hub.py) to own them declaratively and re-apply after restarts |
| GitHub webhooks can't reach a hub behind IAP | A dedicated webhook ingress that accepts only signed `POST /api/v1/webhooks/github` |
| The factory reaches models only through Apigee `llm-gateway` | A path for environments without Apigee |

---

**Next:** back to **[6.1 Governed Agent Factory](scion-factory.md)**, or continue to **[7.1 Make Targets](../reference/make-targets.md)**.
