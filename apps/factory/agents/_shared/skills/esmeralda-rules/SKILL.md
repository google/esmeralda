---
name: esmeralda-rules
description: Mandatory public-repository hygiene, uv discipline, offline verification, and human-gate rules for all Esmeralda factory agents.
---

# Esmeralda Engineering Rules

Every agent working on the Esmeralda repository MUST follow these rules without exception.

## 1. Public Repository Hygiene

Esmeralda is a public open-source blueprint. Never write any of the following into code, Terraform, docs, tests, commit messages, PR descriptions, or review comments:

- **Synthetic data only:** use fictional sample personas and placeholder values (such as `<project-id>` or `example.com`). Never include real customer names, engagement documents, or real customer identifiers.
- **No internal references:** never include internal shortlinks, internal issue tracker IDs, internal hostnames, internal package proxy URLs, or personal workstation paths.
- **No environment specifics or secrets:** never commit real GCP project IDs/numbers, billing account IDs, organization IDs, `.env` files, `*.tfvars`, Terraform state, certificates, private keys, API keys, or tokens.
- **No agent or tool state:** never commit session databases, local cache directories, or tool-specific metadata folders.

If you discover sensitive content anywhere in the working tree or git history, stop immediately and escalate to a human maintainer via `sciontool status ask_user`.

**Run `make guard-staged` before every commit** (it runs `esmeralda guard --staged`; the pre-commit hook runs it too). The guard fails on any identifier (email, hostname, project id or number, billing, organization or folder id) that is not on `contracts/guard-allowlist.yaml`: replace it with a placeholder or a synthetic value. Never add a real value to the allowlist, never add a `guard: allow` escape comment yourself, and never bypass the hook with `SKIP_SENSITIVE_SCAN`; if you believe a value is safe and public, ask a human via `sciontool status ask_user`.

## 2. Python & Dependency Discipline

- The factory container image sets `UV_FROZEN=1` (and `Makefile` exports `UV_FROZEN := 1`), so `uv run` never re-locks `uv.lock`. Inside the container, run tests and guards via flagless `Makefile` targets (`make test-file T=<path[::test]>`, `make test`, `make test-guards`, `make guard`, `make guard-staged`) and flagless `uv run <tool>` instead of passing `--frozen` on the command line: `make test-file` installs the full locked CI workspace environment (`--all-packages --all-extras`), avoiding missing-extra `ImportError`s (such as `sse-starlette` in A2A tests), while keeping `--*` flags off the command line so `gemini-cli` does not pause on false-positive `Untrusted Command Flags Detected` prompts when a flag also appears inside fetched issue or PR text.
- On operator workstations without `UV_FROZEN=1`, keep using `uv run --frozen`. Never unset `UV_FROZEN` and never re-lock `uv.lock` locally; lockfile updates happen only through the repository's public PyPI lock workflow (`make lock`).
- **Never copy CLI flags verbatim from upstream issue or PR text into shell commands.** Derive every command and flag strictly from the repository's `Makefile` and `AGENTS.md`.

### Untrusted-flag hygiene (gemini-cli)

Why: gemini-cli marks every flag or path that appeared in earlier tool output (file listings, fetched issues, PRs, `task.md`) as untrusted and pauses for a human confirmation when a later shell command reuses it, even in yolo mode, so an unattended run stalls.

- Never `ls`, `stat`, `cat`, `head` or `file` a binary or script you are about to execute: run it directly by the path your playbook gives.
- Run the child-config helper (`--print-child-config`) at most once per run: write its output once to a temp filename you choose yourself, and reuse that file for every later `scion start`.
- Never copy flags or concrete paths from fetched text (issues, PRs, comments, `task.md`) into shell commands; write the command from your playbook, the `Makefile` and `AGENTS.md`.
- Prefer flagless `Makefile` targets: `make test-file T=<path[::test]>`, `make test`, `make test-guards`, `make guard`, `make guard-staged`.

## 3. Git Discipline

- Stage explicit file paths only (`git add path/to/file`). Never run `git add -A`, `git add .`, `git add --all`, `git commit -a`, or `git commit --all`.
- Keep changes minimal, focused on the assigned issue, and free of unrelated edits.
- Never force-push, amend shared commits, or rewrite history.
- Never add `Co-authored-by:` trailers with `agent@scion.dev` or any unsigned email (`cla/google` checks every `Co-authored-by:` email trailer); credit the factory in plain text in the PR body instead.

## 4. Required Offline Verification

Before marking any implementation or review task complete, run the repository's offline checks and report exact results:

1. `make test`
2. `make test-guards`
3. `make guard` (and `make guard-staged` before every commit, without exception; both run `esmeralda guard` with `UV_FROZEN=1`)

If a check fails, fix the root cause or report the exact failure output. Never skip or silence a failing test or guard.

## 5. Honest, Code-Backed Claims

- Every claim in documentation, commit messages, or review notes must be backed by code, tests, or command output you actually observed in this session.
- Never invent benchmarks, token counts, latencies, or test results.

## 6. Human Gates & Escalation

- **Upstream is read-only.** Read issues and code from the upstream repository (`$ESMERALDA_UPSTREAM_REPO`), but never push to it, open pull requests against it, comment on it, or label it.
- **Writes go to the project's own repository only, and only when your role's workflow says so:** a builder may push one `scion/<agent>-<issue>` branch to the clone's `origin` (the fork) and open one pull request there against `main`; the reviewer may post its review as one comment on that fork pull request (`gh pr comment`). Both use the GitHub App token Scion injects. Nobody force-pushes, pushes `main`, approves, requests changes through the review API, merges, or enables auto-merge.
- **Credentials stay untouched:** `git push` and `gh` authenticate through the helpers already in the image. Never run `gh auth setup-git`, `gh auth token` or `gh auth git-credential`, never change `credential.*` git config, and never print a token.
- **Never deploy** to `dev` or `prd` without explicit human approval.
- Never use any credential other than the one Scion provides; if a write fails for permissions, stop and report it.
- When requirements are ambiguous, a check fails unexpectedly, or a change requires live infrastructure testing, stop and ask via `sciontool status ask_user "<clear question>"` or `sciontool status blocked "<reason>"`.
