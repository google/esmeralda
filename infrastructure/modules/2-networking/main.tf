# infrastructure/modules/2-networking/main.tf

# Resolve dynamically generated project numbers to avoid manual inputs and automation locks
data "google_project" "mcps" {
  project_id = var.mcps_project_id
}

data "google_project" "ai_coe_agents" {
  project_id = var.ai_coe_agents_project_id
}

data "google_project" "cx_agents" {
  project_id = var.cx_agents_project_id
}

data "google_project" "gateway" {
  project_id = var.gateway_project_id
}

# ====================================================================
# 1. SHARED VPC HOST & SERVICE PROJECTS ATTACHMENTS
# ====================================================================

# Enable Shared VPC host mode on the host project (skipped if BYO)
resource "google_compute_shared_vpc_host_project" "host" {
  count   = var.byo_net_host_project ? 0 : 1
  project = var.net_host_project_id
}

# Attach the MCP Central Tools project as a service project
resource "google_compute_shared_vpc_service_project" "mcps" {
  host_project    = var.net_host_project_id
  service_project = var.mcps_project_id
  depends_on      = [google_compute_shared_vpc_host_project.host]
}

# Attach the Core AI Platform project as a service project
resource "google_compute_shared_vpc_service_project" "ai_coe_agents" {
  host_project    = var.net_host_project_id
  service_project = var.ai_coe_agents_project_id
  depends_on      = [google_compute_shared_vpc_host_project.host]
}

# Attach the CX agents project as a service project
resource "google_compute_shared_vpc_service_project" "cx_agents" {
  host_project    = var.net_host_project_id
  service_project = var.cx_agents_project_id
  depends_on      = [google_compute_shared_vpc_host_project.host]
}

# Attach the Gateway Ingress project conditionally as a service project
resource "google_compute_shared_vpc_service_project" "gateway" {
  count           = var.byo_gateway_project ? 0 : 1
  host_project    = var.net_host_project_id
  service_project = var.gateway_project_id
  depends_on      = [google_compute_shared_vpc_host_project.host]
}

# Attach the Governance project conditionally as a service project
resource "google_compute_shared_vpc_service_project" "governance" {
  count           = var.byo_governance_project ? 0 : 1
  host_project    = var.net_host_project_id
  service_project = var.governance_project_id
  depends_on      = [google_compute_shared_vpc_host_project.host]
}

# ====================================================================
# 2. GREENFIELD SHARED VPC NETWORKING CREATION
# ====================================================================

# Provision Shared VPC (Only if greenfield)
resource "google_compute_network" "shared_vpc" {
  count                   = var.byo_networking ? 0 : 1
  name                    = "vpc-esmeralda-shared-${var.environment}"
  project                 = var.net_host_project_id
  auto_create_subnetworks = false
}

# Core Subnet for Workloads
resource "google_compute_subnetwork" "core" {
  count                    = var.byo_networking ? 0 : 1
  name                     = "sb-esmeralda-core-${var.environment}"
  project                  = var.net_host_project_id
  region                   = var.region
  network                  = google_compute_network.shared_vpc[0].id
  ip_cidr_range            = "10.0.1.0/24"
  private_ip_google_access = true
}

# Proxy-only Subnet for regional load balancing (Internal Load Balancer / entry point)
resource "google_compute_subnetwork" "proxy" {
  count         = var.byo_networking ? 0 : 1
  name          = "sb-esmeralda-proxy-${var.environment}"
  project       = var.net_host_project_id
  region        = var.region
  network       = google_compute_network.shared_vpc[0].id
  ip_cidr_range = "10.9.0.0/24"
  purpose       = "REGIONAL_MANAGED_PROXY"
  role          = "ACTIVE"
}

# PSC Subnet for Private Service Connect Endpoint bindings
resource "google_compute_subnetwork" "psc" {
  count         = var.byo_networking ? 0 : 1
  name          = "sb-esmeralda-psc-${var.environment}"
  project       = var.net_host_project_id
  region        = var.region
  network       = google_compute_network.shared_vpc[0].id
  ip_cidr_range = "10.10.0.0/24"
}

