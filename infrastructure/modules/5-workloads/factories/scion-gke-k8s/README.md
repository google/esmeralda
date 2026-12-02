# Scion GKE Kubernetes Resources (`scion-gke-k8s`)

Declarative Terraform module (`hashicorp/kubernetes`) managing all in-cluster Kubernetes objects for the Phase 3A Scion GKE Standard runtime provisioned by [`scion-gke`](../scion-gke/README.md), eliminating manual `kubectl apply` steps:

- **Namespaces & Guardrails:** `scion-system`, `scion-agents`, `ResourceQuota`, `LimitRange`, and non-preempting `PriorityClass` (`scion-agent-priority`).
- **Per-`(team x agent)` KSAs:** one `ServiceAccount` (`fa-<team>-<agent>-<env>`, `automountServiceAccountToken: false`) per catalog identity in `scion-agents`, supporting `identity_mode = "spiffe" | "gsa" | "both"`.
- **Internal Root CA & SPIFFE Admission Policy (`admissionregistration.k8s.io/v1`):** publishes Esmeralda's internal Root CA to `ConfigMap/esmeralda-internal-ca` and installs a `MutatingAdmissionPolicy` + `MutatingAdmissionPolicyBinding` that stamps `iam.gke.io/identity` + `iam.gke.io/spiffe-identity-type: agent-identity`, sets `ESMERALDA_ID_TOKEN_MODE=agent-identity` and `ESMERALDA_CA_CERT=/etc/esmeralda/internal-ca.pem`, and mounts `/etc/esmeralda` read-only onto every managed `fa-*` Pod.
- **In-Cluster Scion Runtime Broker (`scion-system/deploy/scion-broker`):** least-privilege `Role`/`RoleBinding` on `scion-agents`, persistent `/home/scion/.scion` PVC, `initContainer`-seeded writable `settings.yaml`, loopback-only broker API (`127.0.0.1:9800`), non-root (`1000:1000`), digest-pinned `scion-broker` image, and outbound WebSocket transport to the Hub VM via Cloud Run IAP.

Live units: `infrastructure/live/{dev,prd}/layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl`.
