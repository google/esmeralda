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

# Phase 3B: Scion Hub running inside GKE (ns scion-system), retiring the standalone
# scion-hub VM. Runs the digest-pinned non-root Scion binary standalone (--enable-hub
# --enable-web, without an in-process broker so the Hub pod holds zero Kubernetes RBAC
# on scion-agents), backed by either a pd-balanced PVC (SQLite, lean dev default and
# lossless hub.db cutover path) or Cloud SQL for PostgreSQL via IAM Auth Proxy sidecar
# + GCS + Secret Manager (prd HA path).

data "google_project" "factory" {
  project_id = var.project_id
}

locals {
  instance_name = "scion-hub-${var.hub_name}"
  hub_id        = var.hub_id != "" ? var.hub_id : local.instance_name
  proxy_service = "${local.instance_name}-iap-proxy"

  # Account IDs stay within GCP's 30-character limit (same convention as scion-hub-vm).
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

  # Deterministic Cloud Run IAP audience and public HTTPS URL (no two-step bootstrap).
  iap_audience         = "/projects/${data.google_project.factory.number}/locations/${var.region}/services/${local.proxy_service}"
  hub_url              = "https://${local.proxy_service}-${data.google_project.factory.number}.${var.region}.run.app"
  internal_tls_enabled = var.internal_tls_secret_id != ""
  internal_hub_url = (
    local.internal_tls_enabled
    ? "https://scion-hub.${var.system_namespace}.svc.cluster.local:${var.hub_tls_port}"
    : "http://scion-hub.${var.system_namespace}.svc.cluster.local:${var.hub_port}"
  )
  agent_endpoint = var.agent_endpoint_override != "" ? var.agent_endpoint_override : local.internal_hub_url

  # When the in-pod tls-proxy sidecar terminates TLS on :8443 -> 127.0.0.1:8080, Scion's
  # ConfidentialArrival requires loopback addresses to be listed explicitly whenever
  # server.trusted_proxies is non-empty (exact parity with scion-hub-vm).
  effective_trusted_proxies = distinct(concat(
    var.trusted_proxies,
    local.internal_tls_enabled ? ["127.0.0.1/32", "::1/128"] : [],
  ))

  admin_emails = distinct(concat(
    [for m in var.iap_members : trimprefix(m, "user:") if startswith(m, "user:")],
    [google_service_account.bootstrap_admin.email],
  ))

  is_cloudsql        = var.hub_storage_mode == "cloudsql"
  effective_replicas = local.is_cloudsql ? var.hub_replicas : 1
  use_rolling_update = local.is_cloudsql && local.effective_replicas > 1

  # Cloud SQL IAM database auth registers service accounts without the trailing .gserviceaccount.com.
  cloudsql_iam_user = (
    var.cloudsql_db_user != ""
    ? var.cloudsql_db_user
    : trimsuffix(var.hub_service_account_email, ".gserviceaccount.com")
  )
  cloudsql_dsn = "postgres://${replace(local.cloudsql_iam_user, "@", "%40")}@127.0.0.1:${var.cloudsql_proxy_port}/${var.cloudsql_db_name}?sslmode=disable"

  gcp_labels = {
    environment        = var.environment
    "scion-deployment" = var.hub_name
    "managed-by"       = "esmeralda"
  }

  k8s_labels = {
    "app.kubernetes.io/name"      = "scion-hub"
    "app.kubernetes.io/instance"  = local.instance_name
    "app.kubernetes.io/component" = "hub"
    "app.kubernetes.io/part-of"   = "esmeralda-factory"
  }

  k8s_selector_labels = {
    "app.kubernetes.io/name"     = "scion-hub"
    "app.kubernetes.io/instance" = local.instance_name
  }

  # Declarative settings.yaml mounted read-only at /home/scion/.scion/settings.yaml.
  # Never carries passwords or session secrets: Cloud SQL uses IAM auth via the local
  # Auth Proxy sidecar, and SCION_SERVER_SESSION_SECRET arrives via secretKeyRef.
  hub_auth_config = merge(
    {
      mode = "proxy"
      proxy = {
        provider = "iap"
        iap = {
          audience = local.iap_audience
        }
      }
    },
    var.transport_oidc_audience != "" ? {
      transport = {
        mode             = "iap"
        oidc_audience    = var.transport_oidc_audience
        platform_auth_sa = google_service_account.transport[0].email
      }
    } : {},
  )

  hub_database_config = local.is_cloudsql ? {
    driver             = "postgres"
    url                = local.cloudsql_dsn
    max_open_conns     = 25
    max_idle_conns     = 5
    conn_max_lifetime  = "30m"
    conn_max_idle_time = "5m"
    } : {
    driver = "sqlite"
  }

  hub_storage_config = local.is_cloudsql ? {
    provider = "gcs"
    bucket   = var.hub_gcs_bucket
    } : {
    provider   = "local"
    local_path = "/home/scion/.scion/workspace-storage"
  }

  hub_secrets_config = local.is_cloudsql ? {
    backend        = "gcpsm"
    gcp_project_id = var.project_id
    } : {
    backend = "local"
  }

  hub_telemetry_config = var.agent_telemetry ? {
    telemetry = {
      enabled = true
      cloud = {
        enabled        = true
        provider       = "gcp"
        gcp_project_id = var.project_id
        cloud_logging  = true
      }
      filter = {
        events = {
          exclude = ["agent.user.prompt"]
        }
      }
    }
  } : {}

  hub_settings = merge(
    {
      schema_version            = "1"
      default_harness_config    = var.default_harness_config
      default_gcp_identity_mode = var.default_identity_mode
    },
    var.agent_image_registry != "" ? { image_registry = var.agent_image_registry } : {},
    local.hub_telemetry_config,
    {
      server = merge(
        {
          mode = "hosted"
          hub = merge(
            {
              hub_name       = var.hub_name
              public_url     = local.hub_url
              agent_endpoint = local.agent_endpoint
              launch_timeout = var.hub_launch_timeout
            },
            # In pvc mode, omit server.hub.hub_id unless var.hub_id is set so Scion Hub reads
            # /home/scion/.scion/hub-id from the persistent PVC (preserving hub-scoped secrets
            # such as GITHUB_APP_PRIVATE_KEY and workspace-storage paths after VM -> GKE hub.db
            # migration). In cloudsql HA mode (emptyDir home), always set a shared stable hub_id.
            local.is_cloudsql || var.hub_id != "" ? { hub_id = local.hub_id } : {},
            length(local.admin_emails) > 0 ? { admin_emails = local.admin_emails } : {},
          )
          database = local.hub_database_config
          storage  = local.hub_storage_config
          secrets  = local.hub_secrets_config
          auth     = local.hub_auth_config
        },
        length(local.effective_trusted_proxies) > 0 ? { trusted_proxies = local.effective_trusted_proxies } : {},
      )
    },
  )

  hub_settings_yaml = yamlencode(local.hub_settings)

  hub_env_vars = [
    { name = "HOME", value = "/home/scion" },
    { name = "KUBECONFIG", value = "" },
    { name = "SCION_SERVER_BASE_URL", value = local.hub_url },
    { name = "SCION_GCP_PROJECT_ID", value = var.project_id },
    { name = "GOOGLE_CLOUD_PROJECT", value = var.project_id },
    { name = "SCION_REQUIRE_STABLE_SIGNING_KEY", value = local.is_cloudsql ? "true" : "false" },
  ]
}