# PSC Interface Subnet for Serverless Agent Incoming Tunnels
resource "google_compute_subnetwork" "psc_interface" {
  count                    = !var.byo_networking && var.enable_psc_interface ? 1 : 0
  name                     = "sb-esmeralda-psc-interface-${var.environment}"
  project                  = var.net_host_project_id
  region                   = var.region
  network                  = google_compute_network.shared_vpc[0].id
  ip_cidr_range            = "10.11.0.0/24"
  private_ip_google_access = true
}

# Private Service Connection (PSA) range for Cloud SQL Peering
resource "google_compute_global_address" "sql_peering" {
  count         = var.byo_networking ? 0 : 1
  name          = "sql-peering-range-${var.environment}"
  project       = var.net_host_project_id
  purpose       = "VPC_PEERING"
  address_type  = "INTERNAL"
  prefix_length = 16
  network       = google_compute_network.shared_vpc[0].id
}

resource "google_service_networking_connection" "sql_connection" {
  count                   = var.byo_networking ? 0 : 1
  network                 = google_compute_network.shared_vpc[0].id
  service                 = "servicenetworking.googleapis.com"
  reserved_peering_ranges = [google_compute_global_address.sql_peering[0].name]
}

# Cloud Router & NAT for Outbound API access
resource "google_compute_router" "router" {
  count   = var.byo_networking ? 0 : 1
  name    = "cr-esmeralda-nat-${var.environment}"
  project = var.net_host_project_id
  region  = var.region
  network = google_compute_network.shared_vpc[0].id
}

resource "google_compute_router_nat" "nat" {
  count                              = var.byo_networking ? 0 : 1
  name                               = "nat-esmeralda-outbound-${var.environment}"
  project                            = var.net_host_project_id
  router                             = google_compute_router.router[0].name
  region                             = var.region
  nat_ip_allocate_option             = "AUTO_ONLY"
  source_subnetwork_ip_ranges_to_nat = "ALL_SUBNETWORKS_ALL_IP_RANGES"
}

# Private Service Connect endpoint for Google APIs (all-apis bundle): a private IP in the Shared
# VPC that fronts *.googleapis.com. The entry point's "hybrid" Agent Runtime backend
# (gateways/direct) points a hybrid NEG at it, so the backend service can have a real timeout
# (a PSC NEG to a Google API is fixed at 30 s to first byte). It changes no DNS for googleapis.com:
# nothing else uses this IP unless told to.
resource "google_compute_global_address" "googleapis_psc" {
  count        = var.enable_googleapis_psc_endpoint && !var.byo_networking ? 1 : 0
  name         = "psc-googleapis-${var.environment}"
  project      = var.net_host_project_id
  address_type = "INTERNAL"
  purpose      = "PRIVATE_SERVICE_CONNECT"
  network      = google_compute_network.shared_vpc[0].id
  address      = var.googleapis_psc_ip
}

# PSC endpoints for Google APIs need a name of 1-20 lowercase letters and digits.
resource "google_compute_global_forwarding_rule" "googleapis_psc" {
  count                 = var.enable_googleapis_psc_endpoint && !var.byo_networking ? 1 : 0
  name                  = "pscgapis${var.environment}"
  project               = var.net_host_project_id
  network               = google_compute_network.shared_vpc[0].id
  ip_address            = google_compute_global_address.googleapis_psc[0].id
  target                = "all-apis"
  load_balancing_scheme = ""
}

# ====================================================================
# 3. PSC INTERFACE & IAP FIREWALL RULES
# ====================================================================

