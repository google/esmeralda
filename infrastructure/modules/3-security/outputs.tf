# ====================================================================
# 6. OUTPUTS SPECIFICATION
# ====================================================================

output "secrets_key_id" {
  description = "The fully qualified crypto key ID for secret payloads CMEK"
  value       = local.resolved_secrets_key_id
}

output "test_vm_sa_email" {
  description = "The email address of the dedicated debugging Test VM service account"
  value       = google_service_account.test_vm_sa.email
}

output "envoy_sa_email" {
  description = "The email address of the Envoy ingress gateway service account"
  value       = google_service_account.envoy_sa.email
}

output "probe_unregistered_sa_email" {
  description = "Unregistered-caller probe identity (in no catalog entry, granted nothing; the test VM mints its tokens for `esmeralda verify`), or null when enable_unregistered_probe is false"
  value       = var.enable_unregistered_probe ? google_service_account.probe_unregistered_sa[0].email : null
}

output "telemetry_dataset_id" {
  description = "The BigQuery dataset ID capturing agentic telemetry and audit logs"
  value       = "esmeralda_telemetry_logs_${var.environment}"
}

output "mcp_invoker_sa_email" {
  description = "The email address of the shared MCP invoker service account"
  value       = google_service_account.mcp_invoker_sa.email
}

# --------------------------------------------------------------------
# Internal PKI (Root CA for *.esmeralda.internal)
# --------------------------------------------------------------------

output "internal_ca_cert_pem" {
  description = "PEM of the internal Root CA. Trusted by the Agent Gateway (TrustConfig) and the agents."
  value       = tls_self_signed_cert.internal_ca.cert_pem
}

output "internal_ca_secret_id" {
  description = "Secret Manager secret (gateway project) publishing the internal Root CA certificate."
  value       = google_secret_manager_secret.internal_ca.id
}

output "entrypoint_ssl_certificate_id" {
  description = "Regional SSL certificate (gateway project) for <internal_domain> + *.<internal_domain>, loaded on the layer-5 entry point."
  value       = google_compute_region_ssl_certificate.entrypoint.id
}

# --------------------------------------------------------------------
# Agent factory per-agent identities (gated on enable_agent_factory)
# --------------------------------------------------------------------

output "factory_agent_emails" {
  description = "Map of agent factory agent name to its legacy per-agent service account email (first-release agents only; empty when enable_agent_factory is false). The iap-egress unit maps each entry to the catalog reference layer-3-security:factory_<agent with underscores>_sa_email."
  value       = { for name, sa in google_service_account.factory_agent : name => sa.email }
}

output "factory_identity_emails" {
  description = "Map of \"<team>/<agent>\" to the email of that team's service account for the agent (catalog factory_identities; empty when enable_agent_factory is false). The iap-egress unit maps each entry to layer-3-security:factory_<team>_<agent>_sa_email (dashes as underscores); the llm-gateway records <agent> as the workload."
  value       = { for key, sa in google_service_account.factory_identity : key => sa.email }
}

output "factory_hub_sa_email" {
  description = "Email of the agent factory hub's service account (integrations.scion.hub.service_account_id), or empty when there is none."
  value       = try(google_service_account.factory_hub[0].email, "")
}

output "factory_hub_vm_sa_email" {
  description = "Email the Terraform-managed hub VM runs as (layer 5 factories/scion-hub): the second hub account when integrations.scion.hub.vm.service_account_id differs, otherwise the hub account; empty when there is none."
  value       = try(google_service_account.factory_hub_vm[0].email, try(google_service_account.factory_hub[0].email, ""))
}
