# Catalog

The catalog says which **targets** exist (agents, MCP servers, models, legacy APIs), which **team**
owns each one, which **callers** may call it, through which **gateway**, and **who pays**. It is the
source of truth for the entry-point hosts, the direct backends, the `run.invoker` /
`aiplatform.user` grants, the Agent Gateway caller lists, the caller guard allowlists, the
`principal_teams` attribution rows and `esmeralda verify` probes; later phases compile it into
Apigee products and further Agent Gateway rules.

Every document follows [`contracts/catalog.schema.json`](../contracts/catalog.schema.json) and starts with:

```yaml
schema: esmeralda.catalog
schema_version: 1
```

## Layout

```text
catalog/
├── README.md
├── sources.yaml                 # which sources the resolver merges, in order
├── teams.yaml                   # team registry: cost centres, country, external flag
├── policy.yaml                  # attribution rules, defaults, registered dimensions
├── teams/
│   ├── ai-coe/{team.yaml, agents/…, mcp/…, factory/…}
│   ├── architecture/{team.yaml, factory/…}
│   ├── cx/{agents/…}
│   ├── esmeralda-contributors/{team.yaml}   # pays for its factory runs
│   ├── platform/{callers.yaml, models/…, factory/…}
│   └── security/{team.yaml, factory/…}
├── external/
│   ├── partners/…               # Apigee apps -> partner teams (example)
│   ├── clouds/…                 # federated (issuer, subject) callers (example)
│   └── legacy/…                 # managed: false endpoints, brownfield (example)
├── environments/{dev.yaml, prd.yaml}   # overrides only (dev adds the synthetic external-probe)
└── .resolved/{dev.json, prd.json}      # GENERATED, committed: what Terraform reads
```

| Document | Where | Shape |
|---|---|---|
| Target | one per file: `teams/<team>/{agents,mcp,models}/<name>.yaml`, `external/legacy/<name>.yaml` | `name`, `kind` (`mcp`, `a2a`, `adk`, `model`, `http`), `owner_team`, `deploy` (`unit`, or `managed: false` + `endpoint`), `serving` (`token`, `probe`, `timeout`), `gateway`, `callers`, `user_credential`, `models`, `observability` |
| Factory agent | one per file: `teams/<team>/factory/<agent>.yaml` | `kind: factory_agent`, `name`, `owner_team`, `short`, `quota`, `allowed_payers`, `runtime.scion.template`, `description` |
| Collection | `teams.yaml`, `policy.yaml`, `teams/<team>/callers.yaml`, `external/**` | maps under `teams`, `callers`, `targets` and/or `policy` |
| Team profile | `teams/<team>/team.yaml` | `profile: {team, description, oncall, contacts, repository_paths, factory: {scion_project, short}}` |
| Sources | `sources.yaml` | ordered `sources` list |
| Environment | `environments/<env>.yaml` | `environment`, `overrides` |

**Factory agents.** The agents of the agent factory integration (Scion today) are declared by the
team that maintains them (the **owner team**) under `teams/<team>/factory/` and implemented in
`apps/factory/agents/<agent>/`. The team that runs the factory (the **paying team**) pays for the
whole run tree: each such team declares its own Scion project and a team code
(`factory: {scion_project, short}` in its `team.yaml`), and layer 3 creates one service account per
(paying team x agent), `fa-<team code>-<agent code>-<env>`, whose `principal_teams` row maps it to
the paying team. `allowed_payers` limits which teams get an account for an agent (default: every
internal team). Reports find the owner team by agent name (`factory_agent_owners`). They compile
into `.resolved/<env>.json` `factory_agents`, `factory_identities` and `factory_projects` only where
`policy.factory.enabled` is true (`environments/<env>.yaml`, matching `integrations.enabled` in
`env.yaml`). Only catalog files may declare them.

**Callers.** Agents call as themselves: a target of kind `a2a` or `adk` can be listed under
another target's `callers` directly. Agent targets don't declare an `identity`: an agent calls out
with its own Agent Identity, referenced as its unit's `agent_identity_principal` output. Every other
identity (VM, human group, partner Apigee app,
workload on another cloud, SPIFFE ID) is declared under `callers` with its `team` and `identity`
(`service_account`, `group`, `apigee_app`, `federated`, `spiffe`). Identities the platform creates are
referenced from unit outputs (`ref: layer-3-security:<output>`), never pasted by hand.

**Who pays.** The calling team. A grant's `cost_centers` limits which of its team's cost centres a
caller may declare (`policy.attribution.declared_mismatch` decides what happens otherwise).

**Examples.** Entries with `example: true` (everything under `external/` today) are resolved and
shown by `esmeralda catalog show`, but never compiled into enforcement.

## Resolve, compile, inspect

```bash
uv run esmeralda catalog resolve --env dev                  # full resolved catalog (JSON)
uv run esmeralda catalog resolve --env dev --format hcl     # the Terraform catalog map, as HCL
uv run esmeralda catalog resolve --env all --write          # regenerate catalog/.resolved/*.json
uv run esmeralda catalog resolve --env all --check          # exit 1 when a generated file is stale
uv run esmeralda catalog show --env dev                     # who can call what, via which gateway, who pays
uv run esmeralda catalog show --env dev --caller test-vm    # what one caller can call
uv run esmeralda catalog sources --env dev                  # sources, capabilities, snapshots
uv run esmeralda catalog diff --env dev                     # drift findings for review (exit 3 when any)
```

