# infrastructure/modules/5-workloads/factories/scion-hub-vm/main.tf
#
# A Terraform-managed single-node Scion Hub (env.yaml integrations.scion.runtime = "vm"), replacing
# Scion's scripts/single-node-vm/deploy.sh for Esmeralda's factory project:
#   - a Shielded VM with no external IP on the factory subnet (layer 2), tagged for the layer-2
#     tcp:8080 firewall rule, running as the hub service account from layer 3;
#   - a separate persistent data disk for /home/scion (hub.db, workspaces, local secrets), so the VM
#     can be replaced without losing the hub state;
#   - converge.sh as the startup script: Docker, the checksum-verified pinned Scion release, hub.env,
#     settings.yaml (IAP proxy auth, telemetry defaults), the systemd unit, hub env vars and the
#     digest-pinned harness and shell images;
#   - the Cloud Run IAP proxy in front of it (proxy.tf).
# Network resources (subnet, firewall, NAT) belong to layer 2 and IAM on the hub's identity to layer
# 3: this module creates neither.

data "google_project" "factory" {
  project_id = var.project_id
}

locals {
  instance_name = "scion-hub-${var.hub_name}"
  proxy_service = "${local.instance_name}-iap-proxy"
  # Upstream proxy_sa_name(): scion-hub-<name>-proxy, hashed when it exceeds the 30-char limit.
  proxy_sa_id = (
    length("${local.instance_name}-proxy") <= 30
    ? "${local.instance_name}-proxy"
    : "scion-hub-${substr(var.hub_name, 0, 9)}-${substr(sha256(var.hub_name), 0, 4)}-proxy"
  )
  transport_sa_id = (
    length("${local.instance_name}-xport") <= 30
    ? "${local.instance_name}-xport"
    : "scion-hub-${substr(var.hub_name, 0, 9)}-${substr(sha256(var.hub_name), 0, 4)}-xport"
  )
  admin_sa_id = (
    length("${local.instance_name}-admin") <= 30
    ? "${local.instance_name}-admin"
    : "scion-hub-${substr(var.hub_name, 0, 9)}-${substr(sha256(var.hub_name), 0, 4)}-admin"
  )
  # What the hub checks IAP assertions against; the hub also derives its public https base URL
  # (the Cloud Run deterministic URL) from it, so the VM never needs the proxy's URL.
  iap_audience = "/projects/${data.google_project.factory.number}/locations/${var.region}/services/${local.proxy_service}"
  admin_emails = distinct(concat(
    [for m in var.iap_members : trimprefix(m, "user:") if startswith(m, "user:")],
    [google_service_account.bootstrap_admin.email],
  ))

  internal_tls_enabled = var.internal_tls_secret_id != "" && var.internal_tls_hostname != ""
  # When local nginx terminates TLS on :8443 -> 127.0.0.1:8080, Scion's ConfidentialArrival
  # requires loopback addresses to be listed explicitly whenever server.trusted_proxies is non-empty.
  effective_trusted_proxies = distinct(concat(
    var.trusted_proxies,
    local.internal_tls_enabled ? ["127.0.0.1/32", "::1/128"] : [],
  ))

  labels = {
    environment        = var.environment
    "scion-deployment" = var.hub_name
    "managed-by"       = "esmeralda"
  }
}

# Stable internal address: the IAP proxy's TARGET_URL survives a VM replacement.
resource "google_compute_address" "hub" {
  project      = var.project_id
  region       = var.region
  name         = "${local.instance_name}-ip"
  address_type = "INTERNAL"
  subnetwork   = var.subnet_id
  purpose      = "GCE_ENDPOINT"
}

# Explicit A record in the existing Layer-2 private DNS zone so in-cluster GKE brokers and agents
# resolve scion-hub.<internal_domain> directly to the Hub VM's reserved internal IP (:8443 TLS),
# taking RFC 4592 precedence over *.<internal_domain> without affecting entry point hosts.
resource "google_dns_record_set" "hub_internal" {
  count        = local.internal_tls_enabled && var.dns_zone_project_id != "" && var.dns_zone_name != "" ? 1 : 0
  project      = var.dns_zone_project_id
  managed_zone = var.dns_zone_name
  name         = "${trimsuffix(var.internal_tls_hostname, ".")}."
  type         = "A"
  ttl          = 300
  rrdatas      = [google_compute_address.hub.address]
}

resource "google_compute_disk" "data" {
  project = var.project_id
  zone    = var.zone
  name    = "${local.instance_name}-data"
  type    = "pd-balanced"
  size    = var.data_disk_gb
  labels  = local.labels
}

resource "google_compute_instance" "hub" {
  project      = var.project_id
  zone         = var.zone
  name         = local.instance_name
  machine_type = var.machine_type
  tags         = [var.network_tag]
  labels       = local.labels

  allow_stopping_for_update = true
  deletion_protection       = var.deletion_protection

  boot_disk {
    auto_delete = true
    initialize_params {
      # Pinned OS family, as upstream (Docker apt setup written for 22.04).
      image = "ubuntu-os-cloud/ubuntu-2204-lts"
      size  = var.boot_disk_gb
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.data.id
    device_name = "scion-data" # /dev/disk/by-id/google-scion-data, mounted at /home/scion
  }

  network_interface {
    subnetwork = var.subnet_id
    network_ip = google_compute_address.hub.address
    # No access_config: no external IP. Egress (GitHub, npm, Docker apt) goes through the shared NAT.
  }

  service_account {
    email  = var.hub_service_account_email
    scopes = ["https://www.googleapis.com/auth/cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
    startup-script         = file("${path.module}/converge.sh")

    # Inputs of converge.sh (re-read every 10 minutes: changing them needs no VM replacement).
    scion-version           = var.scion_version
    scion-sha256            = var.scion_release_sha256
    hub-name                = var.hub_name
    admin-emails            = join(",", local.admin_emails)
    iap-audience            = local.iap_audience
    factory-project         = var.project_id
    model-project           = var.model_project_id
    model-location          = var.model_location
    update-policy           = "disabled"
    default-identity-mode   = var.default_identity_mode
    default-harness-config  = var.default_harness_config
    harness-image           = var.harness_image == "" ? "" : local.image_by_digest["harness"]
    harness-local-image     = var.harness_local_image
    shell-image             = var.shell_image == "" ? "" : local.image_by_digest["shell"]
    shell-local-image       = var.shell_local_image
    agent-telemetry         = var.agent_telemetry ? "cloud" : "off"
    internal-ca-pem         = var.internal_ca_cert_pem
    public-url              = google_cloud_run_v2_service.proxy.uri
    trusted-proxies         = join(",", local.effective_trusted_proxies)
    transport-oidc-audience = var.transport_oidc_audience
    transport-sa-email      = var.transport_oidc_audience != "" ? google_service_account.transport[0].email : ""
    internal-tls-secret     = local.internal_tls_enabled ? var.internal_tls_secret_id : ""
    internal-tls-hostname   = local.internal_tls_enabled ? var.internal_tls_hostname : ""
  }

  lifecycle {
    # The family resolves to a new image over time; the OS is updated in place, not by replacement.
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }
}
