---
title: "Contributing guide"
description: "How to contribute to Esmeralda: sign the CLA, run the offline tests and strict docs build, change dependencies through the uv lock workflow, and follow conventions."
---

# How to Contribute

We would love to accept your patches and contributions to this project.

## Before you begin

### Sign our Contributor License Agreement

Contributions to this project must be accompanied by a
[Contributor License Agreement](https://cla.developers.google.com/about) (CLA).
You (or your employer) retain the copyright to your contribution; this simply
gives us permission to use and redistribute your contributions as part of the
project.

If you or your current employer have already signed the Google CLA (even if it
was for a different project), you probably don't need to do it again.

Visit <https://cla.developers.google.com/> to see your current agreements or to
sign a new one.

### Review our Community Guidelines

This project follows [Google's Open Source Community
Guidelines](https://opensource.google/conduct/).

## Contribution process

### Code Reviews

All submissions, including submissions by project members, require review. We
use [GitHub pull requests](https://docs.github.com/articles/about-pull-requests)
for this purpose.

## Local development and testing

Esmeralda is a [`uv`](https://docs.astral.sh/uv/) workspace driven by the root
[`Makefile`](../../Makefile). Run `make help` to list every target. Before opening
a pull request, run at least:

```bash
make bootstrap    # install all workspace packages with uv and the git hooks, then the preflight check (esmeralda doctor)
make test-all     # Python unit tests (MCP services + both agents), `terraform validate` on every module and the Envoy gateway harness
```

`make bootstrap` only needs `uv` to sync the workspace. The preflight check at
the end (`make preflight`, an alias of `esmeralda doctor`) also looks for the
deploy tools (Python >= 3.10, Terraform >= 1.5, Terragrunt, `gcloud`, `jq`),
Application Default Credentials, the user-local env file and the `uv.lock`; a
failed check is reported but doesn't undo the bootstrap. You only need those
tools to deploy, not to run the offline tests.

**Envoy for the gateway harness:** 1.40.x, the version the gateway image pins
(at least 1.39: the Vertex AI routes need `gcp_authn` access tokens). On macOS,
`brew install envoy`. On Linux, copy the binary out of that image, as the
Gateway CI workflow does:

```bash
image="$(sed -n 's/^FROM //p' apps/services/envoy/Dockerfile)"
docker create --name envoy-bin "$image" >/dev/null
docker cp envoy-bin:/usr/local/bin/envoy ~/.local/bin/envoy && docker rm envoy-bin >/dev/null
```

The gateway harness (`make test-gateway-unit`) renders the Envoy config module and
runs it in a real `envoy` against local fakes, so it needs `envoy` and
`terraform` (or `tofu`) on your `PATH`, but no GCP access. The **Gateway**
workflow runs it, and validates the sandbox Terraform, on every PR and push to
`main` that touches the Envoy module or image, `tests/gateway`, the Makefile,
`pyproject.toml` or `uv.lock`. (`make test-gateway` is a different target: it
probes a deployed environment's routes from the test VM.)

### Repository guards in CI

The **Guards** workflow (`.github/workflows/guards.yml`) runs on every PR and
push to `main`, with no cloud credentials, and is meant to be a required status
check. It runs:

* `esmeralda guard --all` on every tracked file, `esmeralda guard --diff` and
  `--message-file` on each new commit, and `--message-file` on the PR title and
  description (they become the squash commit message). This is what the
  pre-commit and commit-msg hooks check locally; since every pushed commit is
  public, a secret added in one commit and removed in a later one still fails
  the PR.
* A pinned, checksum-verified `gitleaks` release, run by `esmeralda guard`
  (`--require-gitleaks`) with `.gitleaks.toml`. Every guard run also checks
  identifiers against `contracts/guard-allowlist.yaml`; see
  [Identifier allowlist](3-agentops-and-lifecycle/04-operating-with-agents.md#identifier-allowlist).
* `esmeralda catalog resolve --env all --check` (`catalog/.resolved/` is up to date).
* `make lock-check` and `make test-guards` (offline, with OpenTofu).

To reproduce it locally:

```bash
uv run --frozen esmeralda guard --diff origin/main...HEAD
uv run --frozen esmeralda catalog resolve --env all --check
make lock-check test-guards
```

The built-in guard rules are generic. Deployment-specific markers belong in a
local terms file (`~/.config/esmeralda/guard-terms.txt` or
`ESMERALDA_GUARD_TERMS_FILE`), never in the repository, not even split or
encoded; see [Local marker terms](3-agentops-and-lifecycle/04-operating-with-agents.md#local-marker-terms).

### Unit tests in CI

The **Tests** workflow (`.github/workflows/tests.yml`) runs `make test` on every
PR and push to `main`, with no cloud credentials and the locked dependencies
(`uv sync --frozen`): the unit tests of the five MCP services, both agents and
the `esmeralda` library. Like Guards, it is meant to be a required status check.
To reproduce it locally, run `make test`.

If you changed agent or MCP code, also exercise it locally (`--local-mcp` starts
and stops the five MCP servers on ports 8011-8015 for you):

```bash
# AI CoE specialist (A2A) -> local MCP servers
uv run esmeralda query --agent-dir apps/agents/order-ops-specialist --local-mcp "What is the status of order ORD-2026-4102?"
# CX orchestrator -> specialist -> local MCP servers
uv run esmeralda query --agent-dir apps/agents/support-assistant --local-mcp "What is the status of order ORD-2026-4102?"
```

If you have a deployed `dev` environment, `make test-e2e ENV=dev` checks the
specialist and then the orchestrator -> specialist path through the Agent
Gateway and the entry point, and `make test-gateway ENV=dev` probes every
catalog host through the entry point, including a real orchestrator query.

## Working with AI coding agents

The repository ships instructions for AI coding agents. The root
[`AGENTS.md`](https://github.com/google/esmeralda/blob/main/AGENTS.md) covers
the repo map, layer order, invariants, the commands that matter, testing
expectations and safety rules; nested `AGENTS.md` files in `infrastructure/`,
`apps/agents/`, `apps/services/` and `packages/esmeralda/` add local rules.
`GEMINI.md` and `CLAUDE.md` point to it. The docs site also publishes an
[`llms.txt`](https://google.github.io/esmeralda/llms.txt) index of every page
(source: `docs/src/llms.txt`). Keep these files accurate when you change a
convention, a command or a docs page.

## Documentation

The documentation site (<https://google.github.io/esmeralda/>) is built with
[MkDocs Material](https://squidfunk.github.io/mkdocs-material/) from
[`docs/src/`](index.md), configured in [`docs/mkdocs.yml`](../mkdocs.yml).

```bash
make docs-serve   # live preview on http://127.0.0.1:8000
make docs-build   # strict build into site/ (fails on broken links), same as CI
```

* Add a new page to the `nav` in `docs/mkdocs.yml`.
* Write plain GitHub Markdown: GitHub alerts (`> [!NOTE]`) and relative links
  to repo files (for example `../../../infrastructure/...`) are converted for
  the site at build time, so pages read well on github.com too.
* The *Make Targets* reference is generated from the Makefile's `## ...`
  comments: document a new target there, not in the docs.
* The **Docs** workflow builds every PR that touches the docs and publishes
  `main` to GitHub Pages.

## Dependencies

**What the lockfile is.** All Python dependencies (direct and transitive) of the
workspace are pinned, with hashes, in the root [`uv.lock`](../../uv.lock). Each
`pyproject.toml` only declares version *ranges*; `uv.lock` records the exact
versions that were tested.

**How images use it.** `esmeralda build images` (`make build-images`) exports each app's exact set from
`uv.lock` into `apps/**/requirements.lock` (generated, gitignored) and the
Dockerfile installs it with `--require-hashes`. An image therefore contains
exactly what is in `uv.lock`, never whatever is newest on PyPI on build day.

**Never run `uv lock` directly.** On machines that route `uv` through a
corporate package proxy, the proxy can hold back new releases for weeks and
would rewrite every URL in `uv.lock`. The Makefile sets
`UV_FROZEN=1`, so `uv` only installs what `uv.lock` says; to change the lock,
use `make lock`.

**`make lock`** (`esmeralda lock`) sends your local `pyproject.toml` files and
`uv.lock` to Cloud Build (CI/CD project), runs `uv lock` there against public
PyPI, streams the log and writes the new `uv.lock` into your working copy.
Nothing is pushed: review the diff and commit it yourself. It needs `gcloud`
access to the CI/CD project (`esmeralda lock --dry-run` shows what it would
run).

**How updates happen:**

| Situation | What to do |
|---|---|
| Routine and security updates | Nothing: Dependabot opens weekly PRs (7-day cooldown, OpenTelemetry and `google-*` grouped) that update `pyproject.toml` and `uv.lock`. Review and merge. |
| You edited a `pyproject.toml` (new dependency, new range) | `make lock`, then commit `uv.lock` with your change. |
| A library must be upgraded now | `make lock PKG=urllib3` (several: `PKG="urllib3 google-adk==2.11.0"`), then commit `uv.lock`. |

**Guards against a stale lock:**

* **git pre-push hook** (installed by `make bootstrap`, in `.githooks/`): runs
  `esmeralda lock --check` (as `make lock-check`) and blocks the push if
  `uv.lock` is out of date with the `pyproject.toml` files. The check is
  offline, against the public index, and takes milliseconds.
* **`make test-all`** and **`esmeralda doctor`** run the same check.
* The **uv.lock check** workflow runs it on every PR, for anyone without the
  hook.

`a2a-sdk` major versions are ignored by Dependabot until the A2A 1.x migration
is done.

**Terraform providers** are pinned in one file, `infrastructure/versions.yaml`:
one exact version per provider, for every Terragrunt unit.
`infrastructure/live/root.hcl` pins each unit to those versions and gives it
the single committed lock file, `infrastructure/.terraform.lock.hcl` (the same
versions with their checksums for Linux and macOS), so every checkout, worktree
and CI run installs the same providers (a state written by a newer provider
can't be planned by an older one). To upgrade:

1. change the version in `infrastructure/versions.yaml`;
2. run `uv run esmeralda lock --terraform` to regenerate the lock file;
3. run `make test-guards`, then `uv run esmeralda plan --all --env dev` and
   review every diff;
4. commit both files.

Modules only declare minimum versions. `make test-guards` fails if a module's
constraints reject the pinned version, or if the lock file doesn't match
`versions.yaml`.

Conventions:

* Use **layer** (L0 to L5), never "stage", for the infrastructure levels.
* Keep the team ownership model intact: CX orchestrators live in
  `apps/agents/cx-*` and the CX project; reusable A2A agents live in
  `apps/agents/ai-coe-*` and the AI CoE project.
* Never commit certificates or private keys (`*.pem` and `*.crt` are
  gitignored). Certificates are injected at deploy time (see the
  [Central Agent Gateway guide](3-agentops-and-lifecycle/01-central-agent-gateway.md#6-bring-your-own-container-byoc)).
* Don't hardcode project IDs in code or docs: read them from layer outputs, and
  write placeholders such as `esm-<env>-governance-<sfx>` in documentation.
* **Deploy images by digest, never by tag.** Cloud Run and Agent Runtime read a
  tag only when a revision is created, so a template that keeps saying
  `:dev-latest` never rolls out a rebuilt image. Every Layer 5 workload resolves
  the tag to its digest at plan time (`services/*/image.tf` →
  `local.image_by_digest`; the `google_artifact_registry_docker_image` data
  source in `agents/*`). Copy that pattern for new workloads:
  `make test-terraform` fails if a module deploys `image = var.…` directly, and
  `esmeralda deploy --layer 5` ends with `esmeralda build --verify`
  (`make verify-images`), which compares the digest
  each workload is running with the digest its tag points to.
