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
# Agent factory per-role identities (gated on enable_agent_factory)
# --------------------------------------------------------------------

output "factory_role_sa_emails" {
  description = "Map of Scion agent factory role name (builder, reviewer, lead, dev-tester) to service account email; empty when enable_agent_factory is false."
  value       = { for role, sa in google_service_account.factory_role_sa : role => sa.email }
}

output "factory_builder_sa_email" {
  description = "Email of the Scion factory builder service account (layer-3-security:factory_builder_sa_email), or null when enable_agent_factory is false."
  value       = try(google_service_account.factory_role_sa["builder"].email, null)
}

output "factory_reviewer_sa_email" {
  description = "Email of the Scion factory reviewer service account (layer-3-security:factory_reviewer_sa_email), or null when enable_agent_factory is false."
  value       = try(google_service_account.factory_role_sa["reviewer"].email, null)
}

output "factory_lead_sa_email" {
  description = "Email of the Scion factory lead service account (layer-3-security:factory_lead_sa_email), or null when enable_agent_factory is false."
  value       = try(google_service_account.factory_role_sa["lead"].email, null)
}

output "factory_dev_tester_sa_email" {
  description = "Email of the Scion factory dev-tester service account (layer-3-security:factory_dev_tester_sa_email), or null when enable_agent_factory is false."
  value       = try(google_service_account.factory_role_sa["dev-tester"].email, null)
}

output "factory_hub_sa_email" {
  description = "Email of the agent factory hub's service account (integrations.scion.hub.service_account_id), or empty when there is none."
  value       = try(google_service_account.factory_hub[0].email, "")
}

output "factory_hub_vm_sa_email" {
  description = "Email the Terraform-managed hub VM runs as (layer 5 factories/scion-hub): the second hub account when integrations.scion.hub.vm.service_account_id differs, otherwise the hub account; empty when there is none."
  value       = try(google_service_account.factory_hub_vm[0].email, try(google_service_account.factory_hub[0].email, ""))
}
