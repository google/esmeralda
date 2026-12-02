# Factory Reconcile Job (`factory-reconcile`)

Minimal non-root container image packaging the `esmeralda` CLI (`packages/esmeralda`) for the daily
agent factory run-reconciliation Cloud Run job (`infrastructure/modules/5-workloads/factories/scion-reconcile`).

* **Env-neutral:** contains no environment configuration, credentials, or certificates. All inputs
  (`ESMERALDA_ENV`, `ESMERALDA_FACTORY_HUB_URL`, `ESMERALDA_FACTORY_HUB_SA`,
  `ESMERALDA_FACTORY_PROJECTS`, `ESMERALDA_GOVERNANCE_PROJECT`, `ESMERALDA_USAGE_DATASET`) are
  injected by Terraform on the Cloud Run job.
* **Built by Cloud Build:** `uv run --frozen esmeralda build factory-reconcile` (also part of
  `uv run --frozen esmeralda build scion`). Exports hash-pinned `requirements.lock` from `uv.lock`,
  builds the `esmeralda` wheel into `dist/`, and submits `.cloudbuild/build-image.yaml`.
* **Entrypoint:** `.venv/bin/esmeralda` with default args `factory reconcile --scheduled`.
