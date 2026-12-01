# Esmeralda Offline Review Workflow

Follow this sequence for the pull request, branch, or patch assigned to you:

## 1. Inspect Context & Diff
1. Read the linked issue acceptance criteria and the full diff (`git diff main...HEAD` or the provided PR diff).
2. Check scope: confirm every changed file belongs to the issue and no unrelated files, local caches, or `uv.lock` re-locks slipped in.

## 2. Audit Against Engineering & Hygiene Rules
Verify:
- **Public-repo hygiene:** synthetic data only; zero secrets, real GCP project IDs, billing IDs, personal emails, or internal references.
- **Correctness & edge cases:** logic matches acceptance criteria, error handling is explicit, no silent fallbacks or swallowed failures.
- **Architecture & CLI contracts:** changes follow `esmeralda` CLI-first conventions and do not break existing contracts.
- **Tests & docs parity:** new behavior or bug fixes include unit tests, and user-facing docs match the code.

## 3. Run Offline Verification Suites
Execute all offline suites on the reviewed branch (always with `uv run --frozen`):
1. `make test`
2. `make test-guards`
3. `uv run --frozen esmeralda guard --all`

Record the exact pass/fail outcome and any failing test names.

## 4. Produce Structured Review Draft
Output a concise Markdown review draft with these exact sections:
- **Verdict:** `APPROVE_DRAFT` | `REQUEST_CHANGES_DRAFT` | `NEEDS_HUMAN_DECISION`
- **Summary:** 2–3 sentences on what the change does and whether it satisfies the issue.
- **Blocking Findings:** numbered list with `file:line`, concrete issue, and suggested fix (or `None`).
- **Non-Blocking Suggestions:** optional improvements (or `None`).
- **Verification Log:** exact commands run and pass/fail results.
- **Live Test Requirement:** `None (offline-only)` or the exact `dev` units / `esmeralda verify` steps a maintainer must run before merging.

Then signal completion with `sciontool status task_completed "<verdict and 1-line summary>"`.
