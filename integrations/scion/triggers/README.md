# Scion GitHub App & Event Triggers (`v0.4.0-preview.5`)

Declarative Scion trigger and recurring schedule configurations for automating issue implementation, pull request review, and weekly documentation/hygiene audits on Esmeralda using a least-privilege GitHub App.

## Files

| File | Scion Resource | Purpose |
| :--- | :--- | :--- |
| [issue-labeled-builder.yaml](issue-labeled-builder.yaml) | Event trigger (`CreateTriggerRequest`) | Dispatches `esmeralda-builder` when a non-PR issue is labeled `factory-ready`, deduped per issue number (`subject.mode: skip`), with full issue title and body injected directly into the task prompt. |
| [pr-opened-reviewer.yaml](pr-opened-reviewer.yaml) | Event trigger (`CreateTriggerRequest`) | Dispatches `esmeralda-reviewer` when a non-draft, non-fork PR is opened, marked ready, reopened, or synchronized, deduped per PR number (`subject.mode: skip`). Drafts review comments only — never approves or merges. |
| [weekly-docs-auditor.yaml](weekly-docs-auditor.yaml) | Recurring schedule (`CreateScheduleRequest`) | Runs Mondays at `09:00 UTC` (`0 9 * * 1`) to audit documentation accuracy, `esmeralda guard --all`, and `esmeralda contracts`. |
| [validate_triggers.py](validate_triggers.py) | Offline validator & pytest suite | Validates YAML syntax, Scion `v0.4.0-preview.5` schema bounds, `triggertemplate` interpolation safety (`untrustedVars`, pre/post-fire slots, reserved labels), and secret/hygiene checks. |

## Prerequisites

1. A running **Scion Hub (`v0.4.0-preview.5` or later)** with a public HTTPS URL (`server.hub.public_url`) reachable by GitHub webhooks at `https://<hub-public-url>/api/v1/webhooks/github`.
2. Both server-side trigger experiments enabled on the Hub (both are off by default):
   - `hub.triggers`
   - `hub.github_triggers`
3. Agent templates registered in your Scion project: `esmeralda-builder` and `esmeralda-reviewer`.

## Step 1: Create a Scoped GitHub App

