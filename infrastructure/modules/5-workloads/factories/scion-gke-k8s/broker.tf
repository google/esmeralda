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

# In-cluster Scion Kubernetes runtime broker (ns scion-system): least-privilege RBAC on
# scion-agents, persistent state PVC, seeded writable settings.yaml, loopback-only broker API
# (127.0.0.1:9800), and outbound HTTPS WebSocket connection to the Hub VM via Cloud Run IAP.

locals {
  broker_server_config = merge(
    {
      broker_name = var.broker_name
      host        = "127.0.0.1"
      port        = 9800
    },
    var.broker_id != "" ? { broker_id = var.broker_id } : {},
    var.hub_endpoint != "" ? { hub_endpoint = var.hub_endpoint } : {},
  )

  broker_gke_runtime = merge(
    {
      type                = "kubernetes"
      namespace           = var.runtime_namespace
      gke                 = true
      priority_class_name = kubernetes_priority_class_v1.agents.metadata[0].name
      node_selector = {
        "scion.dev/pool" = "agents"
      }
      tolerations = [
        {
          key      = "scion.dev/pool"
          operator = "Equal"
          value    = "agents"
          effect   = "NoSchedule"
        }
      ]
    },
    length(local.gsa_to_ksa_mappings) > 0 ? {
      kubernetes_service_account_mappings = local.gsa_to_ksa_mappings
    } : {},
    var.shared_dir_storage_class != "" ? {
      shared_dir_storage_class = var.shared_dir_storage_class
    } : {},
    var.shared_dir_size != "" ? {
      shared_dir_size = var.shared_dir_size
    } : {},
  )

  broker_harness_overrides = merge(
    local.agent_harness_image_by_digest != "" ? {
      "gemini-cli" = {
        image = local.agent_harness_image_by_digest
      }
    } : {},
    local.agent_shell_image_by_digest != "" ? {
      "shell" = {
        image = local.agent_shell_image_by_digest
      }
    } : {},
    # Optional: Scion's built-in `antigravity` harness-config runs Esmeralda's scion-antigravity image
    # (Antigravity CLI in Enterprise LLM Gateway mode behind the localhost llm-gateway proxy).
    local.agent_antigravity_image_by_digest != "" ? {
      "antigravity" = {
        image = local.agent_antigravity_image_by_digest
      }
    } : {},
  )

  broker_profile_gke = merge(
    { runtime = "gke" },
    length(local.broker_harness_overrides) > 0 ? {
      harness_overrides = local.broker_harness_overrides
    } : {},
  )

  # Broker-level telemetry defaults matching scion-hub-vm/converge.sh: agents export to Cloud
  # Logging, Monitoring, and Trace in the factory project with prompts excluded. Billing remains
  # exclusively gateway-emitted (esmeralda.usage in BigQuery).
  broker_telemetry = {
    enabled = true
    cloud = {
      enabled        = true
      provider       = "gcp"
      gcp_project_id = var.project_id
      cloud_logging  = var.broker_cloud_logging
    }
    filter = {
      events = {
        exclude = ["agent.user.prompt"]
      }
    }
  }

  # Explicit agent resource defaults driven from env.yaml quotas (agent_limit_range).
  # Without an explicit CPU request, Scion's built-in limits.cpu: "2" causes Kubernetes
  # to default requests.cpu to "2" (bypassing LimitRange and limiting packing to 1 pod
  # per e2-standard-4 node). Scion strips `resources` from templates
  # (StripTemplateEnvironmentKeys), so defaults must live at the broker/settings tier.
  # Omit `limits.memory` (enforced by LimitRange) and `disk` (Scion turns disk into a
  # hard ephemeral-storage eviction limit).
  broker_default_resources = {
    requests = {
      cpu    = var.agent_limit_range.default_request_cpu
      memory = var.agent_limit_range.default_request_memory
    }
    limits = {
      cpu = var.agent_limit_range.default_limit_cpu
    }
  }

  broker_settings = merge(
    {
      schema_version    = "1"
      active_profile    = "gke"
      default_resources = local.broker_default_resources
      server = {
        broker = local.broker_server_config
      }
      runtimes = {
        gke = local.broker_gke_runtime
      }
      profiles = {
        gke    = local.broker_profile_gke
        local  = local.broker_profile_gke
        remote = local.broker_profile_gke
      }
    },
    var.agent_telemetry ? { telemetry = local.broker_telemetry } : {},
    var.agent_image_registry != "" ? { image_registry = var.agent_image_registry } : {},
  )

  broker_settings_yaml = yamlencode(local.broker_settings)

  # Reconcile Terraform-managed settings.yaml onto the persistent PVC at every Pod start while
  # preserving any runtime-persisted broker_id written by `scion runtime-broker join`.
  seed_settings_script = <<-SH
    set -eu
    dst=/home/scion/.scion/settings.yaml
    src=/etc/scion-config/settings.yaml
    bid=""
    if [ -s "$dst" ]; then
      bid=$(sed -n 's/^[[:space:]]*"\{0,1\}broker_id"\{0,1\}:[[:space:]]*"\{0,1\}\([A-Za-z0-9._-][A-Za-z0-9._-]*\)"\{0,1\}[[:space:]]*$/\1/p' "$dst" | head -n 1)
    fi
    if [ -n "$bid" ] && ! grep -qE '^[[:space:]]*"?broker_id"?:' "$src"; then
      awk -v bid="$bid" '{ print } /^  "broker":$/ || /^  broker:$/ { print "    \"broker_id\": \"" bid "\"" }' "$src" > "$dst.tmp"
    else
      cp "$src" "$dst.tmp"
    fi
    mv "$dst.tmp" "$dst"
  SH

  broker_env_vars = concat(
    [{ name = "HOME", value = "/home/scion" }],
    var.agent_image_registry != "" ? [{ name = "SCION_IMAGE_REGISTRY", value = var.agent_image_registry }] : [],
    var.hub_endpoint != "" ? [{ name = "SCION_SERVER_RUNTIMEBROKER_HUBENDPOINT", value = var.hub_endpoint }] : [],
    local.has_internal_ca ? [{ name = "SSL_CERT_DIR", value = "/etc/ssl/certs:/etc/esmeralda" }] : [],
    var.broker_cloud_logging ? [{ name = "SCION_CLOUD_LOGGING", value = "true" }] : [],
    var.broker_cloud_logging || var.agent_telemetry ? [{ name = "SCION_GCP_PROJECT_ID", value = var.project_id }] : [],
    var.broker_transport_mode != "" ? [{ name = "SCION_TRANSPORT_MODE", value = var.broker_transport_mode }] : [],
    var.broker_transport_audience != "" ? [{ name = "SCION_TRANSPORT_AUDIENCE", value = var.broker_transport_audience }] : [],
  )
}

