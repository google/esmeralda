---
title: "Agent platform CLI and MCP server for day-2 operations"
description: "Operate a multi-agent platform with the esmeralda CLI: compact status, guarded Terraform plans and applies, end-to-end verify, logs, and a read-only MCP server."
---

# 2.4 Day-2 Operations with the `esmeralda` CLI & MCP Server

Building an enterprise multi-agent platform is only half the story. What happens on **Day 2**, when six independent tracks—NetOps, SecOps, FinOps, AppDev Tools, AI CoE, and CX—are shipping updates in parallel, and both human platform engineers and **AI coding assistants** are operating the repository?

Traditional infrastructure toolchains were designed for human eyes staring at a terminal window:
* A raw `terragrunt plan` across 20 units dumps 4,000 lines of verbose HCL diffs—instantly exhausting an AI coding assistant's context window and hiding a dangerous `-/+ destroy and then create replacement` on a stateful database or Agent Connectivity Template.
* A raw `gcloud logging read` command returns pages of nested JSON envelopes and duplicated stack traces when an operator just wants to know why `order-ops-specialist` returned an error two minutes ago.
* Interactive prompts (`Are you sure you want to run 'terragrunt apply'? [y/N]`) hang automated CI pipelines and background agent tasks indefinitely.

To make Day-2 operations fast, deterministic, and safe for both **human SREs** and **AI coding agents**, Esmeralda provides a unified operational engine in [`esmeralda.ops`](../../../packages/esmeralda/src/esmeralda/ops/__init__.py), exposed through three synchronized interfaces:

1. **The `esmeralda` CLI** (`uv run esmeralda <subcommand> [--json]`): compact, human-readable summaries by default, and structured `--json` output for scripts and automation.
2. **Slim `Makefile` targets** (`make status`, `make doctor`, `make units`, `make plan`, `make apply`, `make verify`, `make logs`, `make guard`): ergonomic one-liner wrappers that delegate directly to `uv run esmeralda ...`.
3. **The read-only MCP Server** (`uv run --frozen --all-packages esmeralda mcp`): exposes the platform's inspection, planning, verification, and log-tailing capabilities over stdio via the Model Context Protocol (MCP) so an IDE coding agent can diagnose and test the live environment without ever holding destructive `apply` or `destroy` tools.

---

## Why We Built It This Way: Architectural Decisions

| Architectural Choice | Alternative Considered | Why Esmeralda Chose This Design |
| :--- | :--- | :--- |
| **CLI-First Operational Engine (`esmeralda.ops`) with Slim `Makefile` Wrappers** | Putting hundreds of lines of bash loops, `awk`, and `jq` directly inside the `Makefile` | Complex bash inside `Makefile` recipes is brittle, untestable, and returns unstructured text. Implementing operations in typed Python (`packages/esmeralda/src/esmeralda/ops/`) gives us unit-tested logic, collapsible tracebacks, and identical behavior across the CLI, `make`, and the MCP server. |
| **Plan-First Apply with Exit-Code `2` Destroy Guard (`esmeralda apply`)** | Running `terragrunt apply -auto-approve` directly | In a multi-layer platform where replacing an Agent Connectivity Template (ACT) or a KMS key cascades to downstream workloads, blind `-auto-approve` is dangerous. `esmeralda apply` saves a planfile first, inspects the JSON plan for `destroy > 0` or `replace > 0`, and **refuses to apply (exit code `2`)** unless `--allow-destroy` is explicitly passed. |
| **Read-Only `esmeralda mcp` Server for AI Coding Assistants** | Letting AI assistants run arbitrary `terragrunt` / `gcloud` shell commands or giving MCP write tools (`apply`, `destroy`) | Giving an AI assistant structured read-only MCP tools (`status`, `list_units`, `plan_unit`, `query_agent`, `test_gateway`, `agent_logs`, `describe_contracts`) lets it inspect state, run non-locking plans, verify routes, and debug logs autonomously—while keeping state-mutating `apply` actions gated by human review. |

---

