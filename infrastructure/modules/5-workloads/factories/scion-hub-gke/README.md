# Scion Hub on GKE (`factories/scion-hub-gke`)

Phase 3B Terraform module running the **Scion Hub** declaratively inside Esmeralda's private GKE Standard cluster (`ns scion-system`), retiring the standalone `scion-hub` VM (`factories/scion-hub`).

## Architecture

- **Standalone Hub Deployment (`ns scion-system`):** Runs the digest-pinned non-root (`uid/gid 1000`) Scion binary (`scion-broker` image by default, which ships the checksum-verified release binary with embedded Web UI and pure-Go SQLite/PostgreSQL drivers) with `server start --foreground --hosted --enable-hub --enable-web --web-port 8080 --host 0.0.0.0 --global`. Because agent Pods are managed by the separate `scion-broker` Deployment (`factories/scion-gke-k8s`), the Hub Pod holds **zero Kubernetes RBAC** on `scion-agents` and disables `automountServiceAccountToken`.
- **Workload Identity:** `ServiceAccount/scion-hub` in `scion-system` is bound via `roles/iam.workloadIdentityUser` to Layer 3's `factory_hub_sa_email` (logging/monitoring/trace writer, read-only logging/monitoring viewer for Hub UI tabs, repository-scoped Artifact Registry reader).
- **In-Cluster Service (`internal_hub_url`):** `Service/scion-hub` (`ClusterIP`, `http://scion-hub.scion-system.svc.cluster.local:8080`) serves both the in-cluster `scion-broker` and GKE agent Pod callbacks (`server.hub.agent_endpoint`), removing the IAP roundtrip and VM nginx `:8443` dependency.
- **IAP Exposure (Zero External Node IPs, Zero Custom DNS):** A static internal IP on the Shared VPC factory subnet backs `Service/scion-hub-ilb` (`LoadBalancer` with `networking.gke.io/load-balancer-type: "Internal"`). Esmeralda's digest-pinned Cloud Run IAP proxy (`iap_enabled = true`, `roles/run.invoker` granted exclusively to the IAP service agent, Direct VPC egress over the factory subnet) fronts the ILB with an automatic `*.run.app` TLS URL, deterministic plan-time IAP audience, and drop-in output parity with `factories/scion-hub` (`hub_url`, `proxy_service_name`, `iap_audience`).
- **Optional Isolated GitHub Webhook Route:** Setting `webhook_gateway_name` attaches a `gateway.networking.k8s.io/v1` `HTTPRoute` matching **only** `POST /api/v1/webhooks/github` (`Exact` path match, verified by Scion Hub's HMAC-SHA256 signature check) without exposing any other Hub route outside IAP.

## Storage Modes (`hub_storage_mode`)

| Mode | Intended Env | Database & Blobs | Rollout Strategy | Secrets |
| :--- | :--- | :--- | :--- | :--- |
| `pvc` *(default)* | `dev` (lean, ~US\$1/mo for 10Gi `pd-balanced`) | SQLite (`/home/scion/.scion/hub.db`) + local workspace storage on `ReadWriteOnce` `standard-rwo` PVC | `Recreate`, `replicas = 1` | Optional `Secret/scion-hub-session` (`SCION_SERVER_SESSION_SECRET`) via `secretKeyRef` |
| `cloudsql` | `prd` (HA) | Cloud SQL for PostgreSQL via digest-pinned Cloud SQL Auth Proxy native sidecar (`--auto-iam-authn`, `--private-ip`, zero DB passwords) + GCS blobs (`hub_gcs_bucket`) + Secret Manager (`gcpsm`) | `RollingUpdate` (`maxUnavailable: 0`) when `replicas > 1` | Required `Secret/scion-hub-session` (`SCION_REQUIRE_STABLE_SIGNING_KEY = "true"`) |

## Lossless `hub.db` Cutover from `scion-hub` VM (`pvc` Mode)

1. Enable `integrations.scion.hub.gke.enabled = true` in `infrastructure/live/<env>/env.yaml` and apply `layer-5-workloads/factories/scion-hub-gke` (coexists cleanly with `scion-hub-iac` using distinct proxy/IP names).
2. Copy the VM's session signing key (`SCION_SERVER_SESSION_SECRET` from `/home/scion/.scion/hub.env`) into Kubernetes `Secret/scion-hub-session` in `ns scion-system` so existing tokens and sessions survive the move:
   ```bash
   kubectl -n scion-system create secret generic scion-hub-session \
     --from-literal=SCION_SERVER_SESSION_SECRET="<value-from-vm-hub-env>"
   ```
3. Quiesce writes by stopping `scion-hub.service` on the VM and taking a consistent online SQLite snapshot (`sqlite3 /home/scion/.scion/hub.db ".backup /tmp/hub-cutover.db"`).
4. Scale `deploy/scion-hub` in `ns scion-system` to `0`, copy `hub-cutover.db` to `/home/scion/.scion/hub.db` on `pvc/scion-hub-state` (owned by `1000:1000`, mode `0600`), and scale `deploy/scion-hub` back to `1`.
5. Verify `/readyz`, IAP browser sign-in (`hub_url`), `esmeralda factory status --env <env>`, and re-register the in-cluster `scion-broker` against `internal_hub_url`.
6. Once verified end-to-end, set `integrations.scion.hub.vm.enabled = false` in `env.yaml` and retire `layer-5-workloads/factories/scion-hub`.
