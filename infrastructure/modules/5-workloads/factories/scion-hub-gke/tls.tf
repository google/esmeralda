# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# In-cluster TLS (:8443 -> http://127.0.0.1:8080) & Dataplane V2 NetworkPolicy:
#
#   1. Mounts Layer 3's existing internal PKI JSON secret (`esmeralda-scion-hub-tls-<env>`,
#      {"cert_pem": "...", "key_pem": "..."}) directly into tmpfs inside the `tls-proxy`
#      sidecar via GKE's managed Secret Manager CSI add-on (`secrets-store-gke.csi.k8s.io`,
#      `provider: gke`). Zero native Kubernetes Secrets and zero private keys in Terraform state.
#   2. Grants single-secret `roles/secretmanager.secretAccessor` to the Hub KSA's direct
#      Workload Identity Federation principal (complementing Layer 3's GSA grant on
#      `factory_hub_sa_email`).
#   3. Enforces a Dataplane V2 NetworkPolicy on `scion-hub` Pods so:
#        - Port 8443 (`tls-proxy`, which unconditionally strips all `X-Goog-IAP-*` headers and
#          forces `X-Forwarded-Proto: https`) accepts traffic ONLY from `deploy/scion-broker`
#          (in `system_namespace`) and agent Pods (in `runtime_namespace`).
#        - Port 8080 (plaintext Hub listener that verifies `X-Goog-IAP-JWT-Assertion`) accepts
#          traffic ONLY from `local.http_ingress_cidrs` (the Cloud Run IAP proxy's factory subnet
#          and optional webhook Gateway proxy-only CIDRs) — NEVER from cluster Pods.
#        - Port 8444 (`tls-proxy` `/healthz`) accepts NO cross-Pod ingress (kubelet probes bypass
#          NetworkPolicy).

locals {
  tls_secret_parts = local.internal_tls_enabled ? split("/", var.internal_tls_secret_id) : []
  tls_spc_name     = "scion-hub-tls"

  http_ingress_cidrs = distinct(compact(concat(
    length(var.iap_proxy_source_cidrs) > 0 ? var.iap_proxy_source_cidrs : var.trusted_proxies,
    var.webhook_gateway_name != "" ? var.webhook_source_cidrs : [],
  )))
}

resource "google_secret_manager_secret_iam_member" "hub_tls_ksa_accessor" {
  count     = local.internal_tls_enabled ? 1 : 0
  project   = local.tls_secret_parts[1]
  secret_id = local.tls_secret_parts[3]
  role      = "roles/secretmanager.secretAccessor"
  member    = "principal://iam.googleapis.com/projects/${data.google_project.factory.number}/locations/global/workloadIdentityPools/${var.project_id}.svc.id.goog/subject/ns/${var.system_namespace}/sa/${kubernetes_service_account_v1.hub.metadata[0].name}"
}

resource "kubernetes_manifest" "hub_tls_spc" {
  count = local.internal_tls_enabled ? 1 : 0

  manifest = {
    apiVersion = "secrets-store.csi.x-k8s.io/v1"
    kind       = "SecretProviderClass"
    metadata = {
      name      = local.tls_spc_name
      namespace = var.system_namespace
      labels    = local.k8s_labels
    }
    spec = {
      provider = "gke"
      parameters = {
        secrets = yamlencode([
          {
            resourceName = "${var.internal_tls_secret_id}/versions/latest"
            path         = "tls.json"
          },
        ])
      }
    }
  }
}

resource "kubernetes_network_policy_v1" "hub_ingress" {
  count = local.internal_tls_enabled ? 1 : 0

  metadata {
    name      = "scion-hub-ingress"
    namespace = var.system_namespace
    labels    = local.k8s_labels
  }

  spec {
    pod_selector {
      match_labels = local.k8s_selector_labels
    }

    policy_types = ["Ingress"]

    # Internal TLS (:8443): scion-broker (same namespace) and agent Pods (scion-agents) only.
    ingress {
      ports {
        protocol = "TCP"
        port     = tostring(var.hub_tls_port)
      }

      from {
        pod_selector {
          match_labels = {
            app = "scion-broker"
          }
        }
      }

      from {
        namespace_selector {
          match_labels = {
            "esmeralda.dev/scion-agents" = "true"
          }
        }
      }
    }

    # Plaintext Hub HTTP (:8080): Cloud Run IAP proxy (Direct VPC egress / GKE node SNAT on
    # factory subnet) and optional webhook Gateway proxy CIDRs only — NEVER cluster Pods.
    dynamic "ingress" {
      for_each = length(local.http_ingress_cidrs) > 0 ? [1] : []
      content {
        ports {
          protocol = "TCP"
          port     = tostring(var.hub_port)
        }

        dynamic "from" {
          for_each = toset(local.http_ingress_cidrs)
          content {
            ip_block {
              cidr = strcontains(from.value, "/") ? from.value : "${from.value}/32"
            }
          }
        }
      }
    }
  }
}