resource "kubernetes_service_account_v1" "broker" {
  metadata {
    name      = "scion-broker"
    namespace = kubernetes_namespace_v1.system.metadata[0].name
    labels    = local.common_labels
    annotations = {
      "iam.gke.io/gcp-service-account" = var.broker_service_account_email
    }
  }
}

resource "kubernetes_role_v1" "broker" {
  metadata {
    name      = "scion-runtime-broker"
    namespace = kubernetes_namespace_v1.agents.metadata[0].name
    labels    = local.common_labels
  }

  rule {
    api_groups = [""]
    resources  = ["pods"]
    verbs      = ["create", "get", "list", "watch", "delete"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods/exec"]
    verbs      = ["create"]
  }
  rule {
    api_groups = [""]
    resources  = ["pods/log"]
    verbs      = ["get"]
  }
  rule {
    api_groups = [""]
    resources  = ["secrets"]
    verbs      = ["create", "get", "list", "delete"]
  }
  rule {
    api_groups = [""]
    resources  = ["persistentvolumeclaims"]
    verbs      = ["create", "get", "list", "delete"]
  }
  rule {
    api_groups = [""]
    resources  = ["events"]
    verbs      = ["list"]
  }
  rule {
    api_groups = [""]
    resources  = ["serviceaccounts"]
    verbs      = ["get", "list"]
  }
  rule {
    api_groups = ["secrets-store.csi.x-k8s.io"]
    resources  = ["secretproviderclasses"]
    verbs      = ["create", "get", "list", "delete"]
  }
}

resource "kubernetes_role_binding_v1" "broker" {
  metadata {
    name      = "scion-runtime-broker"
    namespace = kubernetes_namespace_v1.agents.metadata[0].name
    labels    = local.common_labels
  }

  role_ref {
    api_group = "rbac.authorization.k8s.io"
    kind      = "Role"
    name      = kubernetes_role_v1.broker.metadata[0].name
  }

  subject {
    kind      = "ServiceAccount"
    name      = kubernetes_service_account_v1.broker.metadata[0].name
    namespace = kubernetes_namespace_v1.system.metadata[0].name
  }
}

resource "kubernetes_config_map_v1" "broker_settings" {
  metadata {
    name      = "scion-broker-settings"
    namespace = kubernetes_namespace_v1.system.metadata[0].name
    labels    = local.common_labels
  }

  data = {
    "settings.yaml" = local.broker_settings_yaml
  }
}

resource "kubernetes_persistent_volume_claim_v1" "broker_state" {
  metadata {
    name      = "scion-broker-state"
    namespace = kubernetes_namespace_v1.system.metadata[0].name
    labels    = local.common_labels
  }

  spec {
    access_modes = ["ReadWriteOnce"]
    resources {
      requests = {
        storage = var.broker_state_pvc_size
      }
    }
  }

  wait_until_bound = false

  lifecycle {
    ignore_changes = [metadata[0].annotations]
  }
}

resource "kubernetes_deployment_v1" "broker" {
  metadata {
    name      = "scion-broker"
    namespace = kubernetes_namespace_v1.system.metadata[0].name
    labels = merge(local.common_labels, {
      app = "scion-broker"
    })
  }

  spec {
    replicas = 1

    # Recreate prevents two broker pods from holding duplicate WebSocket sessions for the same broker_id.
    strategy {
      type = "Recreate"
    }

    selector {
      match_labels = {
        app = "scion-broker"
      }
    }

    template {
      metadata {
        labels = merge(local.common_labels, {
          app = "scion-broker"
        })
        annotations = {
          "esmeralda.dev/settings-sha256" = sha256(local.broker_settings_yaml)
        }
      }

      spec {
        service_account_name = kubernetes_service_account_v1.broker.metadata[0].name

        node_selector = {
          "scion.dev/pool" = "system"
        }

        security_context {
          run_as_non_root = true
          run_as_user     = 1000
          run_as_group    = 1000
          fs_group        = 1000
        }

        # Reconcile Terraform-managed settings.yaml onto the persistent PVC on every Pod start
        # while preserving any runtime-persisted broker_id from `scion runtime-broker join`.
        init_container {
          name              = "seed-settings"
          image             = local.broker_image_by_digest
          image_pull_policy = "IfNotPresent"

          security_context {
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
            seccomp_profile {
              type = "RuntimeDefault"
            }
          }

          command = [
            "/bin/sh",
            "-ec",
            local.seed_settings_script,
          ]

          volume_mount {
            name       = "broker-state"
            mount_path = "/home/scion/.scion"
          }
          volume_mount {
            name       = "settings"
            mount_path = "/etc/scion-config"
            read_only  = true
          }
        }

        container {
          name              = "scion-broker"
          image             = local.broker_image_by_digest
          image_pull_policy = "IfNotPresent"

          security_context {
            allow_privilege_escalation = false
            capabilities {
              drop = ["ALL"]
            }
            seccomp_profile {
              type = "RuntimeDefault"
            }
          }

          args = [
            "runtime-broker",
            "start",
            "--foreground",
            "--port=9800",
          ]

          dynamic "env" {
            for_each = local.broker_env_vars
            content {
              name  = env.value.name
              value = env.value.value
            }
          }

          readiness_probe {
            exec {
              command = ["/bin/bash", "-ec", "exec 3<>/dev/tcp/127.0.0.1/9800"]
            }
            initial_delay_seconds = 5
            period_seconds        = 10
            timeout_seconds       = 5
          }

          liveness_probe {
            exec {
              command = ["/bin/bash", "-ec", "exec 3<>/dev/tcp/127.0.0.1/9800"]
            }
            initial_delay_seconds = 15
            period_seconds        = 20
            timeout_seconds       = 5
          }

          resources {
            requests = {
              cpu    = "250m"
              memory = "512Mi"
            }
            limits = {
              cpu    = "1"
              memory = "1Gi"
            }
          }

          volume_mount {
            name       = "broker-state"
            mount_path = "/home/scion/.scion"
          }

          dynamic "volume_mount" {
            for_each = local.has_internal_ca ? [1] : []
            content {
              name       = "esmeralda-internal-ca"
              mount_path = "/etc/esmeralda"
              read_only  = true
            }
          }

          dynamic "volume_mount" {
            for_each = var.broker_credentials_secret_name != "" ? [1] : []
            content {
              name       = "hub-credentials"
              mount_path = "/home/scion/.scion/hub-credentials/${var.broker_credentials_connection_name}.json"
              sub_path   = "${var.broker_credentials_connection_name}.json"
              read_only  = true
            }
          }
        }

        volume {
          name = "broker-state"
          persistent_volume_claim {
            claim_name = kubernetes_persistent_volume_claim_v1.broker_state.metadata[0].name
          }
        }

        volume {
          name = "settings"
          config_map {
            name = kubernetes_config_map_v1.broker_settings.metadata[0].name
          }
        }

        dynamic "volume" {
          for_each = local.has_internal_ca ? [1] : []
          content {
            name = "esmeralda-internal-ca"
            config_map {
              name = kubernetes_config_map_v1.internal_ca_system[0].metadata[0].name
            }
          }
        }

        dynamic "volume" {
          for_each = var.broker_credentials_secret_name != "" ? [1] : []
          content {
            name = "hub-credentials"
            secret {
              secret_name  = var.broker_credentials_secret_name
              default_mode = "0400"
            }
          }
        }
      }
    }
  }

  depends_on = [
    kubernetes_role_binding_v1.broker,
    kubernetes_config_map_v1.broker_settings,
    kubernetes_config_map_v1.internal_ca_system,
    kubernetes_persistent_volume_claim_v1.broker_state,
  ]
}