# Ingress Firewall to accept traffic from the PSC Interface Subnet
resource "google_compute_firewall" "psc_interface_allow" {
  count         = var.enable_psc_interface && !var.byo_networking ? 1 : 0
  project       = var.net_host_project_id
  name          = "allow-psc-interface-ingress-${var.environment}"
  network       = google_compute_network.shared_vpc[0].id
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["10.11.0.0/24"]

  allow {
    protocol = "tcp"
    ports    = ["22", "80", "443", "8080", "8888", "3128"]
  }
  allow {
    protocol = "icmp"
  }
}

# Allow IAP secure tunnel to reach private instances on SSH port 22
resource "google_compute_firewall" "allow_iap_ssh" {
  count         = var.byo_networking ? 0 : 1
  project       = var.net_host_project_id
  name          = "allow-iap-ssh-${var.environment}"
  network       = google_compute_network.shared_vpc[0].id
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = ["35.235.240.0/20"]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}


# ====================================================================
# 4. SECURE WEB PROXY (SWP) egres filtering
# ====================================================================

# Deploy SWP at IP 10.0.1.100 (100th IP of Core subnet)
module "secure_web_proxy" {
  count      = var.enable_secure_web_proxy && !var.byo_networking ? 1 : 0
  source     = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/net-swp?ref=v59.2.0"
  project_id = var.net_host_project_id
  region     = var.region
  name       = "gateway-swp-${var.environment}"
  network    = google_compute_network.shared_vpc[0].id
  subnetwork = google_compute_subnetwork.core[0].id

  gateway_config = {
    addresses = ["10.0.1.100"]
  }

  policy_rules = {
    allow-all = {
      priority        = 1000
      session_matcher = "host() != ''"
      basic_profile   = "ALLOW"
    }
  }

  depends_on = [google_compute_subnetwork.proxy]
}

# ====================================================================
# 5. SUBNET-LEVEL SERVICE AGENT IAM NETWORK USER BINDINGS
# ====================================================================

locals {
  target_vpc_id    = var.byo_networking ? var.existing_vpc_id : try(google_compute_network.shared_vpc[0].id, "")
  target_subnet_id = var.byo_networking ? var.existing_subnet_id : try(google_compute_subnetwork.core[0].id, "")

  # Parse subnet name and region from the subnet ID URI
  subnet_parsed_name   = element(split("/", local.target_subnet_id), length(split("/", local.target_subnet_id)) - 1)
  subnet_parsed_region = element(split("/", local.target_subnet_id), length(split("/", local.target_subnet_id)) - 3)

  # Consolidate all Service accounts that need Subnet Network User access
  subnet_network_users = [
    # 1. MCP Central Tools Project Service SAs
    "serviceAccount:${var.mcps_run_service_agent}",

    # 2. Core AI Platform Project Service SAs
    "serviceAccount:${var.ai_coe_agents_run_service_agent}",
    "serviceAccount:${var.ai_coe_agents_vertex_service_agent}",

    # 3. CX agents project service SAs
    "serviceAccount:${var.cx_agents_vertex_service_agent}",

    # 4. Gateway Project Service SAs
    "serviceAccount:${var.gateway_run_service_agent}",

    # 5. Vertex AI Reasoning Engine Service Agents (-re)
    "serviceAccount:${replace(var.ai_coe_agents_vertex_service_agent, "@gcp-sa-aiplatform.iam.gserviceaccount.com", "@gcp-sa-aiplatform-re.iam.gserviceaccount.com")}",
    "serviceAccount:${replace(var.cx_agents_vertex_service_agent, "@gcp-sa-aiplatform.iam.gserviceaccount.com", "@gcp-sa-aiplatform-re.iam.gserviceaccount.com")}"
  ]
}

# Delay to allow newly generated service agent identities from Layer 1 to fully propagate to Google's global IAM servers
resource "time_sleep" "iam_propagation" {
  create_duration = "30s"

  depends_on = [
    data.google_project.mcps,
    data.google_project.ai_coe_agents,
    data.google_project.cx_agents,
    data.google_project.gateway
  ]
}