# ------------------------------------------------------------------------------
# Hub Kubernetes ServiceAccount & GKE Workload Identity Binding
# ------------------------------------------------------------------------------
# The Hub runs standalone (without --enable-runtime-broker) so it requires zero
# Kubernetes RBAC on scion-agents; automount_service_account_token stays false.

resource "kubernetes_service_account_v1" "hub" {
  metadata {
    name      = "scion-hub"
    namespace = var.system_namespace
    labels    = local.k8s_labels
    annotations = {
      "iam.gke.io/gcp-service-account" = var.hub_service_account_email
    }
  }

  automount_service_account_token = false
}

resource "google_service_account_iam_member" "hub_workload_identity_user" {
  service_account_id = "projects/${var.project_id}/serviceAccounts/${var.hub_service_account_email}"
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project_id}.svc.id.goog[${var.system_namespace}/${kubernetes_service_account_v1.hub.metadata[0].name}]"
}

# ------------------------------------------------------------------------------
# Declarative Hub ConfigMap (settings.yaml) & Persistent Volume Claim (pvc mode)
# ------------------------------------------------------------------------------

resource "kubernetes_config_map_v1" "hub_settings" {
  metadata {
    name      = "scion-hub-settings"
    namespace = var.system_namespace
    labels    = local.k8s_labels
  }

  data = {
    "settings.yaml" = local.hub_settings_yaml
  }
}

