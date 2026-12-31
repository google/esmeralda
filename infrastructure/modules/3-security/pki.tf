# infrastructure/modules/3-security/pki.tf
# ====================================================================
# 4. INTERNAL PKI: ROOT CA + ENTRY POINT CERTIFICATE FOR *.<internal_domain>
# --------------------------------------------------------------------
# The Root CA and its private key never leave this layer. Consumers only get public material:
#   - layer 4 governance: Agent Gateway TrustConfig + agent CA bundle (internal_ca_cert_pem)
#   - layer 5 entrypoint: the regional SSL certificate below (entrypoint_ssl_certificate_id),
#                         a leaf for <internal_domain> + *.<internal_domain> signed here
# ====================================================================

resource "tls_private_key" "internal_ca" {
  algorithm = "RSA"
  rsa_bits  = 2048
}

resource "tls_self_signed_cert" "internal_ca" {
  private_key_pem   = tls_private_key.internal_ca.private_key_pem
  is_ca_certificate = true

  subject {
    common_name  = "Esmeralda Internal Root CA"
    organization = "Esmeralda Internal"
  }

  validity_period_hours = 87600 # 10 years

  allowed_uses = [
    "cert_signing",
    "crl_signing",
    "digital_signature",
    "key_encipherment",
  ]
}

# Public CA certificate only (never the key), published for operators and test clients.
resource "google_secret_manager_secret" "internal_ca" {
  secret_id = "esmeralda-internal-root-ca-${var.environment}"
  project   = var.gateway_project_id

  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "internal_ca" {
  secret      = google_secret_manager_secret.internal_ca.id
  secret_data = tls_self_signed_cert.internal_ca.cert_pem
}

# --------------------------------------------------------------------
# Entry point leaf: <internal_domain> + *.<internal_domain>, signed by the Root CA above.
# The wildcard covers every <svc>.<internal_domain>, so adding a service or gateway never
# reissues the certificate. Loaded on the layer-5 entry point HTTPS proxy.
# --------------------------------------------------------------------
resource "tls_private_key" "entrypoint" {
  algorithm = "RSA"
  rsa_bits  = 2048
}

resource "tls_cert_request" "entrypoint" {
  private_key_pem = tls_private_key.entrypoint.private_key_pem

  subject {
    common_name  = "*.${var.internal_domain}"
    organization = "Esmeralda Internal"
  }

  dns_names = [
    var.internal_domain,
    "*.${var.internal_domain}",
  ]
}

resource "tls_locally_signed_cert" "entrypoint" {
  cert_request_pem   = tls_cert_request.entrypoint.cert_request_pem
  ca_private_key_pem = tls_private_key.internal_ca.private_key_pem
  ca_cert_pem        = tls_self_signed_cert.internal_ca.cert_pem

  validity_period_hours = 8760 # 1 year (complies with Chromium <= 398 days check)

  allowed_uses = [
    "key_encipherment",
    "digital_signature",
    "server_auth",
  ]
}

# Leaf + CA chain as a regional SSL certificate in the gateway project, where the entry point
# load balancer runs. name_prefix + create_before_destroy lets a renewal swap it on the proxy
# without downtime.
resource "google_compute_region_ssl_certificate" "entrypoint" {
  name_prefix = "cert-esmeralda-ilb-"
  project     = var.gateway_project_id
  region      = var.region
  private_key = tls_private_key.entrypoint.private_key_pem
  certificate = "${tls_locally_signed_cert.entrypoint.cert_pem}${tls_self_signed_cert.internal_ca.cert_pem}"

  lifecycle {
    create_before_destroy = true
  }
}

# --------------------------------------------------------------------
# Agent factory Hub internal VPC & GKE TLS leaf:
#   - scion-hub.<internal_domain> (Hub VM :8443 internal VPC TLS)
#   - scion-hub.<system_namespace>.svc / .svc.cluster.local (Phase 3B in-cluster GKE Hub :8443)
# --------------------------------------------------------------------
# Signed here so the Root CA private key never leaves Layer 3, and stored in Secret Manager
# (gateway project, alongside the public CA secret) so the leaf private key never passes through
# Terragrunt outputs, Kubernetes Secrets, or GCE instance metadata. The factory Hub service
# account is granted roles/secretmanager.secretAccessor on this single secret (and the Phase 3B
# GKE module adds a single-secret binding for the direct KSA Workload Identity principal).
locals {
  factory_hub_internal_tls_enabled = local.factory_hub_enabled && var.enable_factory_gke
}

resource "tls_private_key" "factory_hub_tls" {
  count     = local.factory_hub_internal_tls_enabled ? 1 : 0
  algorithm = "RSA"
  rsa_bits  = 2048
}

resource "tls_cert_request" "factory_hub_tls" {
  count           = local.factory_hub_internal_tls_enabled ? 1 : 0
  private_key_pem = tls_private_key.factory_hub_tls[0].private_key_pem

  subject {
    common_name  = "scion-hub.${var.internal_domain}"
    organization = "Esmeralda Internal"
  }

  dns_names = [
    "scion-hub.${var.internal_domain}",
    "scion-hub.${var.factory_gke_system_namespace}.svc",
    "scion-hub.${var.factory_gke_system_namespace}.svc.cluster.local",
  ]

  lifecycle {
    create_before_destroy = true
  }
}

resource "tls_locally_signed_cert" "factory_hub_tls" {
  count              = local.factory_hub_internal_tls_enabled ? 1 : 0
  cert_request_pem   = tls_cert_request.factory_hub_tls[0].cert_request_pem
  ca_private_key_pem = tls_private_key.internal_ca.private_key_pem
  ca_cert_pem        = tls_self_signed_cert.internal_ca.cert_pem

  validity_period_hours = 8760 # 1 year

  allowed_uses = [
    "key_encipherment",
    "digital_signature",
    "server_auth",
  ]

  lifecycle {
    create_before_destroy = true
  }
}

resource "google_secret_manager_secret" "factory_hub_tls" {
  count     = local.factory_hub_internal_tls_enabled ? 1 : 0
  secret_id = "esmeralda-scion-hub-tls-${var.environment}"
  project   = var.gateway_project_id

  replication {
    auto {}
  }
}

resource "google_secret_manager_secret_version" "factory_hub_tls" {
  count  = local.factory_hub_internal_tls_enabled ? 1 : 0
  secret = google_secret_manager_secret.factory_hub_tls[0].id
  secret_data = jsonencode({
    cert_pem = "${tls_locally_signed_cert.factory_hub_tls[0].cert_pem}${tls_self_signed_cert.internal_ca.cert_pem}"
    key_pem  = tls_private_key.factory_hub_tls[0].private_key_pem
  })

  lifecycle {
    create_before_destroy = true
  }
}

resource "google_secret_manager_secret_iam_member" "factory_hub_tls_accessor" {
  count     = local.factory_hub_internal_tls_enabled ? 1 : 0
  project   = var.gateway_project_id
  secret_id = google_secret_manager_secret.factory_hub_tls[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.factory_hub[0].email}"
}