External sources are read from committed snapshots (`snapshots/<source>/<env>.json`, written by
`esmeralda catalog fetch --env <env> --source <name>`), never from the live system, so resolving
needs no network. This repository enables no external source and commits no snapshot. The model
(discovered vs adopted entries, pins, merge rules, invariants) is on the docs page "2.7 Catalog
Sources"; a synthetic catalog merging all four source types is under
`packages/esmeralda/tests/fixtures/catalog_golden/`.
`esmeralda verify` runs the same drift check as a warning-only `catalog-drift` step
(`policy.verify.catalog_drift: fail` or `verify --catalog-strict` makes findings fail it).

The resolver:

1. merges the enabled sources of `sources.yaml` in order. `files` is the default; `project_labels`
   (team attribution from project labels), `agent_registry` (discovered inventory from Agent
   Registry, never compiled) and `backstage` (discovered inventory and team profiles from a
   Backstage catalog, never compiled) are implemented but disabled here, and other adapters
   (a CMDB, API Hub) register with `esmeralda.catalog.register_source`. Inside `files`, an entry
   or a policy leaf defined twice fails. `files` comes first and is the only source that may set
   authorization data (callers and grants, identities, policy, teams and cost centres,
   `google_apis`, ...); other sources report inventory and attribution metadata within the
   capability allowlist of their type, and a catalog file adopts an external entry only through a
   pin, `deploy.registry` or `backstage` (see the service catalog page, "Swapping or adding sources");
2. applies `environments/<env>.yaml` overrides (maps merge, lists replace, `null` deletes);
3. fills unset `gateway`, `user_credential` and `observability` fields from `policy.defaults`;
4. validates against the schema, then fails on unknown teams, callers, models or dimensions, on
   duplicate names or units, and on cost centres a caller's team does not own.

**Compile.** Deployed targets (`kind` `mcp`/`a2a`/`adk` with a `deploy.unit`, not examples) become
the `catalog` map in `.resolved/<env>.json`: `kind`, `unit`, `token`, `probe`, optional `timeout` and
optional `callers` (agents with a unit, granted as their Agent Identity principal, and
`service_account` callers, granted as their service account; they become `run.invoker` /
`aiplatform.user`). `infrastructure/live/<env>/env.yaml` decodes it:

```hcl
catalog_sources = "catalog/sources.yaml"
catalog         = lookup(jsondecode(file("${get_repo_root()}/catalog/.resolved/<env>.json")), "catalog")

catalog_iap_egress = lookup(jsondecode(file("${get_repo_root()}/catalog/.resolved/<env>.json")), "iap_egress")

catalog_external_targets = lookup(jsondecode(file("${get_repo_root()}/catalog/.resolved/<env>.json")), "external_targets")

catalog_google_apis = lookup(jsondecode(file("${get_repo_root()}/catalog/.resolved/<env>.json")), "google_apis")
```

The same callers also compile into `iap_egress`: the Agent Gateway per-target `roles/iap.egressor`
lists (`agents` for `a2a` targets, `mcp_servers` for `mcp` targets, `endpoints` for external
endpoints) the `iap-egress` unit writes.
Members are `<unit>:<output>` references (an agent caller's `agent_identity_principal`,
`service_account` callers' `ref`). The resolver also supports an optional
`policy.agent_gateway.shared_workload_identity` block that adds one shared identity to targets with an
agent caller; this repository doesn't use it, since agents call out as their own Agent Identity.
The unit maps each reference to a unit output, so one `callers`
entry drives both the invoker grants and the gateway list. Callers with `agent_gateway: false`
(such as the Apigee proxy, which calls the services directly) keep their invoker grant but are left
out of `iap_egress`.

**External targets.** A non-example target with `deploy: { managed: false, endpoint: ... }` (a
legacy API, an agent on another cloud, an external gateway) compiles into `external_targets`: the
`iap-egress` unit registers it in the Agent Registry (`http` and non-Google `model`: endpoint;
`mcp`: MCP server; `a2a`: agent card) and writes its callers' list on that entry, so only they reach
it through the Agent Gateway. A target with no enforced caller gets an empty policy, and removing it
deletes the entry. `endpoint` is an exact `https://` URL; use `{domain}` (as `<label>.{domain}`) and
`{region}` instead of environment literals. Targets on `*.googleapis.com` (such as `gemini-flash`)
get no entry of their own: their host is a Google API entry (below). dev declares the synthetic
`external-probe` in `environments/dev.yaml` to prove it.

**Adopted targets.** A non-example target with a `deploy.registry` pin whose source reports a
runtime adopts that runtime's registry entry instead (without a runtime it stays an external
target). An adopted Agent Runtime agent compiles
into `adopted_targets` (env.yaml `catalog_adopted_targets`; the block is omitted when nothing is
adopted): the Agent Gateway reads only the governance registry, not the engine project's registry
where Agent Runtime registered it, so the `iap-egress` unit registers a governance agent entry on
URLs derived from the engine's `runtime_resource` and writes its callers' list
(`iap_egress.agents[<name>]`) on it. An adopted agent listed as a caller gets a principal derived
from its runtime resource (`adopted/<name>:agent_identity_principal`, resolved by the unit) and a
`principal_teams` row. Cloud Run and GKE entries can't be adopted yet (the resolve fails). See the
service catalog page, "Adopting a discovered agent".

