# Scheduled agent factory issue outcomes sync (`scion-outcomes`)

A daily Cloud Run job and Cloud Scheduler trigger in the governance project that runs
`esmeralda factory outcomes --scheduled` to sync GitHub issue resolution status, fork PRs, merged
upstream PRs, and attempt counts into BigQuery `factory_issue_outcomes` for
`vw_factory_cost_per_issue`.

Deployed by the layer-5 unit `factories/scion-outcomes` when `env.yaml` has:

* `"scion"` in `integrations.enabled`, and
* `integrations.scion.outcomes.enabled = true`.

Otherwise the unit is excluded (zero resources). Both `dev` and `prd` ship with `outcomes.enabled = false`
until operators opt in.

## Image reuse

Reuses the existing digest-pinned `factory-reconcile` container image (`apps/jobs/factory-reconcile`,
entrypoint `.venv/bin/esmeralda`) with `args = ["factory", "outcomes", "--scheduled"]`.

## Least privilege

| Identity | Scope | Role |
| :--- | :--- | :--- |
| `sa-factory-outcomes-<env>` | Governance project | `roles/bigquery.jobUser` |
| `sa-factory-outcomes-<env>` | Governance dataset only | `roles/bigquery.dataEditor` |
| `sa-factory-outcomes-<env>` | Usage dataset only | `roles/bigquery.dataViewer` |
| `sa-factory-outcomes-<env>` | This Cloud Run job only | `roles/run.invoker` (for Cloud Scheduler) |
| Governance Cloud Run service agent | Layer-0 Artifact Registry repo | `roles/artifactregistry.reader` |

## Alerting

One log-match alert policy in the governance project, wired to layer-4's `alert_notification_channels`,
matching `severity>=ERROR` on the Cloud Run job (including `ESMERALDA_FACTORY_OUTCOMES_FAILED`, exit `2`)
or on the Cloud Scheduler trigger.
