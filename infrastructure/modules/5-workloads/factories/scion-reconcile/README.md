# Scheduled agent factory run reconciliation (`scion-reconcile`)

A daily Cloud Run job and Cloud Scheduler trigger in the governance project that runs
`esmeralda factory reconcile --scheduled` against the previous UTC day's `usage_events` and the
Terraform-managed Scion hub, and alerts on the layer-4 notification channels when run origins
disagree with the hub or when the check fails.

Deployed by the layer-5 unit `factories/scion-reconcile` when `env.yaml` has:

* `"scion"` in `integrations.enabled`,
* a Terraform-managed hub: the Scion Hub on GKE (`integrations.scion.gke.enabled = true` and
  `integrations.scion.hub.gke.enabled = true`, unit `factories/scion-hub-gke`) or the hub VM
  (`integrations.scion.runtime = "vm"` and `integrations.scion.hub.vm.enabled = true`, unit
  `factories/scion-hub`), and
* `integrations.scion.reconcile.enabled = true`.

Otherwise the unit is excluded (zero resources). `dev` ships with it on; `prd` ships with it off.
When both hubs are enabled (the VM kept as a stopped fallback during a migration), the job targets
the GKE Hub (`hub_url` and `proxy_service_name` of `factories/scion-hub-gke`), like the in-cluster
broker and `esmeralda factory`.

## How the job reaches the IAP-protected hub (no human, no stored key, no Scion token)

1. The job runs as its own service account `sa-factory-reconcile-<env>` in the governance project.
2. On every run, `--auth sa` calls the IAM Credentials API (`signJwt` on itself, granted via
   `roles/iam.serviceAccountTokenCreator` on its own service account only) to sign a short-lived JWT
   with `iss = sub = sa-factory-reconcile-<env>@<governance-project>.iam.gserviceaccount.com` and
   `aud = <hub_url>/*`.
3. The JWT is sent in `Proxy-Authorization: Bearer <jwt>` (never `Authorization`, which Scion's
   authenticator treats as an app-layer token before checking the IAP assertion).
4. Cloud Run IAP verifies the JWT (`roles/iap.httpsResourceAccessor` on the hub proxy service only)
   and injects a signed `X-Goog-IAP-JWT-Assertion` naming the service account.
5. Scion's proxy authenticator provisions that service account email as an ordinary hub user.
6. **One manual hub step:** grant `sa-factory-reconcile-<env>@...` the built-in **`project-viewer`**
   role on each team Scion project (see the bootstrap runbook's manual-steps table). Without it,
   Scion returns empty project/agent lists (never 403); the job treats any catalog project not
   returned by the hub as an explicit failure (`ESMERALDA_FACTORY_RECONCILE_FAILED`, exit 2) so
   missing permissions alert loudly instead of turning every run into `root_unknown`.

## Least privilege

| Identity | Scope | Role |
| :--- | :--- | :--- |
| `sa-factory-reconcile-<env>` | Governance project | `roles/bigquery.jobUser` |
| `sa-factory-reconcile-<env>` | Governance & usage datasets | `roles/bigquery.dataViewer` |
| `sa-factory-reconcile-<env>` | Itself only | `roles/iam.serviceAccountTokenCreator` |
| `sa-factory-reconcile-<env>` | Hub IAP proxy Cloud Run service | `roles/iap.httpsResourceAccessor` |
| `sa-factory-reconcile-<env>` | This Cloud Run job only | `roles/run.invoker` (for Cloud Scheduler) |
| Governance Cloud Run service agent | Layer-0 Artifact Registry repo | `roles/artifactregistry.reader` |

## Alerting

Two log-match alert policies in the governance project, wired to layer-4's
`alert_notification_channels`:

* **Discrepancies:** matches `ESMERALDA_FACTORY_RECONCILE_DISCREPANCIES` (logged at `WARNING`; the
  job still exits `0` so Cloud Run does not retry a check that already completed).
* **Failures:** matches `severity>=ERROR` on the Cloud Run job (including
  `ESMERALDA_FACTORY_RECONCILE_FAILED` and crashes) or on the Cloud Scheduler trigger.
