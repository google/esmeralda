# Layer 5 Factory Module: `scion-gke` (Phase 3A)

Provisions a private **GKE Standard** cluster on Esmeralda's Shared VPC for the Scion Kubernetes runtime broker, per-`(team × agent)` SPIFFE Agent Identity / Workload Identity bindings, namespace quotas, and declarative Kubernetes manifests for the in-cluster Scion runtime broker.

> **Scope (Phase 3A):** GKE Standard + FinOps chargeback parity + SPIFFE Agent Identity (I1) with GSA Workload Identity fallback (I2), using standard Shared VPC Cloud NAT egress. Dedicated Secure Web Proxy (SWP), ambient networking, Private CA, and Agent Gateway egress enforcement are deferred to Phase 3C so Phase 3A avoids fixed SWP cost while validating the GKE runtime and SPIFFE attribution.

## What This Module Provisions

1. **Private GKE Standard cluster (`google_container_cluster.scion`)**
   - Attached to Esmeralda's Shared VPC (`network_id` and `factory_subnet_id` from `layer-2-networking`) with explicit secondary IP ranges for Pods and Services.
   - `RAPID` release channel (`min_master_version` configurable, default `1.37.2-gke.1042000` for GKE Agent Identity and `MutatingAdmissionPolicy`).
   - Dataplane V2 (`ADVANCED_DATAPATH`), Workload Identity Federation (`<project_id>.svc.id.goog`), GKE Fleet membership, Gateway API (`CHANNEL_STANDARD`), Secret Manager CSI, and Shielded Nodes.
   - Private nodes only (`enable_private_nodes = true`, zero external node IPs).

2. **Configurable Shielded COS Node Pools**
   - `system`: hosts `scion-system` (in-cluster Scion runtime broker); bounded by `total_min_node_count`/`total_max_node_count` (default 1–2 `e2-standard-4`).
   - `agents`: dedicated pool isolated by taint `scion.dev/pool=agents:NoSchedule`; scales from 0 (default 0–2 `e2-standard-4` for lean dev, configurable for prd).
   - Both pools use `GKE_METADATA` (blocking node metadata) and a dedicated least-privilege node Service Account (`sa-scion-gke-nodes-<env>`).
   - No gVisor `RuntimeClass` (incompatible with Phase 3C ambient networking) and no legacy Envoy sidecar.

3. **Per-`(team × agent)` Identity & Chargeback Parity (`iam.tf`)**
   - Driven directly by the catalog-compiled `factory_identities` map (`<team>/<agent> => { team, agent, owner_team, service_account_id, gsa_email }`).
   - Derives deterministic GKE Agent Identity SPIFFE IDs and `principal://` strings via `infrastructure/modules/_shared/agent_identity_trust_domain`:
     `principal://<trust_domain>/resources/container/projects/<num>/locations/<loc>/clusters/<name>/ns/scion-agents/sa/<fa-id>`
   - Controlled by `identity_mode`:
     - `"spiffe"` (I1 target): renders a Kubernetes `MutatingAdmissionPolicy` + `MutatingAdmissionPolicyBinding` (`admissionregistration.k8s.io/v1beta1`) on `ns scion-agents` that injects `iam.gke.io/identity` and `iam.gke.io/spiffe-identity-type: agent-identity` onto Pods running as managed `fa-*` ServiceAccounts.
     - `"gsa"` (I2 fallback): grants scoped `roles/iam.workloadIdentityUser` on each Layer-3 GSA to its matching KSA and annotates the KSA with `iam.gke.io/gcp-service-account`.
     - `"both"`: enables both for side-by-side validation spikes.

4. **Declarative Kubernetes Manifests (`manifests.tf` + `templates/`)**
   - Rendered via `templatefile()` (no extra Terraform Kubernetes provider required) and exported via `rendered_manifests` and `combined_manifest`:
     - `01-namespaces-and-quotas.yaml`: `scion-system`, `scion-agents`, configurable `ResourceQuota` (default `max_pods = 8`), `LimitRange`, and `PriorityClass` (`scion-agent-priority`).
     - `02-agent-service-accounts.yaml`: per-`(team × agent)` `ServiceAccount` objects in `scion-agents` (`automountServiceAccountToken: false`).
     - `03-spiffe-admission-policy.yaml`: CEL `MutatingAdmissionPolicy` + `MutatingAdmissionPolicyBinding` (in `spiffe` / `both` modes).
     - `04-broker-rbac.yaml`: `scion-broker` KSA (bound to `sa-scion-gke-brk-<env>`) + least-privilege namespaced `Role`/`RoleBinding` on `scion-agents` (`pods`, `pods/exec`, `pods/log`, `secrets`, `persistentvolumeclaims`, `events`, `serviceaccounts:list`, `secretproviderclasses`).
     - `05-broker-deployment.yaml`: `ConfigMap` (`settings.yaml` with `active_profile: gke`, `node_selector`, `tolerations`, and `kubernetes_service_account_mappings`), `PersistentVolumeClaim` (`scion-broker-state`), and digest-pinned `Deployment` (`strategy: Recreate`, `scion server start --foreground --hosted --enable-runtime-broker --runtime-broker-port=9800 --host=0.0.0.0`, outbound WebSocket to the existing Hub).

## Applying Manifests After Cluster Creation

```bash
gcloud container clusters get-credentials <cluster_name> --location <cluster_location> --project <factory_project_id>
terraform output -raw combined_manifest | kubectl apply -f -
```

Then register/join the in-cluster broker against the Hub (`scion hub brokers join-token create ...` followed by `kubectl -n scion-system exec -it deploy/scion-broker -- scion runtime-broker join ...`).