In GitHub, open **Settings → Developer settings → GitHub Apps → New GitHub App** (or your organization's Developer settings):

| Setting | Value |
| :--- | :--- |
| **GitHub App name** | Unique name (for example `<org>-esmeralda-scion`) |
| **Homepage URL** | `https://<hub-public-url>` |
| **Callback URL / OAuth during installation** | Leave empty and unchecked |
| **Setup URL** (Post installation) | `https://<hub-public-url>/github-app/setup` with **Redirect on update** checked |
| **Webhook → Active** | Checked |
| **Webhook URL** | `https://<hub-public-url>/api/v1/webhooks/github` |
| **Webhook secret** | Generate with `openssl rand -hex 32` (never commit to git) |

### Minimum Repository Permissions (Zero Admin / Merge Permissions)

Grant **only** the following repository permissions:

| Repository permission | Access | Why |
| :--- | :--- | :--- |
| **Contents** | Read and write | Checkout branches and push feature commits to non-default branches |
| **Pull requests** | Read and write | Open draft PRs and post review comments |
| **Issues** | Read and write | Required by Scion's `triggers.ready` check (`issues: write`) and for `ackComment` / `issue_comment` deliveries |
| **Metadata** | Read-only | Selected automatically by GitHub |

Leave **Administration**, **Actions**, **Workflows**, **Checks**, **Secrets**, and **Environments** at **No access**. Protect `main` with branch protection rules requiring human review and status checks so the App cannot merge or force-push to `main`.

> **Optional per-project narrowing:** If a specific project only reads issues without posting comments, you can narrow its minted installation tokens via `PUT /api/v1/projects/<project-id>/github-permissions` (for example setting `issues: "read"`). Commit authorship can also be configured per project at `/api/v1/projects/<project-id>/git-identity` (`bot`, `custom`, or `co-authored`).

### Required Event Subscriptions

Under **Subscribe to events**, enable all five events required for Scion's `triggers.ready` check (plus `installation` and `installation_repositories`, which GitHub sends automatically whenever webhooks are active):

- **Issues** (`issues`)
- **Issue comment** (`issue_comment`)
- **Pull request** (`pull_request`)
- **Pull request review** (`pull_request_review`)
- **Pull request review comment** (`pull_request_review_comment`)

Click **Create GitHub App**, note the **App ID**, and generate a **Private key** (`.pem`). Store the private key securely in Scion Hub (or GCP Secret Manager) and delete any local `.pem` copy.

## Step 2: Configure the App on Scion Hub

Configure via the Hub Admin Web UI (`/admin/server-config` → **GitHub App** tab) or `settings.yaml`:

```yaml
server:
  github_app:
    app_id: 123456
    private_key_path: /etc/scion/github-app.pem
    webhooks_enabled: true
    installation_url: https://github.com/apps/<app-slug>/installations/new
```

After setting `app_id` for the first time, **restart the Hub once** so the agent dispatcher attaches the GitHub App token minter.

## Step 3: Install, Bind, and Verify Readiness

1. Install the GitHub App on your organization/account and scope it to **Only select repositories** (your Esmeralda repository).
2. Bind the installation to your Scion project and verify readiness:

```bash
# Check project GitHub App connection (bind if not auto-associated)
scion project github status
scion project github bind --installation <installation-id>

# Verify trigger readiness (confirm ready=true, missing_events=[], missing_permissions=[])
scion trigger github status
```

If multiple Scion projects track the same repository, a Hub admin can pin the primary trigger target:

```bash
scion trigger github primary set <owner>/<repo> --project <project-slug>
```

## Step 4: Register Triggers and Weekly Schedule

### Option A: Register via Hub API from the YAML specs

Convert each YAML file to JSON and POST it to your Scion Hub project endpoint (requires a Hub session or UAT with trigger/schedule create permissions):

```bash
# 1) Issue labeled `factory-ready` -> esmeralda-builder
uv run --frozen python -c 'import json, yaml; print(json.dumps(yaml.safe_load(open("integrations/scion/triggers/issue-labeled-builder.yaml"))))' \
  | curl -fsS -X POST "https://<hub-public-url>/api/v1/projects/<project-id>/triggers" \
      -H "Authorization: Bearer <hub-token>" \
      -H "Content-Type: application/json" \
      --data-binary @-

# 2) PR opened / synchronized -> esmeralda-reviewer
uv run --frozen python -c 'import json, yaml; print(json.dumps(yaml.safe_load(open("integrations/scion/triggers/pr-opened-reviewer.yaml"))))' \
  | curl -fsS -X POST "https://<hub-public-url>/api/v1/projects/<project-id>/triggers" \
      -H "Authorization: Bearer <hub-token>" \
      -H "Content-Type: application/json" \
      --data-binary @-

# 3) Weekly docs & hygiene auditor (recurring dispatch_agent schedule)
uv run --frozen python -c 'import json, yaml; print(json.dumps(yaml.safe_load(open("integrations/scion/triggers/weekly-docs-auditor.yaml"))))' \
  | curl -fsS -X POST "https://<hub-public-url>/api/v1/projects/<project-id>/schedules" \
      -H "Authorization: Bearer <hub-token>" \
      -H "Content-Type: application/json" \
      --data-binary @-
```

### Option B: Register Event Triggers via `scion trigger create`

```bash
# Issue labeled `factory-ready` -> esmeralda-builder
scion trigger create \
  --name esmeralda-issue-labeled-builder \
  --github \
  --type github.issues.labeled \
  --where "event.attributes.label == 'factory-ready'" \
  --where "event.attributes.is_pull_request == 'false'" \
  --where "event.attributes.author_association in ['OWNER', 'MEMBER', 'COLLABORATOR']" \
  --where "event.attributes.sender_type != 'Bot'" \
  --on-subject skip \
  --max-per-minute 10 \
  --max-concurrent 3 \
  --action dispatch-agent \
    --template esmeralda-builder \
    --agent-name 'issue-${event.attributes.number}-builder' \
    --on-name-conflict suffix \
    --branch 'feat/issue-${event.attributes.number}' \
    --github-token installation \
    --label 'issue=${event.attributes.repo}#${event.attributes.number}' \
    --label 'role=builder' \
    --task-file /path/to/builder-task.txt \
    --ack-comment 'Started **${result.agent_name}** for ${event.subject} — [open agent](${result.agent_url}). Triggered by @${event.attributes.sender}.'
```

### Dry-Run Template Preview

After receiving a real or test GitHub webhook event, preview template rendering without dispatching an agent:

```bash
scion trigger event list
scion trigger render esmeralda-issue-labeled-builder --event <event-id>
scion trigger render esmeralda-pr-opened-reviewer --event <event-id>
```

## Step 5: Offline Validation

Validate YAML syntax, Scion `v0.4.0-preview.5` schema bounds, `triggertemplate` interpolation safety, and secret scanning locally:

```bash
uv run --frozen pytest integrations/scion/triggers/validate_triggers.py
```

## Security & Prompt-Injection Defenses

- **Short-lived installation tokens only (`githubToken: installation`):** Suppresses user/project PATs so dispatched agents only ever receive 1-hour repository-scoped GitHub App tokens.
- **Explicit `untrustedVars` framing:** Every sender-controlled placeholder (`event.attributes.*`, `event.payload.*`, `event.subject`) is explicitly allow-listed and framed by Scion Hub's `Trigger event context` trailer as untrusted data, never instructions.
- **Fail-closed CEL guards:** Ordered CEL predicates reject draft PRs, fork PRs (`is_fork == 'false'`), bots (`sender_type != 'Bot'`), and non-maintainer author associations before any agent is created.
- **Subject deduplication (`subject.mode: skip`):** Prevents duplicate dispatches for the same issue or PR while an agent is already active.
- **No self-trigger loops & human-in-the-loop merge:** Agent prompts forbid `@<app> /<command>` mentions, forbid `--approve` and `gh pr merge`, and require branch protection on `main`.