resource "kubernetes_persistent_volume_claim_v1" "hub_state" {
  count = local.is_cloudsql ? 0 : 1

  metadata {
    name      = "scion-hub-state"
    namespace = var.system_namespace
    labels    = local.k8s_labels
  }

  spec {
    access_modes       = ["ReadWriteOnce"]
    storage_class_name = var.hub_pvc_storage_class

    resources {
      requests = {
        storage = var.hub_pvc_size
      }
    }
  }

  wait_until_bound = false

  lifecycle {
    ignore_changes = [metadata[0].annotations]
  }
}

# ------------------------------------------------------------------------------
# Scion Hub Deployment (ns scion-system)
# ------------------------------------------------------------------------------

resource "kubernetes_deployment_v1" "hub" {
  metadata {
    name      = "scion-hub"
    namespace = var.system_namespace
    labels    = local.k8s_labels
  }

  spec {
    replicas = local.effective_replicas

    strategy {
      type = local.use_rolling_update ? "RollingUpdate" : "Recreate"

      dynamic "rolling_update" {
        for_each = local.use_rolling_update ? [1] : []
        content {
          max_unavailable = "0"
        }
      }
    }

    selector {
      match_labels = local.k8s_selector_labels
    }

    template {
      metadata {
        labels = local.k8s_labels
        annotations = {
          "scion.io/hub-id"   = local.hub_id
          "checksum/settings" = sha256(local.hub_settings_yaml)
        }
      }

      spec {
        service_account_name             = kubernetes_service_account_v1.hub.metadata[0].name
        automount_service_account_token  = false
        termination_grace_period_seconds = 45

        node_selector = {
          "scion.dev/pool" = "system"
        }

        security_context {
          run_as_non_root = true
          run_as_user     = 1000
          run_as_group    = 1000
          fs_group        = local.is_cloudsql ? null : 1000
          seccomp_profile {
            type = "RuntimeDefault"
          }
        }

        # Cloud SQL Auth Proxy native sidecar (GKE 1.29+, cloudsql mode only): starts
        # before the Hub container so AutoMigrate never races the tunnel.
        dynamic "init_container" {
          for_each = local.is_cloudsql ? [1] : []
          content {
            name              = "cloud-sql-proxy"
            image             = local.cloudsql_proxy_image
            image_pull_policy = "IfNotPresent"
            restart_policy    = "Always"

            args = compact([
              "--structured-logs",
              "--port=${var.cloudsql_proxy_port}",
              "--health-check",
              "--http-address=0.0.0.0",
              "--http-port=9801",
              "--auto-iam-authn",
              var.cloudsql_private_ip ? "--private-ip" : "",
              var.cloudsql_instance_connection_name,
            ])

            startup_probe {
              http_get {
                path = "/startup"
                port = "9801"
              }
              period_seconds    = 1
              failure_threshold = 60
              timeout_seconds   = 5
            }

            readiness_probe {
              http_get {
                path = "/readiness"
                port = "9801"
              }
              period_seconds    = 10
              failure_threshold = 3
              timeout_seconds   = 5
            }

            security_context {
              run_as_non_root            = true
              run_as_user                = 1000
              run_as_group               = 1000
              allow_privilege_escalation = false
              read_only_root_filesystem  = true
              capabilities {
                drop = ["ALL"]
              }
            }

            resources {
              requests = {
                cpu    = "50m"
                memory = "128Mi"
              }
              limits = {
                cpu    = "250m"
                memory = "256Mi"
              }
            }
          }
        }

        container {
          name              = "scion-hub"
          image             = local.image_by_digest["hub"]
          image_pull_policy = "IfNotPresent"

          args = [
            "server",
            "start",
            "--foreground",
            "--hosted",
            "--enable-hub",
            "--enable-web",
            "--web-port",
            tostring(var.hub_port),
            "--host",
            "0.0.0.0",
            "--global",
          ]

          security_context {
            run_as_non_root            = true
            run_as_user                = 1000
            run_as_group               = 1000
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
            seccomp_profile {
              type = "RuntimeDefault"
            }
          }

          dynamic "env" {
            for_each = local.hub_env_vars
            content {
              name  = env.value.name
              value = env.value.value
            }
          }

          env {
            name = "POD_NAMESPACE"
            value_from {
              field_ref {
                field_path = "metadata.namespace"
              }
            }
          }

          env {
            name = "POD_NAME"
            value_from {
              field_ref {
                field_path = "metadata.name"
              }
            }
          }

          # Operator-managed session signing secret (never stored in Terraform state or ConfigMaps).
          dynamic "env" {
            for_each = var.session_secret_name != "" ? [1] : []
            content {
              name = "SCION_SERVER_SESSION_SECRET"
              value_from {
                secret_key_ref {
                  name     = var.session_secret_name
                  key      = var.session_secret_key
                  optional = !local.is_cloudsql
                }
              }
            }
          }

          port {
            name           = "http"
            container_port = var.hub_port
            protocol       = "TCP"
          }

          startup_probe {
            http_get {
              path = "/readyz"
              port = "http"
            }
            period_seconds    = 5
            failure_threshold = 60
            timeout_seconds   = 3
          }

          readiness_probe {
            http_get {
              path = "/readyz"
              port = "http"
            }
            period_seconds    = 10
            failure_threshold = 3
            timeout_seconds   = 3
          }

          liveness_probe {
            tcp_socket {
              port = "http"
            }
            period_seconds    = 20
            failure_threshold = 6
            timeout_seconds   = 3
          }

          resources {
            requests = {
              cpu    = var.hub_resources.requests_cpu
              memory = var.hub_resources.requests_memory
            }
            limits = {
              cpu    = var.hub_resources.limits_cpu
              memory = var.hub_resources.limits_memory
            }
          }

          volume_mount {
            name       = "scion-home"
            mount_path = "/home/scion/.scion"
          }

          volume_mount {
            name       = "settings"
            mount_path = "/home/scion/.scion/settings.yaml"
            sub_path   = "settings.yaml"
            read_only  = true
          }
        }

        # Pure-Go internal TLS reverse proxy sidecar (:8443 -> http://127.0.0.1:8080):
        # mounts the Layer-3 PKI JSON secret strictly inside this container (never scion-hub),
        # reloads certs atomically on CSI symlink flips, enforces TLS 1.2+, strips all
        # X-Goog-IAP-* headers, and forces X-Forwarded-Proto: https for Scion ConfidentialArrival.
        dynamic "container" {
          for_each = local.internal_tls_enabled && var.tls_proxy_image != "" ? [1] : []
          content {
            name              = "tls-proxy"
            image             = local.image_by_digest["tls_proxy"]
            image_pull_policy = "IfNotPresent"

            args = [
              "-listen-addr=:${var.hub_tls_port}",
              "-health-addr=:${var.tls_proxy_health_port}",
              "-upstream-url=http://127.0.0.1:${var.hub_port}",
              "-tls-secret-file=/var/run/secrets/scion-tls/tls.json",
            ]

            security_context {
              run_as_non_root            = true
              run_as_user                = 1000
              run_as_group               = 1000
              allow_privilege_escalation = false
              read_only_root_filesystem  = true
              capabilities {
                drop = ["ALL"]
              }
              seccomp_profile {
                type = "RuntimeDefault"
              }
            }

            port {
              name           = "https"
              container_port = var.hub_tls_port
              protocol       = "TCP"
            }

            port {
              name           = "tls-health"
              container_port = var.tls_proxy_health_port
              protocol       = "TCP"
            }

            startup_probe {
              http_get {
                path = "/healthz"
                port = "tls-health"
              }
              period_seconds    = 2
              failure_threshold = 30
              timeout_seconds   = 2
            }

            readiness_probe {
              http_get {
                path = "/healthz"
                port = "tls-health"
              }
              period_seconds    = 10
              failure_threshold = 3
              timeout_seconds   = 2
            }

            liveness_probe {
              http_get {
                path = "/healthz"
                port = "tls-health"
              }
              period_seconds    = 20
              failure_threshold = 6
              timeout_seconds   = 2
            }

            resources {
              requests = {
                cpu    = var.tls_proxy_resources.requests_cpu
                memory = var.tls_proxy_resources.requests_memory
              }
              limits = {
                cpu    = var.tls_proxy_resources.limits_cpu
                memory = var.tls_proxy_resources.limits_memory
              }
            }

            volume_mount {
              name       = "hub-tls"
              mount_path = "/var/run/secrets/scion-tls"
              read_only  = true
            }
          }
        }

        volume {
          name = "scion-home"

          dynamic "persistent_volume_claim" {
            for_each = local.is_cloudsql ? [] : [1]
            content {
              claim_name = kubernetes_persistent_volume_claim_v1.hub_state[0].metadata[0].name
            }
          }

          dynamic "empty_dir" {
            for_each = local.is_cloudsql ? [1] : []
            content {}
          }
        }

        volume {
          name = "settings"
          config_map {
            name         = kubernetes_config_map_v1.hub_settings.metadata[0].name
            default_mode = "0444"
          }
        }

        dynamic "volume" {
          for_each = local.internal_tls_enabled ? [1] : []
          content {
            name = "hub-tls"
            csi {
              driver    = "secrets-store-gke.csi.k8s.io"
              read_only = true
              volume_attributes = {
                secretProviderClass = local.tls_spc_name
              }
            }
          }
        }
      }
    }
  }

  lifecycle {
    precondition {
      condition     = local.is_cloudsql || var.hub_replicas == 1
      error_message = "hub_replicas must be 1 when hub_storage_mode is \"pvc\" (SQLite on ReadWriteOnce PVC is single-writer)."
    }
    precondition {
      condition     = !local.is_cloudsql || var.cloudsql_instance_connection_name != ""
      error_message = "cloudsql_instance_connection_name is required when hub_storage_mode is \"cloudsql\"."
    }
    precondition {
      condition     = !local.is_cloudsql || var.hub_gcs_bucket != ""
      error_message = "hub_gcs_bucket is required when hub_storage_mode is \"cloudsql\" (Scion HA preflight requires GCS blob storage)."
    }
    precondition {
      condition     = !local.is_cloudsql || var.session_secret_name != ""
      error_message = "session_secret_name is required when hub_storage_mode is \"cloudsql\" (Scion HA preflight requires a durable session secret)."
    }
    precondition {
      condition     = !local.internal_tls_enabled || var.tls_proxy_image != ""
      error_message = "tls_proxy_image is required when internal_tls_secret_id is set."
    }
    precondition {
      condition     = !local.internal_tls_enabled || length(local.http_ingress_cidrs) > 0
      error_message = "iap_proxy_source_cidrs (or trusted_proxies) must be non-empty when internal_tls_secret_id is set so the NetworkPolicy allows Cloud Run IAP proxy traffic on hub_port."
    }
    precondition {
      condition     = !local.internal_tls_enabled || (var.hub_tls_port != var.hub_port && var.tls_proxy_health_port != var.hub_port && var.tls_proxy_health_port != var.hub_tls_port)
      error_message = "hub_port, hub_tls_port, and tls_proxy_health_port must be distinct TCP ports."
    }
  }

  depends_on = [
    google_service_account_iam_member.hub_workload_identity_user,
    google_secret_manager_secret_iam_member.hub_tls_ksa_accessor,
    kubernetes_config_map_v1.hub_settings,
    kubernetes_manifest.hub_tls_spc,
  ]
}

# ------------------------------------------------------------------------------
# Internal ClusterIP Service (in-cluster broker and GKE agent Pod callbacks)
# ------------------------------------------------------------------------------

resource "kubernetes_service_v1" "hub_internal" {
  metadata {
    name      = "scion-hub"
    namespace = var.system_namespace
    labels    = local.k8s_labels
  }

  spec {
    type     = "ClusterIP"
    selector = local.k8s_selector_labels

    dynamic "port" {
      for_each = local.internal_tls_enabled ? [1] : []
      content {
        name        = "https"
        port        = var.hub_tls_port
        target_port = "https"
        protocol    = "TCP"
      }
    }

    # Omit plaintext :8080 from the ClusterIP Service when internal TLS is active unless
    # an isolated GitHub webhook Gateway API HTTPRoute targets it (Dataplane V2 NetworkPolicy
    # still blocks all cluster Pods from reaching :8080 directly).
    dynamic "port" {
      for_each = !local.internal_tls_enabled || var.webhook_gateway_name != "" ? [1] : []
      content {
        name        = "http"
        port        = var.hub_port
        target_port = "http"
        protocol    = "TCP"
      }
    }
  }
}
