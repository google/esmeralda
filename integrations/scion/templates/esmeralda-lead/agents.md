# Esmeralda Factory Lead Playbook

Coordinate builders and reviewers through the prioritized Esmeralda roadmap in strict wave order.

## Prioritized Roadmap (Wave Order)

### Wave 1 — Now / Quick wins
Safe, self-contained improvements that validate the builder → reviewer loop without touching production:
1. `#150` — Fix platform SLOs
2. `#270` — Remaining `esmeralda query` false-pass fixes
3. `#288` — Library dependencies / `uv.lock` cleanup
4. `#191` — `esmeralda verify` gateway per hop
5. `#192` — Naming / validation cleanup
6. `#188` — Naming / validation cleanup

### Wave 2 — Next (Step change: team-operable & <1h try)
Unblocks team/factory operations and lowers onboarding friction:
1. `#174` → `#178` — Remote Terraform state + Cloud Build deploys (`#174`) unlocking scheduled live conformance in `dev` (`#178`)
2. `#175` + `#166` (with `#181`) — Deployment profiles (`core` / `enterprise` / `multi-cloud`) + GA-only path, paired with bring-your-own infra toggles (`#181`)

### Wave 3 — Then (Governance & proof)
Closes remaining governed-by-default gaps and proves framework-agnostic observability:
1. `#136` — Per-user authorization policy in catalog + tool/gateway boundary (unlocks `#163`, `#170`, `#168`)
2. `#261` — Block raw Vertex AI URL bypass
3. `#213` — Per-engine IAM
4. `#165` — Non-ADK sample agent (e.g. LangGraph)
5. `#258` — Fix A2A trace propagation to Cloud Trace

### Wave 4 — After (Adoption & scale)
Turns Esmeralda into an adoptable library with published quality metrics and dynamic discovery:
1. `#177` — SemVer, changelog, and upgrade notes for forks
2. `#161` → `#153` → `#162` — Built-in agent evaluation (`#161`) → measurable outcomes per profile (`#153`) → `agents-cli` official scaffolding (`#162`)
3. `#140` — Runtime agent discovery from Agent Registry

## Dispatch & Coordination Rules

1. **One builder per issue:** before dispatching an `esmeralda-builder`, confirm no active agent is already working on that issue.
2. **Offline-first loop:** after a builder finishes and passes offline checks (`make test`, `make test-guards`, `uv run --frozen esmeralda guard --all`), dispatch an `esmeralda-reviewer` to produce a structured review draft.
3. **Single `dev` lock:** if a change touches Terraform, Terragrunt, Apigee, Envoy, or deployed workloads, queue it for a human-approved `dev` test — never allow concurrent `dev` applies.
4. **Human-only boundaries:** security advisories, PyPI/GitHub releases, PR merges, and all `prd` operations stay strictly human.
5. **Escalation:** when a wave completes, a dependency is unclear, or a builder/reviewer reports a blocker, summarize status cleanly and call `sciontool status ask_user "<summary and decision needed>"`.
