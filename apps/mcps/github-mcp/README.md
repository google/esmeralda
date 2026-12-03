# Governed GitHub MCP Server (`apps/mcps/github-mcp`)

An enterprise, least-privilege **GitHub MCP server** designed to sit behind Esmeralda's internal HTTPS entry point and **Envoy MCP Gateway** (`CallerGuard` + SPIFFE / Agent Identity + Model Armor).

## Why This Server Exists

Giving autonomous coding agents a raw `GITHUB_TOKEN` or `gh` CLI inside their sandbox means prompt injection or a misbehaving tool call can call any GitHub API endpoint permitted by that token (merge PRs, delete branches, modify branch protection, or comment on upstream repositories).

This MCP server eliminates raw GitHub API credentials from agent sandboxes:

1. Agents authenticate to Esmeralda's Envoy MCP Gateway with their own **SPIFFE Agent Identity / GCP Service Account** OIDC ID token.
2. **Cloud Run IAM** and in-process **`CallerGuard`** cryptographically verify the caller and attribute the request to the paying team and run.
3. **`github-mcp`** enforces strict server-side repository allowlists, PR review restrictions, and optional per-caller tool policies, then mints and caches short-lived **GitHub App installation tokens** server-side (loaded from Secret Manager, never returned to callers, never logged).

> **Git transport remains separate:** `git clone` and `git push` continue to operate over Git transport (for example, Scion's short-lived `sciontool credential-helper` scoped strictly to the fork repository), while GitHub REST API control-plane actions (issues, PRs, diffs, checks, comments, reviews) go through this governed MCP server.

## Exposed Tools (9 Governed Operations)

| Tool | Access | Enforcement |
| :--- | :--- | :--- |
| `github_get_issue(owner, repo, issue_number)` | Read | `ALLOWED_READ_REPOS` (or `ALLOWED_WRITE_REPOS`) |
| `github_list_issues(owner, repo, state="open", labels=None, limit=30)` | Read | `ALLOWED_READ_REPOS`, excludes PRs, limit clamped `1..100` |
| `github_get_pr(owner, repo, pr_number)` | Read | `ALLOWED_READ_REPOS` |
| `github_list_prs(owner, repo, state="open", limit=30)` | Read | `ALLOWED_READ_REPOS`, limit clamped `1..100` |
| `github_get_pr_diff(owner, repo, pr_number)` | Read | `ALLOWED_READ_REPOS`, truncated at `GITHUB_MAX_DIFF_BYTES` (default 64 KiB) |
| `github_get_pr_checks(owner, repo, pr_number)` | Read | `ALLOWED_READ_REPOS` (check runs + commit statuses) |
| `github_comment_issue(owner, repo, issue_number, body)` | Write | Fail-closed `ALLOWED_WRITE_REPOS` (and not in `DENIED_WRITE_REPOS`) |
| `github_create_pr_review(owner, repo, pr_number, body, event="COMMENT")` | Write | `ALLOWED_WRITE_REPOS`; `APPROVE` **forbidden** by default (`ALLOW_PR_APPROVE=false`) |
| `github_create_pr(owner, repo, title, body, head, base="main", draft=True)` | Write | `ALLOWED_WRITE_REPOS` only (e.g. fork repo); upstream repos hard-refused |

### Intentionally Absent Capabilities

This server **never** exposes:
- `merge_pr` / merging pull requests
- `delete_branch` / deleting refs
- `push_files` / direct file commits via API
- `create_release` / publishing releases
- `update_branch_protection` / modifying repository settings

## Configuration (Environment Variables)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `ALLOWED_READ_REPOS` | *(empty — fail-closed)* | Comma-separated `owner/repo` list for read tools (e.g. `google/esmeralda,my-org/esmeralda-fork`). Wildcards (`*`) are rejected at startup. |
| `ALLOWED_WRITE_REPOS` | *(empty — fail-closed)* | Comma-separated `owner/repo` list for write tools (e.g. `my-org/esmeralda-fork`). Write tools refuse all calls when empty. |
| `DENIED_WRITE_REPOS` | *(empty)* | Explicit write denylist that overrides `ALLOWED_WRITE_REPOS` (e.g. `google/esmeralda`). |
| `ALLOW_PR_APPROVE` | `false` | When `false`, `github_create_pr_review` accepts only `COMMENT` and `REQUEST_CHANGES`. |
| `FORCE_DRAFT_PR` | `false` | When `true`, `github_create_pr` refuses `draft=False`. |
| `GITHUB_MAX_DIFF_BYTES` | `65536` | Byte cap for `github_get_pr_diff` (`1024..524288`). |
| `CALLER_TOOL_POLICY` | *(unset)* | Optional JSON map narrowing allowed tools and repos per verified `CallerGuard` caller. |
| `GITHUB_APP_ID` | *(unset)* | GitHub App ID for RS256 JWT minting (recommended production mode). |
| `GITHUB_APP_INSTALLATION_ID` | *(unset)* | Target GitHub App installation ID. |
| `GITHUB_APP_PRIVATE_KEY` | *(unset)* | GitHub App private key PEM injected from Secret Manager (`secret_key_ref`). |
| `GITHUB_APP_PRIVATE_KEY_FILE` | *(unset)* | Alternative file path to mounted private key PEM. |
| `GITHUB_TOKEN` | *(unset)* | Fallback static token from Secret Manager when GitHub App credentials are not configured. If neither App nor token is set, server runs in `public_readonly` mode and refuses all write tools. |
| `GITHUB_API_BASE_URL` | `https://api.github.com` | GitHub REST API base URL (HTTPS required, except loopback HTTP for local testing). |
| `ESMERALDA_CALLER_ALLOWLIST` | *(unset)* | Compiled `CallerGuard` JSON allowlist injected by Terraform. |

## Running Tests Offline

This directory uses only packages already locked in the repository's frozen `uv.lock` (`fastmcp`, `starlette`, `uvicorn`, `pyjwt`, `cryptography`, `opentelemetry-*`, Python stdlib).

```bash
uv run --frozen --package orders --extra dev pytest apps/mcps/github-mcp/tests/test_github_mcp.py
```

## Building the Container Image

```bash
uv run --frozen esmeralda build github-mcp
```

Full architecture, per-agent factory policy bindings, and deployment runbook: see [`docs/src/5-integrations/github-mcp.md`](../../../docs/src/5-integrations/github-mcp.md).