**Google APIs.** Agents reach Google APIs through the Agent Gateway too, and only the ones the
catalog declares: `policy.agent_gateway.google_apis.baseline` in `policy.yaml` (every agent runtime:
telemetry, `<region>-aiplatform` sessions, project lookup, credential lookups) plus each agent's own
`google_apis` (the orchestrator: `aiplatform`; the specialist: `aiplatform`, `bigquery`,
`bigquerystorage`, `storage`). They compile into `google_apis` (env.yaml `catalog_google_apis`): layer
4 registers one Agent Registry entry per declared API (`https://<host>` and `https://<host>:443`) and
grants the baseline ones to the agent projects; the per-agent ones are in `iap_egress.endpoints`, so
the `iap-egress` unit grants them to the declaring agents only. Names come from the resolver's
known-hosts table (`esmeralda.catalog.GOOGLE_APIS`); an unknown name, or an agent whose model is on a
Google API it doesn't declare, fails the resolve.

**Verified attribution.** The same callers also compile into `attribution` (env.yaml
`catalog_attribution`):

- `policy`: `unmapped_caller` (`deny`, or `flag` only in `policy.attribution.flag_environments`,
  default `[dev]`) and `declared_mismatch` (`reject` or `bill_own_team`);
- `principal_teams`: one row per verified principal (agent principals, service accounts and other
  caller identities, `group:<email>`), with its `principal_type` (`agent_runtime`, `service_account`,
  `group`, ...), caller, team and cost centres. Callers with a unit-output identity are included
  only when a target of the environment lists them. These are
  the rows of the attribution table the usage views join;
- `shared_principals`: a shared workload identity several agents present (from
  `shared_workload_identity`), which has no row; empty in this repository, since each agent is
  attributed by its own principal;
- `allowlists`: per MCP / A2A target, the principals the in-process caller guard accepts and the
  cost centres each one may declare there. The service units write them into
  `ESMERALDA_CALLER_ALLOWLIST`.

The compile fails when a principal that gets a grant has no team, or when one principal maps to
two teams.

The runtime and Terraform never read the sources directly. After editing `catalog/`, run
`esmeralda catalog resolve --env all --write` and commit the generated files with the change;
`make test-guards` (CI) fails when they are stale.

## Ownership (CODEOWNERS)

**MCP tool authorization.** Each MCP target can declare `tool_authorization` next to
`user_credential`. Its tool map assigns `workload`, `user_optional` or `user_required` to each
tool. The resolved Terraform catalog carries both blocks into the caller guard's container
configuration independently of `attribution.caller_guard`. Configure
`user_credential.allowed_audiences` with the frontend OAuth client ID(s) that obtain the user's
token, not per-service URLs; the same user token is forwarded to every service.
Empty audience or `allowed_domains` lists deny user-token validation. Operators can override
them without editing the public catalog using comma-separated
`ESMERALDA_MCP_ALLOWED_USER_AUDIENCES` and `ESMERALDA_MCP_ALLOWED_USER_DOMAINS`, in both
Terragrunt deployments and the local MCP launcher. Overrides replace catalog values; an explicitly
empty list still denies users. The gcloud CLI audience is development-only and is rejected
outside `dev`, including deployment overrides.
See [MCP tool authorization](../docs/src/2-workloads-and-catalog/02-mcp-tool-servers.md#per-tool-end-user-authorization).

Each team approves its own folder; platform and security approve the shared files and `external/`.
Snippet for the repository's `.github/CODEOWNERS` (team handles are placeholders):

```text
/catalog/teams/ai-coe/      @example-org/ai-coe
/catalog/teams/cx/          @example-org/cx
/catalog/teams/platform/    @example-org/platform
/catalog/external/          @example-org/platform @example-org/security
/catalog/policy.yaml        @example-org/platform @example-org/security
/catalog/sources.yaml       @example-org/platform @example-org/security
/catalog/snapshots/         @example-org/platform @example-org/security
/catalog/teams.yaml         @example-org/platform
/catalog/environments/      @example-org/platform
/catalog/.resolved/         @example-org/platform
/contracts/                 @example-org/platform
```

## Adding a target

1. Add `teams/<team>/<agents|mcp>/<name>.yaml` (the name is the host label `<name>.<domain>` and
   the last segment of `deploy.unit`).
2. Add its layer-5 unit under `infrastructure/live/<env>/layer-5-workloads/` and its dependency
   block in `gateways/direct` (and `gateways/envoy` when used), as before.
3. `uv run esmeralda catalog resolve --env all --write`, then `uv run esmeralda plan` the affected units.
