# Layer 5 Factory Module: `scion-gke` (Phase 3A)

Provisions a private **GKE Standard** cluster on Esmeralda's Shared VPC for the Scion Kubernetes runtime broker, dedicated `system` and tainted `agents` node pools, Fleet membership, and per-`(team × agent)` SPIFFE Agent Identity / Workload Identity + Hub IAP IAM wiring.

In-cluster Kubernetes resources (namespaces, quotas, KSAs, internal Root CA ConfigMap, `MutatingAdmissionPolicy`, broker RBAC, PVC, and `Deployment/scion-broker`) are managed declaratively by the companion Terraform module [`../scion-gke-k8s/`](../scion-gke-k8s/README.md) (`layer-5-workloads/factories/scion-gke-k8s`) — no manual `kubectl apply` is required.

> **Scope (Phase 3A):** GKE Standard + FinOps chargeback parity + SPIFFE Agent Identity (I1) with GSA Workload Identity fallback (I2), using standard Shared VPC Cloud NAT egress. Dedicated Secure Web Proxy (SWP), ambient networking, Private CA, and Agent Gateway egress enforcement are deferred to Phase 3C so Phase 3A avoids fixed SWP cost while validating the GKE runtime and SPIFFE attribution.

## What This Module Provisions

1. **Private GKE Standard cluster (`google_container_cluster.scion`)**
   - Attached to Esmeralda's Shared VPC (`network_id` and `factory_subnet_id` from `layer-2-networking`) with explicit secondary IP ranges for Pods and Services.
   - `RAPID` release channel (`min_master_version` configurable, default `1.37.2-gke.1042000` for GKE Agent Identity and GA `MutatingAdmissionPolicy` v1).
   - Dataplane V2 (`ADVANCED_DATAPATH`), Workload Identity Federation (`<project_id>.svc.id.goog`), GKE Fleet membership, Gateway API (`CHANNEL_STANDARD`), Secret Manager CSI, and Shielded Nodes.
   - Private nodes only (`enable_private_nodes = true`, zero external node IPs).

2. **Configurable Shielded COS Node Pools**
   - `system`: hosts `scion-system` (in-cluster Scion runtime broker); bounded by `total_min_node_count`/`total_max_node_count` (default 1–2 `e2-standard-2` in `dev`, regional HA in `prd`).
   - `agents`: dedicated pool isolated by taint `scion.dev/pool=agents:NoSchedule`; scales from 0 (`0–2` `e2-standard-4` in `dev`, configurable in `prd`).
   - Both pools use `GKE_METADATA` (blocking node metadata) and a dedicated least-privilege node Service Account (`sa-scion-gke-nodes-<env>`).
   - No gVisor `RuntimeClass` (incompatible with Phase 3C ambient networking) and no legacy Envoy sidecar.

3. **Per-`(team × agent)` Identity & Hub IAP IAM (`iam.tf`)**
   - Driven directly by the catalog-compiled `factory_identities` map (`<team>/<agent> => { team, agent, owner_team, service_account_id, gsa_email }`).
   - Derives deterministic GKE Agent Identity SPIFFE IDs and `principal://` strings via `infrastructure/modules/_shared/agent_identity_trust_domain`:
     `principal://<trust_domain>/resources/container/projects/<num>/locations/<loc>/clusters/<name>/ns/scion-agents/sa/<fa-id>`
   - Grants `roles/iap.httpsResourceAccessor` on the Hub VM's Cloud Run IAP proxy to `sa-scion-gke-brk-<env>` and optionally registers `ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID` in `google_iap_settings` (`programmatic_clients`).
   - In `"gsa"` / `"both"` modes, also grants scoped `roles/iam.workloadIdentityUser` on each Layer-3 GSA to its matching KSA.

## Applying

```bash
uv run --frozen esmeralda apply layer-5-workloads/factories/scion-gke --env dev
uv run --frozen esmeralda apply layer-5-workloads/factories/scion-gke-k8s --env dev
```

Then join the in-cluster broker against the Hub (`scion hub brokers join-token create scion-gke-broker ...` followed by `kubectl -n scion-system exec -i deploy/scion-broker -- scion runtime-broker join --broker-id <id> --token-file -`).
