# Agent factory hub on a VM (`scion-hub-vm`)

A Terraform-managed single-node [Scion](https://github.com/GoogleCloudPlatform/scion) Hub in the
agent factory project, behind a Cloud Run IAP proxy. It replaces Scion's
`scripts/single-node-vm/deploy.sh` for Esmeralda: same layout on the VM, but every cloud resource
is Terraform, every image comes from Cloud Build, and nothing creates network or IAM resources
outside their layer.

Deployed by the layer-5 unit `factories/scion-hub` when `env.yaml` has
`integrations.enabled` containing `"scion"`, `integrations.scion.runtime = "vm"` and
`integrations.scion.hub.vm.enabled = true`. Otherwise the unit is excluded (zero resources).

| Piece | Where |
| :--- | :--- |
| Factory project, APIs, Cloud Run service agent | layer 1 |
| Factory subnet, `tcp:8080` firewall rule to `hub.network_tag`, subnet `networkUser` for the Cloud Run service agent | layer 2 |
| Hub service account (`hub.service_account_id`), `serviceAccountTokenCreator` on each role account, logging / monitoring / trace writer, logging / monitoring viewer (hub UI, with `agent_telemetry`), Artifact Registry reader (hub + Cloud Run service agent); telemetry writer roles for each agent account | layer 3 (`modules/3-security/factory_hub.tf`, `factory_identities.tf`) |
| Hub VM, data disk, reserved internal IP, IAP proxy (Cloud Run + its service account), IAP access | this module |
| Harness, shell (`scion-base`) and IAP proxy images | Cloud Build (`esmeralda build scion`: `.cloudbuild/scion-gemini-cli.yaml`, `.cloudbuild/scion-hub-iap-proxy.yaml`) into the layer-0 repository |

## What runs on the VM

`converge.sh` is the startup script, re-run every 10 minutes by a systemd timer it installs, so a
change of the instance metadata (release, harness digest, admins, CA) reaches the VM without a
reboot. It is idempotent and restarts the hub only when the binary, unit, `settings.yaml` or
`hub.env` changed:

1. Mounts the data disk (`/dev/disk/by-id/google-scion-data`) at `/home/scion`: `hub.db`,
   workspaces and local secrets survive a VM replacement.
2. Installs Docker CE and `sqlite3`, creates the `scion` user (fixed uid 2000) in the `docker` group.
3. Installs the pinned Scion release into `/opt/scion/releases/<tag>` (`current` / `previous`
   symlinks, as upstream), after checking `scion-linux-<arch>.tar.gz` against the release's
   `SHA256SUMS` (anchored line, empty-file hash refused) and against `scion_release_sha256`.
4. Writes `hub.env` (session secret generated once on the VM, never in Terraform state) and
   `settings.yaml`: `auth.mode: proxy` with the IAP audience of the proxy, `update_policy: disabled`,
   `default_gcp_identity_mode: block`, `image_registry: localhost/scion` and, with `agent_telemetry`
   (default), the telemetry defaults: GCP export to the factory project for every agent (logs,
   metrics, traces; prompts never exported) and the hub's own logs to Cloud Logging, which the hub
   UI's Logs and Metrics tabs read back. `settings.yaml` is rewritten
   only when its Terraform inputs change, so edits from the hub's admin page persist until then.
5. Runs `scion server start --hosted --enable-hub --enable-web --enable-runtime-broker` under systemd.
6. Seeds the hub-scoped env vars `GOOGLE_CLOUD_PROJECT` (an llm-gateway model project) and
   `GOOGLE_CLOUD_LOCATION` once (never overwrites an admin's edit).
7. Pulls the harness and shell images **by digest** from Artifact Registry, adds the internal Root
   CA in a local layer (CI-built images never contain certificates) and tags them
   `localhost/scion/scion-gemini-cli` and `localhost/scion/scion-base`, each `:latest` and
   `:<scion version>`: the names the built-in `gemini-cli` and `shell` harness-configs resolve to.

## Differences from the upstream installer

| Upstream `deploy.sh` | Here | Why |
| :--- | :--- | :--- |
| Hub account gets `artifactregistry.writer`, `aiplatform.user`, optionally `iam.serviceAccountAdmin` | Only logging / monitoring / trace writer, logging / monitoring viewer on the factory project (hub UI), repository-scoped AR reader, `serviceAccountTokenCreator` per role account (layer 3) | Images are built by Cloud Build; agents run as role accounts (assign mode) and call models through the llm-gateway |
| Default identity mode `passthrough` | `block` | Passthrough hands every sandbox the VM's account |
| Cloud NAT, firewall rules in a `default` network | None (layer 2 owns the subnet and the rule; the shared NAT covers every subnet) | Shared VPC |
| Builds images and the proxy on the VM | Cloud Build, deployed by digest | Reproducible, no build tools on the hub |
| Boot-failure rollback guard for self-updates | Not installed | `update_policy` is `disabled`; Terraform owns the release |
| Two-phase `settings.yaml` (bootstrap, then proxy auth) | Final settings from the first boot | The IAP audience is known before the proxy exists (project number + service name); the hub derives its base URL from it |

## Not in Terraform

Hub *state* lives in `hub.db` on the data disk: projects, GitHub App configuration, registered role
service accounts, experiments, harness-config edits, execution containers. Configure it in the Hub UI;
the team projects are synced from the catalog with `esmeralda factory sync` (see the bootstrap runbook),
which reads this unit's `hub_url`, `instance_name` and `zone` outputs.

## Access

`iap_members` (`user:` / `group:` only) get `roles/iap.httpsResourceAccessor` on the proxy; users
also become hub admins. In addition, the module creates a dedicated zero-GCP-privilege headless
admin service account (`scion-hub-<name>-admin`, exported as `factory_admin_sa_email`), grants it
`roles/iap.httpsResourceAccessor` on the proxy, includes it in `server.hub.admin_emails` (so Scion
auto-provisions it as super-admin on its first IAP request with zero manual UI clicks), and grants
`roles/iam.serviceAccountTokenCreator` on it strictly to `iap_members` (never agent SAs) plus
self-sign so `esmeralda factory bootstrap|status|sync|start --auth sa` runs headless from
workstations and CI. The live units read `iap_members` from `ESMERALDA_FACTORY_HUB_MEMBERS` in the
user-local env file, never from the repository. The deployer needs `roles/compute.networkUser` on the
factory subnet (layer 2 grants it only to the Cloud Run service agent) to reserve the address and
create the VM there; an organization or Shared VPC administrator already has it.