## 1. Complete Operational Workflow: A Day in the Life of an Operator

```mermaid
flowchart LR
    DOC["1. Preflight<br/>esmeralda doctor / status / units"] --> PLAN["2. Non-Locking Plan<br/>esmeralda plan &lt;unit&gt;"]
    PLAN --> APPLY["3. Guarded Apply<br/>esmeralda apply &lt;unit&gt;<br/>(blocks destroy/replace unless --allow-destroy)"]
    APPLY --> VERIFY["4. End-to-End Verify<br/>esmeralda verify --env dev<br/>(gateway probes + live A2A/ADK queries)"]
    VERIFY --> LOGS["5. Deduplicated Logs<br/>esmeralda logs &lt;target&gt;"]
    LOGS --> GUARD["6. Pre-Commit Guard<br/>esmeralda guard --staged"]
```

### CLI Subcommands & `make` Targets Reference

Every operational subcommand accepts `--repo PATH` (defaults to `$ESMERALDA_REPO` or the current git checkout root) and `--json`.

| CLI Command | `make` Target | What It Does |
| :--- | :--- | :--- |
| `esmeralda status [--env dev\|prd] [--unit <unit>] [--json]` | `make status ENV=dev` | Shows git branch, HEAD SHA, dirty/clean state, active git worktrees, local state units in `infrastructure/live/.local_states/<env>`, image tags/digests vs HEAD, and deployed unit outputs (entry point IP/domain, gateways, agent engine IDs, MCP URIs). |
| `esmeralda doctor [--env dev\|prd] [--json]` | `make doctor ENV=dev` (or `make preflight`) | Preflight check: verifies required tools (`git`, `python3` >= 3.10, `uv`, `terraform` >= 1.5, `terragrunt`, `gcloud`, `jq`), `ESMERALDA_BILLING_ACCOUNT` (warns if unset; set it, and any feature-specific `ESMERALDA_*` variable, in the user-local env file copied from `infrastructure/esmeralda.env.example`, see [the env file](../4-esmeralda-library/guide.md#terragrunt-variables-user-local-env-file)), ADC token availability, `uv.lock` check (offline, as `esmeralda lock --check`), and local state readability. Exits `1` if required checks fail. |
| `esmeralda units [--env dev\|prd] [--layer 0..5] [--json]` | `make units ENV=dev` | Lists all Terragrunt units for `<env>`, their layer (`0..5`), dependencies, whether enabled or excluded in `env.yaml`, and whether local state exists. |
| `esmeralda plan <unit\|--all> [--env dev\|prd] [--json]` | `make plan [UNIT=...] ENV=dev` | Runs `terragrunt plan -lock=false` on a unit (full path like `layer-5-workloads/entrypoint` or short name `entrypoint`) or `--all` enabled units, and prints the resource change summary (`to add`, `to change`, `to destroy`, `to replace`). |
| `esmeralda apply <unit> [--env dev\|prd] [--allow-destroy] [--json]` | `make apply UNIT=... ENV=dev [ALLOW_DESTROY=1]` | Plans `<unit>` to a planfile first, inspects the plan for `destroy` or `replace` actions, **refuses to apply with exit code `2` if `destroy > 0` or `replace > 0` unless `--allow-destroy` is passed**, and otherwise applies the saved planfile. |
| `esmeralda deploy <unit...\|--layer N\|--all> [--env dev\|prd] [--allow-destroy] [--dry-run] [--json]` | `make deploy-<layer\|unit> ENV=dev`, `make deploy-all ENV=dev` | Applies each unit through the `apply` path (planfile + destroy guard), stops at the first failure, and prints a summary. `--layer 5` applies every enabled workload unit in dependency order (`iap-egress` last), then checks running image digests; `--all` runs L0 → L1–L3 → L4 → image builds → L5. `--dry-run` plans every unit read-only. |
| `esmeralda destroy --env dev --confirm dev [--dry-run]` | `make destroy-all ENV=dev` | Destroys Layers 5 → 1 unit by unit; refuses `prd` and never touches Layer 0. |
| `esmeralda build <agents\|services\|images\|package\|image> [--tag T] [--skip-tests] [--dry-run]` | `make build-*` | Builds and pushes images with Cloud Build (`:dev-latest` and `:dev-<gitsha>`); agent builds run the offline tests first. `build --verify --env <env>` (`make verify-images`) checks that every workload runs the expected digest. |
| `esmeralda release status` / `esmeralda release promote --version vX.Y.Z --source dev-<sha> [--verified YYYY-MM-DD] [--dry-run]` | `make status-release` / `make promote VERSION=... SOURCE=... VERIFIED=...` | Shows the `prd` release manifest; promotes a verified dev build by digest and writes `release/prd.yaml` (no deploy; `--dry-run` copies and writes nothing). |
| `esmeralda verify [--env dev\|prd] [--probe <name>] [--skip-query] [--skip-catalog] [--catalog-strict] [--partner] [--model-armor] [--json]` | `make verify ENV=dev` | Runs gateway conformance probes (from the test VM, `scripts/vm/gateway_probes.sh`), optional Apigee partner front-door probes (`--partner`, from the test VM with `tests/partner/probe.py`), the Agent Registry egress check, a `catalog-drift` step (`catalog diff` findings, live for the enabled snapshot sources; warning only unless `--catalog-strict` or `policy.verify.catalog_drift: fail`, skipped with `--skip-catalog`; see [catalog sources](./06-service-catalog.md)), and—unless `--skip-query` is passed—live remote queries against both `order-ops-specialist` and `support-assistant`. `--model-armor` runs the Model Armor checks instead (injection on model calls, gateway `tools/call` inspection, long-call regression; see [Model Armor](./01-central-agent-gateway.md#35-model-armor-model-calls-and-optional-content_authz)). Exits `1` if any check fails. |
| `esmeralda lock [PKG...] [--check] \| --terraform [--check]` | `make lock`, `make lock-check` | Regenerates `uv.lock` in Cloud Build against public PyPI (`--check` validates offline). With `--terraform`, regenerates `infrastructure/.terraform.lock.hcl` from the central provider pins in `infrastructure/versions.yaml` (`--terraform --check` validates offline). |
| `esmeralda catalog <resolve\|show\|sources\|fetch\|diff> [--env dev\|prd]` | — | Compiles and inspects the declarative service catalog (`catalog/.resolved/<env>.json`), fetches external catalog snapshots (`agent_registry`, `project_labels`), and checks for live drift. |
| `esmeralda factory <status\|sync\|start> [--env dev\|prd] [--team <team>]` | — | Agent factory Scion hub: drift between the catalog and each team project (`status`, exit `3` on drift), idempotent publication of templates, skill, agent → service account mapping and billed team (`sync`, `--dry-run`), and one agent run as the team's service account (`start`). See [Agent Factory](../5-integrations/scion-factory.md#sync-the-hub-from-the-catalog). |
| `esmeralda factory <logs\|look\|conversations\|inspect> [<agent>] [--env dev\|prd] [--team <team>] [--json]` | — | Read-only debugging of factory agents without the Scion CLI: an agent's `agent.log` (`logs --tail N`), its current terminal (`look`, exit `1` when it is not running), the project's conversations, your hub notifications and each agent's initial task and creator (`conversations`), and a post-mortem of a stopped agent over IAP SSH (`inspect`: gemini-cli session history and workspace git state copied with `docker cp`, outside the repository, plus a summary). See [Debugging agents](../5-integrations/scion-bootstrap-runbook.md#7-debugging-agents). |
| `esmeralda logs <target> [--env dev\|prd] [--minutes 30] [--severity DEFAULT] [--limit 50] [--json]` | `make logs TARGET_NAME=... ENV=dev` | Pulls recent Cloud Logging entries for an agent (Reasoning Engine) or MCP/gateway service (Cloud Run), collapsing multi-line Python tracebacks and deduplicating repeated messages with an `(xN)` counter. |
| `esmeralda contracts [--section all\|entrypoint\|gateway_adapter\|agent_card\|env_yaml] [--json]` | — | Prints the architectural contracts (`entrypoint`, `gateway_adapter`, `agent_card`, `env_yaml`) and each environment's current `gateways` configuration so teams can verify interface compatibility before writing code. |
| `esmeralda guard [--staged \| --diff <range> \| --all] [--json]` | `make guard` | Public-repository sensitive-content scanner across staged changes, a diff range, or all tracked files. Exits `1` if any secret, forbidden path, or local marker is detected. |
| `esmeralda state <status\|migrate> [--bucket <name>] [--env all\|shared\|dev\|prd] [--dry-run] [--yes] [--write-env] [--json]` | — | Inspects the active Terraform state backend (`local` vs `gcs`) and safely migrates local `.local_states` units to a Layer 0 or BYO GCS bucket with an automatic pre-migration backup outside the repository. |

---

## 2. Inspecting the Platform (`doctor`, `status`, `units`, `contracts`)

Before running any infrastructure or workload change, operators verify their workstation credentials and inspect the live topology:

```bash
# 1. Verify workstation tools, ADC credentials, and frozen uv.lock
uv run esmeralda doctor --env dev

# 2. Inspect Git worktrees, container digests, entry point VIP, and deployed Engine IDs
uv run esmeralda status --env dev

# 3. List all Layer 0..5 Terragrunt units, their dependencies, and enabled/excluded state
uv run esmeralda units --env dev
uv run esmeralda units --env dev --layer 5

# 4. Inspect the platform's architectural contracts (e.g., gateway_adapter or agent_card)
uv run esmeralda contracts --section all
```

---

## 3. Safe Infrastructure Changes: Plan & Apply with the Destroy Guard

```bash
# Plan a single unit by short name or full path (or pass --all for the entire environment)
make plan UNIT=entrypoint ENV=dev
uv run esmeralda plan entrypoint --env dev --json

# Plan-first apply with the built-in destroy guard
make apply UNIT=entrypoint ENV=dev
uv run esmeralda apply entrypoint --env dev
```

`esmeralda apply <unit>` never runs an uninspected apply. It always writes a deterministic planfile to `.esmeralda/plans/<env>/<slug>.tfplan` first and inspects `terragrunt show -json` before touching cloud resources:

* **Safe plans (`destroy == 0` and `replace == 0`)**: applies the exact saved planfile (`terragrunt apply <planfile>`) and cleans up the single-use planfile afterward.
* **Destructive plans (`destroy > 0` or `replace > 0`)**: **refuses to apply with exit code `2`** and prints every resource that would be deleted or replaced. To proceed intentionally when a replacement is expected, pass `--allow-destroy` (or `ALLOW_DESTROY=1` with `make apply`).

`esmeralda deploy` applies several units through this same path, one at a time, and stops at the first refusal or failure. Preview a whole layer first:

```bash
uv run esmeralda deploy --layer 5 --env dev --dry-run
uv run esmeralda deploy --layer 5 --env dev
```

A dry run plans each unit against the deployed outputs of the units it depends on, so it needs those units applied. On a fresh environment only layers 0 and 1 can be planned: a later unit fails with "a dependency of this unit has not been applied yet". Deploy the first time layer by layer (`esmeralda deploy --layer N`), which still plans every unit before applying it.

---

## 4. End-to-End Verification & Log Triage (`verify`, `query`, `logs`)

In a zero-trust multi-agent architecture, checking that a Terraform deployment succeeded is not enough: a subtle mismatch in an Agent Registry URL, a missing `roles/iap.egressor` binding, or an expired certificate on the internal entry point will only surface when real traffic flows across the trust boundary.

### Running `esmeralda verify`

```bash
# Run all internal route probes + live queries with the operator's own user identity (dev only)
uv run esmeralda verify --env dev --gcloud-user-token

# Run only the fast gateway route probes (skipping LLM agent queries)
uv run esmeralda verify --env dev --skip-query

# When Apigee partner capabilities are enabled, run external B2B partner front-door probes
uv run esmeralda verify --env dev --partner
```

For a supplied user credential, use `ESMERALDA_USER_TOKEN` (preferred over `--user-token` to
keep it out of process arguments). The explicit dev-only `--gcloud-user-token` fallback is
used only when no credential is supplied; no fallback is enabled in prd. Configure the allowed
domains and the frontend OAuth client ID audiences using the
[MCP operator settings](../2-workloads-and-catalog/02-mcp-tool-servers.md#per-tool-end-user-authorization)
before deployment. The same token is forwarded to the specialist, its follow-up and the
orchestrator; it is not printed in verification results. `--partner` remains a separate check
without a user credential: discovery succeeds, and a user-required tool must return 401.
Internal verification fails on reported tool errors even if an agent also returns a textual answer.
An `ESMERALDA_MCP_ALLOWED_USER_AUDIENCES` override replaces the dev defaults: include
`32555940559.apps.googleusercontent.com` in that dev-only list when using `--gcloud-user-token`.

Under the hood, `uv run esmeralda verify --env dev` executes three verification stages:
1. **Gateway Route Probes (`scripts/vm/gateway_probes.sh`, run on the test VM over IAP SSH):** Connects from the internal test VM inside the Shared VPC to every host declared in `env.yaml`'s `catalog` (`customers.esmeralda.internal`, `orders.esmeralda.internal`, `notifications.esmeralda.internal`, `order-ops-specialist.esmeralda.internal`), verifying TLS against the internal Root CA, MCP `initialize` handshakes, and A2A agent card retrieval.
2. **Direct Specialist Query:** Sends a live order support query to `order-ops-specialist` on Vertex AI Agent Runtime and verifies that its MCP tool calls succeed through the Central Agent Gateway.
3. **Full Orchestrator-to-Specialist Query:** Sends Camila Rocha's order support inquiry to `support-assistant`, verifying the complete end-to-end chain: `support-assistant` → Central Agent Gateway → Internal HTTPS Entry Point (`order-ops-specialist.esmeralda.internal`) → `order-ops-specialist` → Central Agent Gateway → Internal HTTPS Entry Point (`*.esmeralda.internal/mcp`) → MCP Tool Servers.

### Querying Agents Directly (`esmeralda query`) & Tailing Logs (`esmeralda logs`)

When iterating on prompts or debugging a specific turn:

```bash
# Query a deployed agent on Vertex AI Agent Runtime (or locally with --url http://localhost:8080)
uv run esmeralda query --agent-dir apps/agents/support-assistant \
  --engine "projects/<project>/locations/us-central1/reasoningEngines/<engine-id>" \
  "What is the status of order ORD-2026-4102?"

# Fetch the last 30 minutes of deduplicated, traceback-collapsed logs for an agent or MCP tool
uv run esmeralda logs support-assistant --env dev --minutes 30
uv run esmeralda logs order-ops-specialist --env dev --severity WARNING
uv run esmeralda logs customers --env dev --limit 25
```

---

## 5. Operating Esmeralda from an AI Coding Assistant (`esmeralda mcp`)

Because every function in `esmeralda.ops` returns compact, structured JSON rather than raw console dumps, Esmeralda includes a built-in, **read-only Model Context Protocol (MCP) server** (`packages/esmeralda/src/esmeralda/ops/server.py`) that you can attach directly to your IDE coding agent (such as Gemini Code Assist, Claude Code, Cursor, or Cline).

### Configuring Your IDE Coding Agent

Add the following stdio server entry to your assistant's MCP configuration:

```json
{
  "mcpServers": {
    "esmeralda-ops": {
      "command": "uv",
      "args": [
        "run",
        "--frozen",
        "--all-packages",
        "esmeralda",
        "mcp"
      ]
    }
  }
}
```

### Tools Exposed by `esmeralda mcp`

Every MCP tool is annotated with `read_only_hint = True` and `destructive_hint = False`. There are **no** `apply` or `destroy` tools in the MCP server—your coding assistant can inspect, plan, test, and diagnose, and then recommend the exact `uv run esmeralda apply` command for you to review and run:

| MCP Tool Name | Parameters | What the Coding Agent Receives |
| :--- | :--- | :--- |
| **`status`** | `env`, `unit` (optional) | Git branch/SHA, active worktrees, deployed unit count, entry point VIP/domain, gateway routes, agent engine IDs, and MCP service URIs. |
| **`list_units`** | `env` | Every Terragrunt unit in the environment with its layer (`0..5`), dependencies, enabled flag, and local state status. |
| **`plan_unit`** | `env`, `unit` | Runs a read-only `terragrunt plan -lock=false` and returns resource counts (`add`, `change`, `destroy`, `replace`) plus one concise line per changed resource. |
| **`query_agent`** | `env`, `agent`, `message` | Queries the live Reasoning Engine in `<env>` and returns the agent's final answer, tool calls executed, token counts, latency, and pass/fail status. |
| **`test_gateway`** | `env` | Runs the gateway conformance probes from the internal test VM and returns per-host HTTP status codes and probe verdicts. |
| **`agent_logs`** | `env`, `agent`, `since`, `severity`, `limit` | Returns newest-first Cloud Logging entries with multi-line tracebacks collapsed to their final exception line and repeated lines deduplicated. |
| **`describe_contracts`** | *(none)* | Returns the architectural contracts (`entrypoint`, `gateway_adapter`, `env_yaml`, `agent_card`) and current `gateways` configuration across environments. |

*(For more details on how the `esmeralda` Python package is structured, see the [Esmeralda Library Usage Guide](../4-esmeralda-library/guide.md#operating-a-checkout-from-an-agent-esmeralda-mcp)).*

---

## 6. Repository Hygiene & Sensitive-Content Guard (`esmeralda guard`)

Because Esmeralda is a public reference blueprint—and because enterprise teams frequently adapt blueprints alongside internal architecture notes—`make bootstrap` (or `make hooks`) configures Git's `core.hooksPath` to `.githooks`, wiring `esmeralda guard` directly into every commit and push:

* **`.githooks/pre-commit`**: runs `uv run --frozen --package esmeralda esmeralda guard --staged` on staged diffs and file paths, blocking accidental commits of internal URLs, real GCP project suffixes, billing account IDs, `.env` files, Terraform state files, or any local marker term.
* **`.githooks/commit-msg`**: runs `uv run --frozen --package esmeralda esmeralda guard --message-file "$1"` to ensure commit messages stay clean of internal markers or bug IDs.
* **`.githooks/pre-push`**: runs `uv run --frozen --package esmeralda esmeralda lock --check` (offline) to verify `uv.lock` is in sync before any branch is pushed.
* **Full repository scan**: `make guard` (or `uv run esmeralda guard --all`) scans every tracked file in the repository on demand.

You can also add local, untracked regex patterns (one case-insensitive regex per line, `#` comments) to `$(git rev-parse --git-common-dir)/info/sensitive-patterns` or point `ESMERALDA_SENSITIVE_PATTERNS_FILE` at a local file outside the repository. To bypass the hook once for a reviewed false positive, set `SKIP_SENSITIVE_SCAN=1`.

### Identifier allowlist

A denylist only catches the names someone thought of in advance. The guard works the other way
around for environment identifiers: it extracts every value shaped like one and fails on any value
that is not on the reviewed allowlist in
[`contracts/guard-allowlist.yaml`](https://github.com/google/esmeralda/blob/main/contracts/guard-allowlist.yaml).

| Detected shape | Examples of what is flagged |
|---|---|
| email (and `corporate email` for the company domain) | a real person's or team's address |
| hostname or URL host (`internal hostname` for `corp`, `intranet`, `internal`, `lan` zones) | a company host, a real Cloud Run URL |
| project id (after `projects/`, `project =`, `--project`, registry paths) | a real project id with its random suffix |
| project number (12 digits after `projects/`, `project_number`, `service-`) | a real project number |
| billing account id, organization or folder id | any real one |
| monorepo path (`//depot/<path>`, `//<package>:<target>`) | paths from a private monorepo |

The allowlist holds only synthetic, placeholder and public values: RFC 2606 names (`example.com`,
`*.example`, `*.test`), the blueprint's private zone `*.esmeralda.internal`, the synthetic naming
schemes (`esm-<env>-*`, `demo-*`, mock service accounts, all-zero numbers), public Google API and
console hosts (`*.googleapis.com`), public registries and package hosts, documentation sites, and
the fictional sample data. Generated lock files and license texts are skipped.

* **A finding?** Replace the value with a placeholder (`<project-id>`, `example.com`) or a synthetic
  value that already matches the allowlist.
* **A value that is genuinely public or synthetic?** Add it to the narrowest kind in
  `contracts/guard-allowlist.yaml` (a glob, or `re:<regex>` for a full-match regex), with a comment
  if it is not obvious. The change is reviewed like any other code. Never add a real environment
  value.
* **A one-off on a single line?** End the line with a comment `guard: allow <reason>` (after `#`,
  `//`, `--`, `;` or `<!--`). The line's
  identifiers no longer fail the guard, but every escape is printed on each run (and in CI), so a
  reviewer sees it.
* **Calibrating?** `uv run --frozen esmeralda guard --all --identifiers-report` lists every value
  not on the allowlist with its count, without masking (run it locally, not in CI).

Findings print masked values, because CI logs are public.

### Secret scanning with gitleaks

When `gitleaks` is on `PATH`, `esmeralda guard` also runs it with the repository's
`.gitleaks.toml` (the default gitleaks rules, plus one narrow allowlist entry for the synthetic leak
canaries in tests): `gitleaks dir` for `--all`, `gitleaks git --log-opts <range>` for `--diff`, and
the staged changes for `--staged`. Inline `gitleaks:allow` comments are ignored. Without the binary
the guard prints a notice and skips it. The **Guards** workflow installs a pinned, checksum-verified
gitleaks release and passes `--require-gitleaks`, so CI always runs it.

### Local marker terms

The built-in rules are generic (keys, tokens, shortlinks, id formats). Names and markers specific to
your deployment (organization or team names, internal hostnames, project naming schemes) go in a
**local terms file outside the repository**: `~/.config/esmeralda/guard-terms.txt`, or the path in
`ESMERALDA_GUARD_TERMS_FILE`. One term or regex per line, `#` comments; each is matched
case-insensitively as a whole word in added lines, file paths and commit messages. In Python files
the guard also joins string literals concatenated with `+`, implicit adjacency, `str.join` or
f-strings before matching, so a term split into fragments is still caught. Without the file the
guard runs the built-in rules only (it says so, and `esmeralda doctor` reports it); a terms file
inside the checkout is refused.

!!! warning "Never put deployment-specific markers in the repository"
    Deployment-specific markers belong in the local terms file, never in the repository, not even
    split, concatenated or encoded. `tests/guards/test_guard_no_marker_lists.py` fails on a
    hardcoded word list in the guard sources.

---

## Where to Go Next: Section 3 (Platform Foundations) & Section 4 (`esmeralda` Library)

In **Section 2**, we saw how Layer 4 surrounds our platform with a zero-trust **Central Agent Gateway** ([2.1](./01-central-agent-gateway.md)), enforces **Capability-Based Governance** with per-target access (the semantic NLC manifest is not enforced yet) ([2.2](./04-capability-based-governance.md)), attributes **FinOps token costs and Golden Signals across team projects** ([2.3](./03-centralized-monitoring-and-dashboards.md)), and empowers human operators and AI assistants with **safe Day-2 operations** ([2.4](./04-operating-with-agents.md)).

Next, turn to **[3.0 Platform Foundations — Overview (Layers 1–3)](../1-platform-foundations/index.md)** to see how the cloud landing zone beneath the trust boundary is bootstrapped, or jump to **[4.0 The `esmeralda` Runtime & Operations Library](../4-esmeralda-library/index.md)** to explore the Python SDK and CLI.
