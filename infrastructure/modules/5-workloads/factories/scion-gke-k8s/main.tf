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

locals {
  enable_spiffe_identity = contains(["spiffe", "both"], var.identity_mode)
  enable_gsa_identity    = contains(["gsa", "both"], var.identity_mode)
  has_internal_ca        = trimspace(var.internal_ca_cert_pem) != ""

  identities = {
    for key, cfg in var.factory_identities : key => {
      team       = cfg.team
      agent      = cfg.agent
      owner_team = cfg.owner_team
      ksa_name   = cfg.service_account_id
      gsa_email  = cfg.gsa_email != "" ? cfg.gsa_email : "${cfg.service_account_id}@${var.project_id}.iam.gserviceaccount.com"
    }
  }

  managed_ksas = sort([for _, id in local.identities : id.ksa_name])

  gsa_to_ksa_mappings = {
    for _, id in local.identities : lower(id.gsa_email) => id.ksa_name
  }

  common_labels = {
    "app.kubernetes.io/part-of" = "esmeralda-factory"
  }
}

# ------------------------------------------------------------------------------
# Namespaces, ResourceQuota, LimitRange, and PriorityClass
# ------------------------------------------------------------------------------

resource "kubernetes_namespace_v1" "system" {
  metadata {
    name = var.system_namespace
    labels = merge(local.common_labels, {
      "esmeralda.dev/scion-system" = "true"
    })
  }
}

resource "kubernetes_namespace_v1" "agents" {
  metadata {
    name = var.runtime_namespace
    labels = merge(local.common_labels, {
      "esmeralda.dev/scion-agents" = "true"
    })
  }
}

resource "kubernetes_resource_quota_v1" "agents" {
  metadata {
    name      = "${var.runtime_namespace}-quota"
    namespace = kubernetes_namespace_v1.agents.metadata[0].name
    labels    = local.common_labels
  }

  spec {
    hard = {
      pods              = tostring(var.agent_quotas.max_pods)
      "requests.cpu"    = var.agent_quotas.requests_cpu
      "requests.memory" = var.agent_quotas.requests_memory
      "limits.cpu"      = var.agent_quotas.limits_cpu
      "limits.memory"   = var.agent_quotas.limits_memory
    }
  }
}

resource "kubernetes_limit_range_v1" "agents" {
  metadata {
    name      = "${var.runtime_namespace}-limits"
    namespace = kubernetes_namespace_v1.agents.metadata[0].name
    labels    = local.common_labels
  }

  spec {
    limit {
      type = "Container"
      default_request = {
        cpu    = var.agent_limit_range.default_request_cpu
        memory = var.agent_limit_range.default_request_memory
      }
      default = {
        cpu    = var.agent_limit_range.default_limit_cpu
        memory = var.agent_limit_range.default_limit_memory
      }
    }
  }
}

resource "kubernetes_priority_class_v1" "agents" {
  metadata {
    name   = "scion-agent-priority"
    labels = local.common_labels
  }

  value             = 1000
  preemption_policy = "Never"
  global_default    = false
  description       = "Priority class for Scion coding agent Pods (above default 0, never preempts)."
}

# ------------------------------------------------------------------------------
# Internal Root CA ConfigMap (mounted into managed fa-* Pods via admission policy)
# ------------------------------------------------------------------------------

resource "kubernetes_config_map_v1" "internal_ca" {
  count = local.has_internal_ca ? 1 : 0

  metadata {
    name      = "esmeralda-internal-ca"
    namespace = kubernetes_namespace_v1.agents.metadata[0].name
    labels    = local.common_labels
  }

  data = {
    "internal-ca.pem" = var.internal_ca_cert_pem
  }
}

resource "kubernetes_config_map_v1" "internal_ca_system" {
  count = local.has_internal_ca ? 1 : 0

  metadata {
    name      = "esmeralda-internal-ca"
    namespace = kubernetes_namespace_v1.system.metadata[0].name
    labels    = local.common_labels
  }

  data = {
    "internal-ca.pem" = var.internal_ca_cert_pem
  }
}

# ------------------------------------------------------------------------------
# Per-(paying team x agent) Kubernetes ServiceAccounts in scion-agents
# ------------------------------------------------------------------------------

resource "kubernetes_service_account_v1" "agents" {
  for_each = local.identities

  metadata {
    name      = each.value.ksa_name
    namespace = kubernetes_namespace_v1.agents.metadata[0].name
    labels = merge(local.common_labels, {
      "esmeralda.dev/billing-team" = each.value.team
      "esmeralda.dev/agent"        = each.value.agent
      "esmeralda.dev/owner-team"   = each.value.owner_team
    })
    annotations = local.enable_gsa_identity ? {
      "iam.gke.io/gcp-service-account" = each.value.gsa_email
    } : {}
  }

  automount_service_account_token = false
}
