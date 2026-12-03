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

# In-process Kubernetes MutatingAdmissionPolicy (admissionregistration.k8s.io/v1, GA in GKE 1.37)
# for Scion agent Pods in runtime_namespace running as managed fa-* ServiceAccounts:
#   1. In spiffe/both mode: stamps GKE Agent Identity annotations (`iam.gke.io/identity`,
#      `iam.gke.io/spiffe-identity-type: agent-identity`) and sets `ESMERALDA_ID_TOKEN_MODE=agent-identity`.
#   2. When internal_ca_cert_pem is provided: injects the read-only `esmeralda-internal-ca`
#      ConfigMap volume at `/etc/esmeralda`, sets `ESMERALDA_CA_CERT=/etc/esmeralda/internal-ca.pem`,
#      and sets `SSL_CERT_DIR=/etc/ssl/certs:/etc/esmeralda` so Go binaries (`sciontool`) trust both
#      system public roots and Esmeralda's internal Root CA (`scion-hub.<internal_domain>:8443`).
#   3. Preserves the harness image's `/usr/local/bin/entrypoint-wrapper.sh` (localhost `llm-gateway`
#      auth-swap proxy + `sciontool credential-helper`): Scion's Kubernetes runtime overrides the
#      container `command` with its startup gate (`exec sciontool init -- sh -c "$SCION_START_CMD"`),
#      bypassing Docker `ENTRYPOINT`. Wrapping that invocation with a conditional `-x` check restores
#      the exact `Dockerfile` `ENTRYPOINT` on `scion-gemini-cli` while leaving `scion-base` (`shell`)
#      untouched.

locals {
  enable_admission_policy = local.enable_spiffe_identity || local.has_internal_ca

  managed_ksa_match_expr = (
    length(local.managed_ksas) > 0
    ? "has(object.spec.serviceAccountName) && object.spec.serviceAccountName in [${join(", ", [for ksa in local.managed_ksas : format("%q", ksa)])}]"
    : "has(object.spec.serviceAccountName) && object.spec.serviceAccountName.startsWith(\"fa-\")"
  )

  spiffe_annotations_entries = concat(
    [
      "\"iam.gke.io/identity\": \"spiffe://${var.agent_identity_trust_domain}/*\"",
      "\"iam.gke.io/spiffe-identity-type\": \"agent-identity\"",
    ],
    var.enable_pod_certificates ? ["\"iam.gke.io/inject-podcertificates\": \"true\""] : [],
  )

  spiffe_mutation = local.enable_spiffe_identity ? [
    {
      patchType = "ApplyConfiguration"
      applyConfiguration = {
        expression = <<-CEL
          Object{
            metadata: Object.metadata{
              annotations: {
                ${join(",\n                ", local.spiffe_annotations_entries)}
              }
            },
            spec: Object.spec{
              containers: object.spec.containers.map(c, Object.spec.containers{
                name: c.name,
                env: [
                  Object.spec.containers.env{
                    name: "ESMERALDA_ID_TOKEN_MODE",
                    value: "agent-identity"
                  }
                ]
              })
            }
          }
        CEL
      }
    }
  ] : []

  internal_ca_mutation = local.has_internal_ca ? [
    {
      patchType = "ApplyConfiguration"
      applyConfiguration = {
        expression = <<-CEL
          Object{
            spec: Object.spec{
              volumes: [
                Object.spec.volumes{
                  name: "esmeralda-internal-ca",
                  configMap: Object.spec.volumes.configMap{
                    name: "esmeralda-internal-ca"
                  }
                }
              ],
              containers: object.spec.containers.map(c, Object.spec.containers{
                name: c.name,
                volumeMounts: [
                  Object.spec.containers.volumeMounts{
                    name: "esmeralda-internal-ca",
                    mountPath: "/etc/esmeralda",
                    readOnly: true
                  }
                ],
                env: [
                  Object.spec.containers.env{
                    name: "ESMERALDA_CA_CERT",
                    value: "/etc/esmeralda/internal-ca.pem"
                  },
                  Object.spec.containers.env{
                    name: "SSL_CERT_DIR",
                    value: "/etc/ssl/certs:/etc/esmeralda"
                  }
                ]
              })
            }
          }
        CEL
      }
    }
  ] : []

  entrypoint_wrapper_mutation = [
    {
      patchType = "JSONPatch"
      jsonPatch = {
        expression = <<-CEL
          size(object.spec.containers) > 0 &&
          has(object.spec.containers[0].command) &&
          size(object.spec.containers[0].command) == 3 &&
          object.spec.containers[0].command[0] == "sh" &&
          object.spec.containers[0].command[1] == "-c" &&
          !object.spec.containers[0].command[2].contains('/usr/local/bin/entrypoint-wrapper.sh') &&
          object.spec.containers[0].command[2].contains('exec sciontool init -- sh -c "$SCION_START_CMD"')
          ? [
              JSONPatch{
                op: "replace",
                path: "/spec/containers/0/command/2",
                value: object.spec.containers[0].command[2].replace(
                  'exec sciontool init -- sh -c "$SCION_START_CMD"',
                  'if [ -x /usr/local/bin/entrypoint-wrapper.sh ]; then exec sciontool init -- /usr/local/bin/entrypoint-wrapper.sh sh -c "$SCION_START_CMD"; else exec sciontool init -- sh -c "$SCION_START_CMD"; fi'
                )
              }
            ]
          : []
        CEL
      }
    }
  ]

  admission_mutations = concat(
    local.spiffe_mutation,
    local.internal_ca_mutation,
    local.entrypoint_wrapper_mutation,
  )
}

resource "kubernetes_manifest" "spiffe_admission_policy" {
  count = local.enable_admission_policy ? 1 : 0

  manifest = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "MutatingAdmissionPolicy"
    metadata = {
      name   = "${var.runtime_namespace}-spiffe-identity"
      labels = local.common_labels
    }
    spec = {
      matchConstraints = {
        resourceRules = [
          {
            apiGroups   = [""]
            apiVersions = ["v1"]
            operations  = ["CREATE"]
            resources   = ["pods"]
          }
        ]
      }
      failurePolicy      = "Fail"
      reinvocationPolicy = "IfNeeded"
      matchConditions = [
        {
          name       = "managed-factory-ksa"
          expression = local.managed_ksa_match_expr
        }
      ]
      mutations = local.admission_mutations
    }
  }

  field_manager {
    name            = "esmeralda-terraform"
    force_conflicts = true
  }

  depends_on = [
    kubernetes_namespace_v1.agents,
    kubernetes_config_map_v1.internal_ca,
  ]
}

resource "kubernetes_manifest" "spiffe_admission_policy_binding" {
  count = local.enable_admission_policy ? 1 : 0

  manifest = {
    apiVersion = "admissionregistration.k8s.io/v1"
    kind       = "MutatingAdmissionPolicyBinding"
    metadata = {
      name   = "${var.runtime_namespace}-spiffe-identity-binding"
      labels = local.common_labels
    }
    spec = {
      policyName = "${var.runtime_namespace}-spiffe-identity"
      matchResources = {
        namespaceSelector = {
          matchLabels = {
            "esmeralda.dev/scion-agents" = "true"
          }
        }
      }
    }
  }

  field_manager {
    name            = "esmeralda-terraform"
    force_conflicts = true
  }

  depends_on = [kubernetes_manifest.spiffe_admission_policy]
}
