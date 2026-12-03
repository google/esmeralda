# infrastructure/modules/5-workloads/factories/scion-hub-vm/outputs.tf

output "instance_name" {
  description = "Name of the hub VM."
  value       = google_compute_instance.hub.name
}

output "zone" {
  description = "Zone of the hub VM."
  value       = google_compute_instance.hub.zone
}

output "internal_ip" {
  description = "Reserved internal IP of the hub VM (the IAP proxy's target)."
  value       = google_compute_address.hub.address
}

output "proxy_service_name" {
  description = "Cloud Run IAP proxy service name."
  value       = google_cloud_run_v2_service.proxy.name
}

output "hub_url" {
  description = "IAP-protected URL of the hub (the proxy's deterministic Cloud Run URL, which the hub derives from its IAP audience)."
  value       = "https://${local.proxy_service}-${data.google_project.factory.number}.${var.region}.run.app"
}

output "internal_hub_url" {
  description = "Internal VPC TLS URL of the hub (:8443, signed by the Esmeralda internal Root CA) for in-cluster GKE brokers and agents, or empty when internal TLS is disabled."
  value       = local.internal_tls_enabled ? "https://${var.internal_tls_hostname}:8443" : ""
}

output "iap_audience" {
  description = "IAP audience the hub verifies (/projects/<number>/locations/<region>/services/<proxy>)."
  value       = local.iap_audience
}

output "harness_image" {
  description = "Harness image digest the VM runs as localhost/scion/<harness_local_image>:latest (empty when none)."
  value       = var.harness_image == "" ? "" : local.image_by_digest["harness"]
}

output "proxy_image" {
  description = "IAP proxy image digest deployed on Cloud Run."
  value       = local.image_by_digest["proxy"]
}

output "factory_admin_sa_email" {
  description = "Zero-GCP-privilege headless admin service account for `esmeralda factory --auth sa` (auto-provisioned as Hub admin via admin_emails)."
  value       = google_service_account.bootstrap_admin.email
}
