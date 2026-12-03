# infrastructure/AGENTS.md

Local rules for Terraform modules and Terragrunt units. The root `AGENTS.md` still applies.

## Layout

- `modules/<n>-<layer>/`: Terraform modules (`main.tf`, `variables.tf`, `outputs.tf`, optional `versions.tf`). Layer 5 is split into `5-workloads/{services,agents,gateways,entrypoint,apihub}/<name>/`.
- `live/root.hcl`: included by every unit. Generates `provider.tf` (google + google-beta, region from `env.yaml`), `backend.tf`, `versions_override.tf` (exact provider pins from `infrastructure/versions.yaml`) and `.terraform.lock.hcl` (a copy of `infrastructure/.terraform.lock.hcl`).
- `live/<env>/env.yaml`: per-env settings (prefix, region, state backend, BYO toggles, images, `gateways`, monitoring). `live/shared/env.yaml` serves L0.
- `live/<env>/layer-*/.../terragrunt.hcl`: one unit per module instance. `dev` and `prd` have the same unit tree; keep them in sync.

## Unit conventions

Every unit:

```hcl
include "root" {
  path = find_in_parent_folders("root.hcl")
}

locals {
  env_vars = read_terragrunt_config(find_in_parent_folders("env.yaml"))
}

terraform {
  source = "../../../../../modules//5-workloads/services/<name>"   # note the `//`
}
```

- Inputs come from `local.env_vars.locals.*` and `dependency.<x>.outputs.*`. Never hardcode project IDs, SA emails or URLs.
- Operator-specific values (billing account, org ID, allowlisted members, App IDs) come from `get_env("ESMERALDA_<NAME>", "")`, filled from the user-local env file, never from the repo. Every new `get_env("ESMERALDA_...")` must be documented in `infrastructure/esmeralda.env.example` (required / required when which `env.yaml` toggle / optional, reader, format, placeholder value only); `tests/guards/test_env_example.py` fails otherwise. Before running Terragrunt, run `uv run esmeralda doctor --env <env>` to check the variables are set.
- Paths to repo files use `get_repo_root()` (e.g. `tools_spec_path`, `agent_config_path`).
- Optional units use an `exclude { if = ..., actions = ["all"] }` block driven by `env.yaml` (see `gateways/envoy`).

## Dependencies and mocks

- Depend only on lower layers, or on earlier L5 units (agents → services → gateways → entrypoint → iap-egress; services read the agents' identities for their caller guard).
- When a unit must `validate`/`plan` before its dependency has been applied, add `mock_outputs` with `mock_outputs_allowed_terraform_commands = ["validate", "plan"]` (and `mock_outputs_merge_strategy_with_state = "shallow"` where outputs may be partially present). Mocks must never reach `apply`.
- A dependency that is conditionally used has `enabled = <condition>` and is read with `try(dependency.x.outputs.y, null)` (see `layer-5-workloads/entrypoint/terragrunt.hcl`).

## Adding a unit

1. Write or reuse the module under `modules/`; declare typed variables with descriptions and expose the outputs other units need.
2. Add the unit under `live/dev/...` and the same unit under `live/prd/...`.
3. Workloads with an image resolve the tag to a digest at plan time (`services/*/image.tf` → `local.image_by_digest`; the `google_artifact_registry_docker_image` data source in `agents/*`). Never `image = var.…`.
4. Anything agents must reach needs an Agent Registry entry and must be listed in `layer-5-workloads/iap-egress` (`registry_service_ids`). Destinations Esmeralda doesn't deploy are catalog targets with `deploy.managed: false`: the `iap-egress` unit registers them (`external_targets`), never a hand-written registry resource. Never grant `roles/iap.egressor` on the registry root (it is inherited by every entry); grants are per entry (`grant_iap_egress.sh`).
5. `esmeralda deploy --layer <n>` picks up the new unit automatically; add a Make alias to the root `Makefile` (with a `## help` comment) only if it needs its own shortcut.
6. `make test-terraform`, then `uv run esmeralda plan <unit> --env <env>`.

## Adding a gateway adapter

1. Module `modules/5-workloads/gateways/<name>/` with outputs `backend_service_id` (regional `INTERNAL_MANAGED` backend service in the gateway project) and `routes` (`host`, `probe` per host). No load balancer, certificate or DNS record.
2. Live unit `live/<env>/layer-5-workloads/gateways/<name>/` with an `exclude` block when `<name>` is not in `gateways.enabled`.
3. In `live/<env>/layer-5-workloads/entrypoint/terragrunt.hcl`: one `dependency "<name>"` block (`enabled = contains(local.env_vars.locals.gateways.enabled, "<name>")`, mocked `backend_service_id`) plus its entry in `inputs.backends`.
4. Enable it in `env.yaml` `gateways` (move hosts one at a time with `host_rules`), deploy the gateway and the entry point (`uv run esmeralda deploy gateways/<name> entrypoint --env <env>`), then `make test-gateway ENV=<env>` and a real `make query ... TARGET=remote`.

Reference: `modules/5-workloads/gateways/envoy/` and `docs/src/2-workloads-and-catalog/01-ingress-gateways.md`. `gateways/direct` is the built-in default backend (`backend_service_id = null`, per-route backends).

## State

- Backend is chosen in `root.hcl`: GCS (`prefix = path_relative_to_include()`, `skip_bucket_creation = true`) when `ESMERALDA_STATE_BUCKET` is set in the environment or `~/.config/esmeralda/env` (or `state_bucket` in `env.yaml` for private forks), otherwise local files under `live/.local_states/<unit path>/terraform.tfstate`. Layer 0 (`modules/0-cicd`) provisions a hardened `<cicd-project>-tfstate` bucket (`tfstate_bucket_name`); migrate existing local state with `uv run esmeralda state migrate`.
- State, plans, `.terraform/`, `.terragrunt-cache/` and `.terraform.lock.hcl` are gitignored; never commit them. `make clean` deletes local `*.tfstate*` files. The one exception is `infrastructure/.terraform.lock.hcl` (below).

## Provider versions

- `infrastructure/versions.yaml` is the only place provider versions are decided: one exact version per provider, for every unit. `root.hcl` generates `versions_override.tf` into each unit (`= x.y.z` for every provider) and writes the committed `infrastructure/.terraform.lock.hcl` (same versions, checksums for linux_amd64, darwin_arm64, darwin_amd64) into the unit's working directory before init; units never keep their own lock (`copy_terraform_lock_file = false`). Every checkout, worktree and CI run therefore installs the same providers: a state written by a newer provider can't be planned by an older one.
- Upgrade: edit the version in `versions.yaml`, run `uv run esmeralda lock --terraform` (rewrites the lock), `make test-guards`, then `uv run esmeralda plan --all --env dev` and review every diff; commit both files.
- Modules declare minimums only (`>= x`, plus a `< next-major` bound where they need one); never pin or cap a provider in a module. There are no per-unit versions: a module that can't take the pin must be fixed (or the pin chosen to suit every unit). `tests/guards/test_provider_versions.py` fails if a module constraint rejects the pin, or the lock doesn't match `versions.yaml`.
- Never edit state by hand or run `terraform state rm/mv` / `import` without explicit intent.