# Grant compute.networkUser on the Core Workload subnet to all service project robots
resource "google_compute_subnetwork_iam_member" "network_users" {
  for_each   = toset(local.subnet_network_users)
  project    = var.net_host_project_id
  region     = local.subnet_parsed_region
  subnetwork = local.subnet_parsed_name
  role       = "roles/compute.networkUser"
  member     = each.value

  depends_on = [time_sleep.iam_propagation]
}

# Grant compute.networkUser on the PSC Interface subnet to all service project robots
resource "google_compute_subnetwork_iam_member" "psc_interface_users" {
  for_each   = !var.byo_networking && var.enable_psc_interface ? toset(local.subnet_network_users) : toset([])
  project    = var.net_host_project_id
  region     = var.region
  subnetwork = google_compute_subnetwork.psc_interface[0].name
  role       = "roles/compute.networkUser"
  member     = each.value

  depends_on = [time_sleep.iam_propagation]
}

# Grant compute.networkUser on the Host Project to all service project robots for PSC Network Attachment access
resource "google_project_iam_member" "host_network_users" {
  for_each = var.enable_psc_interface ? toset(local.subnet_network_users) : toset([])
  project  = var.net_host_project_id
  role     = "roles/compute.networkUser"
  member   = each.value

  depends_on = [time_sleep.iam_propagation]
}

# Grant compute.networkAdmin on the Host Project to all service project robots for PSC Network Attachment patching
resource "google_project_iam_member" "host_network_admins" {
  for_each = var.enable_psc_interface ? toset(local.subnet_network_users) : toset([])
  project  = var.net_host_project_id
  role     = "roles/compute.networkAdmin"
  member   = each.value

  depends_on = [time_sleep.iam_propagation]
}

# Grant dns.peer on the Host Project to all service project robots for Cloud DNS Peering
resource "google_project_iam_member" "host_dns_peers" {
  for_each = var.enable_psc_interface ? toset(local.subnet_network_users) : toset([])
  project  = var.net_host_project_id
  role     = "roles/dns.peer"
  member   = each.value

  depends_on = [time_sleep.iam_propagation]
}

# ====================================================================
# 6. PRIVATE DNS SERVICE DISCOVERY ZONES
# ====================================================================

# Central Private Zone for inter-agent and MCP communication
resource "google_dns_managed_zone" "private_dns" {
  name        = "esmeralda-private-dns-${var.environment}"
  project     = var.net_host_project_id
  dns_name    = "esmeralda.internal."
  description = "Central Private DNS Zone for Esmeralda micro-agent communications"

  visibility = "private"

  private_visibility_config {
    networks {
      network_url = local.target_vpc_id
    }
  }
}

# ====================================================================
# 7. INTERNAL ENTRY POINT: RESERVED VIP + DNS RECORDS
# --------------------------------------------------------------------
# Every private hostname (<domain> and *.<domain>) resolves to one reserved internal IP.
# The IP lives in the gateway project, on the shared core subnet, and is used by the layer-5
# `entrypoint` unit (URL map, HTTPS proxy, forwarding rule). Keeping the address and the
# records here means the hostnames outlive any gateway: destroying or swapping layer-5
# gateways never changes what *.<domain> resolves to.
# ====================================================================

resource "google_compute_address" "entrypoint" {
  name         = "ilb-esmeralda-vip-${var.environment}"
  project      = var.gateway_project_id
  region       = var.region
  subnetwork   = local.target_subnet_id
  address_type = "INTERNAL"
  address      = var.entrypoint_ip_address
  # Shareable by several internal forwarding rules (e.g. a future HTTP->HTTPS redirect on :80)
  # without replacing the address, which would change the IP every hostname resolves to.
  purpose     = "SHARED_LOADBALANCER_VIP"
  description = "Internal entry point VIP for ${local.entrypoint_domain} and *.${local.entrypoint_domain}"

  depends_on = [google_compute_shared_vpc_service_project.gateway]
}

