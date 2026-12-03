# Scion Approved Commands for Esmeralda (`esmeralda-dev-tester`)

This directory documents how Esmeralda wires Scion's **Approved Commands** (`hub.command_requests`) so `esmeralda-dev-tester` can run live `dev` validation without holding `dev` or `prd` deploy credentials.

## How Scion Approved Commands Work

Scion's `hub.command_requests` feature (alpha, off by default in Scion `v0.4.0-preview.5`) separates **proposing** a command from **executing** it:

1. The LLM agent (`esmeralda-dev-tester`) runs with **no GCP deploy credentials** and proposes a single shell command to a named human approver via `scion message --command-request`.
2. The named human approver reviews the exact command bytes, working directory, timeout, and canonical SHA-256 hash on the approval card (in the Scion Web UI or CLI) and either **approves** or **dismisses** it using an interactive human session (agent tokens, UATs, visitors, and federated credentials are refused with `403`).
3. On approval, the Hub atomically transitions the request (`pending -> approved`), records a single `command_runs` entry (at-most-once execution), and dispatches the command over **Conduit** into the approver's **execution container** (`shell` harness-config).
4. The command runs inside the approver's execution container using the approver's CLI credentials in `$HOME` (such as `gcloud`, `terraform`/`terragrunt`, and `~/.config/esmeralda/env`), which remain completely unreachable from LLM agent containers.
5. When the run finishes, the Hub sends a structured `command-response` message back to the requesting agent (including a redacted `<= 4 KiB` output tail when `--share-output` is opted in).

> **Note on policy enforcement:** Scion enforces principal identity, canonical SHA-256 integrity, at-most-once execution, 24-hour expiry, and audit logging on the Hub, but does not natively parse a server-side command-allowlist YAML. [`policy.yaml`](policy.yaml) is Esmeralda's declarative command contract: it governs what `esmeralda-dev-tester` is instructed to run vs. propose vs. never emit, and serves as the review checklist for human approvers and offline validation checks.

---

## 1. Enable Required Scion Hub Experiments

`hub.command_requests` requires `hub.conduit` and `hub.exec_containers`. All three must be enabled on the Scion Hub by a Hub administrator (either in **Admin -> Server Config -> Experiments** or via the CLI):

```bash
scion hub experiments enable hub.conduit hub.exec_containers hub.command_requests
```

Notes from Scion's experiment contract:
- `hub.conduit` defaults on for workstation/single-node Hubs and off on hosted HA Hubs; turning it on for an external Conduit relay takes effect after a relay restart.
- `hub.exec_containers` and `hub.command_requests` default off on all Hubs.
- Verify enabled experiments with `scion hub experiments list` (or `scion whoami --full` inside an agent).

---

## 2. Set Up the Maintainer's Execution Container

Each human maintainer who will approve `dev` deploy commands sets up a personal execution container (`shell` harness-config):

1. Start an execution container **after** enabling `hub.command_requests` (execution containers started earlier do not advertise the Conduit `exec-start` and `exec-status` routes until restarted):
   ```bash
   scion start <my-exec-container> --harness-config shell
   ```
2. Register it as your default execution container:
   ```bash
   scion exec-container set <my-exec-container>
   ```
3. Attach to the execution container and sign in with your own credentials inside `$HOME` (never in `/workspace`, which may be shared with LLM agents):
   - `scion login` (authenticates the `scion` CLI in human mode)
   - `gcloud auth application-default login` (for `dev` Terraform/Terragrunt and `esmeralda verify`)
   - Place `ESMERALDA_BILLING_ACCOUNT` (and optional `ESMERALDA_ORG_ID`) in `~/.config/esmeralda/env` (`chmod 600`)
   - Keep a clean Esmeralda checkout inside `$HOME` (for example `/home/scion/esmeralda`) to use as `--workdir`

> A `stopped` execution container is never auto-started on approval (`409 exec_container_stopped`). Start it before approving pending requests.

---

## 3. Register and Run `esmeralda-dev-tester`

The `esmeralda-dev-tester` template lives at `apps/factory/agents/esmeralda-dev-tester/` (declared by its owner team, platform, in `catalog/teams/platform/factory/esmeralda-dev-tester.yaml`). Start an agent from it (or import it into your Hub template store):

```bash
scion start dev-tester-pr-123 \
  --type ./apps/factory/agents/esmeralda-dev-tester \
  "Validate PR #123 (<sha>) in dev. Dev lock held. Approver: <maintainer@example.com>. Workdir: /home/scion/esmeralda."
```

The template sets:
- `default_harness_config: gemini-cli`
- `model: gemini-3.7-flash`
- Run limits for one cycle (`max_turns: 0` (off), `max_model_calls: 150`, `max_duration: 2h`): few model calls, but long waits for the approver and the commands themselves
- `persistence: ephemeral` and `UV_FROZEN: "1"`

---

## 4. Reviewing and Approving Requests

When `esmeralda-dev-tester` proposes a command (for example `uv run --frozen esmeralda apply entrypoint --env dev` or `uv run --frozen esmeralda verify --env dev`), check the approval card against [`policy.yaml`](policy.yaml):

1. **Matches an allowed `require_approval` shape** (`build`, `apply`, or `verify` targeting `--env dev`, using `uv run --frozen`).
2. **No denied patterns:** no `--env prd`, no `git push`, no `terraform destroy` / `esmeralda destroy`, no `--allow-destroy`, no shell chaining (`&&`, `;`, `|`) or `bash -c` wrappers.
3. **Safe `--workdir`:** absolute path inside `$HOME` (never `/workspace`).
4. **Plan summary reviewed:** every `apply` proposal cites the read-only `esmeralda plan <unit> --env dev` summary.

Approve or dismiss from the Web UI (`/profile/agent-executions` or inline chat card) or from the CLI:

```bash
# Interactive terminal: prints exact script, workdir, timeout, target container, and SHA-256
scion command request approve <request-id>

# Non-interactive confirmation with canonical SHA-256
scion command request approve <request-id> --confirm-sha256 <64-char-hex>

# Dismiss with a reason (<= 500 chars)
scion command request dismiss <request-id> --reason "Plan shows unexpected destroy"
```
