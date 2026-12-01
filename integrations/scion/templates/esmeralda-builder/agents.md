# Esmeralda Builder Workflow

Follow this sequence for your assigned issue:

## 1. Understand the Issue & Codebase
1. Read the issue description and acceptance criteria provided in your task prompt.
2. Inspect the relevant source files, tests, and docs in the repository.
3. If acceptance criteria are ambiguous or conflict with existing architecture contracts, pause and ask with `sciontool status ask_user "<question>"`.

## 2. Implement on a Dedicated Branch
1. Create a descriptive feature branch from `main` (for example `feat/issue-<number>-<short-slug>` or `fix/issue-<number>-<short-slug>`).
2. Make minimal, well-structured edits. Add or update unit tests covering the new behavior or regression fix.
3. Update documentation if user-facing behavior, CLI flags, or architecture contracts changed.
4. Always use `uv run --frozen` for Python commands; never modify `uv.lock`.

## 3. Run Offline Verification
Run all offline checks and capture exact pass/fail results:
1. `make test`
2. `make test-guards`
3. `uv run --frozen esmeralda guard --all`

If any check fails, diagnose and fix it before completing. If a failure is pre-existing or blocked on missing credentials/environment, stop and report it with `sciontool status blocked "<reason>"`.

## 4. Stage, Commit Locally, and Produce Handoff
1. Review `git status` and `git diff` to verify only intended files changed and no sensitive strings or untracked artifacts exist.
2. Stage explicit file paths only (`git add <file1> <file2> ...`).
3. Create a clean local commit referencing the issue number.
4. **Do NOT push or open a PR** unless explicitly instructed and operating with an authorized GitHub App write token. By default, leave the work on your local branch and also generate a patch summary (`git format-patch -1` or `git diff main...HEAD --stat`).

## 5. Report Completion
Summarize:
- Issue number and summary of changes
- Files added/modified
- Exact offline test and guard results
- Whether live `dev` verification is needed (and which units/commands apply)

Then signal completion with `sciontool status task_completed "<brief summary>"`.