locals {
  entrypoint_domain = trimsuffix(google_dns_managed_zone.private_dns.dns_name, ".")
}

resource "google_dns_record_set" "entrypoint_apex" {
  project      = var.net_host_project_id
  managed_zone = google_dns_managed_zone.private_dns.name
  name         = google_dns_managed_zone.private_dns.dns_name
  type         = "A"
  ttl          = 300
  rrdatas      = [google_compute_address.entrypoint.address]
}

resource "google_dns_record_set" "entrypoint_wildcard" {
  project      = var.net_host_project_id
  managed_zone = google_dns_managed_zone.private_dns.name
  name         = "*.${google_dns_managed_zone.private_dns.dns_name}"
  type         = "A"
  ttl          = 300
  rrdatas      = [google_compute_address.entrypoint.address]
}

# ====================================================================
# 8. OPTIONAL AGENT FACTORY PROJECT (env.yaml integrations: "scion")
# --------------------------------------------------------------------
# The factory project (layer 1) becomes a Shared VPC service project with a subnet of its own:
# its hub VM and sandboxes resolve *.<domain> through the private zone above and reach the entry
# point (e.g. https://apigee.<domain>/llm) like any other workload. Egress to the internet (image
# builds, git clones) goes through the shared Cloud NAT, which covers every subnet. The hub's own
# installer must not create network resources: this layer owns the subnet and the firewall rules.
# ====================================================================

resource "google_compute_shared_vpc_service_project" "factory" {
  count           = var.enable_agent_factory ? 1 : 0
  host_project    = var.net_host_project_id
  service_project = var.factory_project_id
  depends_on      = [google_compute_shared_vpc_host_project.host]

  lifecycle {
    precondition {
      condition     = var.factory_project_id != ""
      error_message = "enable_agent_factory needs factory_project_id (apply layer 1 with the scion integration enabled first)."
    }
    precondition {
      condition     = var.factory_runtime == "vm"
      error_message = "integrations.scion.runtime = ${var.factory_runtime} is not wired yet; only \"vm\" is. See infrastructure/modules/5-workloads/factories/scion-gke for the GKE path."
    }
  }
}

resource "google_compute_subnetwork" "factory" {
  count                    = var.enable_agent_factory ? 1 : 0
  name                     = "sb-esmeralda-factory-${var.environment}"
  project                  = var.net_host_project_id
  region                   = var.region
  network                  = local.target_vpc_id
  ip_cidr_range            = var.factory_subnet_cidr
  private_ip_google_access = true

  dynamic "secondary_ip_range" {
    for_each = local.factory_gke_secondary_ranges
    content {
      range_name    = secondary_ip_range.value.range_name
      ip_cidr_range = secondary_ip_range.value.ip_cidr_range
    }
  }
}

# The factory's Cloud Run service agent places the hub proxy's Direct VPC egress on the subnet.
resource "google_compute_subnetwork_iam_member" "factory_run_network_user" {
  count      = var.enable_agent_factory ? 1 : 0
  project    = var.net_host_project_id
  region     = var.region
  subnetwork = google_compute_subnetwork.factory[0].name
  role       = "roles/compute.networkUser"
  member     = "serviceAccount:${var.factory_run_service_agent}"

  depends_on = [google_compute_shared_vpc_service_project.factory]
}

# Hub proxy (Cloud Run, Direct VPC egress on the factory subnet) -> hub VM on tcp:8080. SSH to the
# VM through IAP is already allowed network-wide (allow_iap_ssh).
resource "google_compute_firewall" "factory_hub_proxy" {
  count         = var.enable_agent_factory ? 1 : 0
  project       = var.net_host_project_id
  name          = "allow-factory-hub-proxy-${var.environment}"
  network       = local.target_vpc_id
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = [var.factory_subnet_cidr]
  target_tags   = [var.factory_hub_tag]

  allow {
    protocol = "tcp"
    ports    = ["8080"]
  }
}
