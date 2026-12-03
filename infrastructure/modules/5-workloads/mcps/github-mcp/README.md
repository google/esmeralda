# `5-workloads/mcps/github-mcp`

Opt-in Layer 5 Terraform module deploying the **Enterprise Governed GitHub MCP Server** (`apps/mcps/github-mcp/`) on Cloud Run behind Esmeralda's internal HTTPS entry point and Envoy MCP Gateway.

## Security Guarantees Enforced by This Module

- **Internal-only ingress & digest pinning:** wraps `infrastructure/modules/5-workloads/services/mcp-service`, inheriting `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`, `local.image_by_digest`, Direct VPC Egress, per-service workload SA (`sa-github-mcp-<env>`), `CallerGuard`, and central `google_agent_registry_service` registration (`apps/mcps/github-mcp/tools.json`).
- **Zero plaintext secrets in Terraform state:** GitHub App private keys (`github_app_private_key_secret_id`) and fallback tokens (`github_token_secret_id`) are referenced strictly by Secret Manager secret ID and injected via Cloud Run `secret_key_ref` with least-privilege `roles/secretmanager.secretAccessor` granted only to `sa-github-mcp-<env>`.
- **Fail-closed repo & PR policy:** validates exact `owner/repo` slugs (wildcards `*` rejected at plan time), defaults `allow_pr_approve = false`, defaults `denied_write_repos = ["google/esmeralda"]`, and bounds `max_diff_bytes` (`1024..524288`).

## Opt-In Activation

Live units (`infrastructure/live/{dev,prd}/layer-5-workloads/mcps/github-mcp/terragrunt.hcl`) are excluded by default (`integrations.scion.github_mcp.enabled = false` in `env.yaml`), so zero existing units change until explicitly enabled. See [`docs/src/5-integrations/github-mcp.md`](../../../../docs/src/5-integrations/github-mcp.md) for the full enablement and live-testing runbook.
