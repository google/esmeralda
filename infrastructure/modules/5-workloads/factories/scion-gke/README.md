# Layer 5 Factory Module: `scion-gke`

Provisions a private **GKE Autopilot** cluster on Esmeralda's Shared VPC for the Scion GKE runtime broker, along with per-role Workload Identity bindings and reference Pod/sidecar manifests.

## What This Module Provisions

1. **Private GKE Autopilot cluster (`google_container_cluster.scion`)**
   - Attached to Esmeralda's Shared VPC (`network_id` and `subnet_id` from `layer-2-networking`).
   - Private nodes only (`enable_private_nodes = true`, zero external node IPs).
   - Workload Identity explicitly configured (`<project_id>.svc.id.goog`).
   - Shielded GKE Nodes and Dataplane V2 (eBPF `NetworkPolicy` enforcement) enforced by Autopilot defaults.
   - Kubernetes Gateway API (`CHANNEL_STANDARD`) and Secret Manager CSI provider enabled.
   - Optional explicit secondary IP ranges (`pod_secondary_range_name`, `services_secondary_range_name`), private control-plane endpoint (`enable_private_endpoint`), and `master_authorized_networks`.

2. **Per-role Workload Identity IAM bindings (`roles/iam.workloadIdentityUser`)**
   - Defaults to the four Scion factory roles: `builder`, `reviewer`, `lead`, and `dev-tester`.
   - Creates a dedicated GCP Service Account per role (or binds to an `existing_gsa_email` if provided) and grants `roles/iam.workloadIdentityUser` strictly to `serviceAccount:<project_id>.svc.id.goog[<runtime_namespace>/<ksa_name>]` (never a project-wide binding).
   - Grants additive `roles/logging.logWriter` and `roles/monitoring.metricWriter` on module-managed role service accounts.

3. **Reference Kubernetes manifests (`manifests/envoy-mcp-sidecar.yaml`)**
   - Namespace (`scion-agents`) and annotated per-role `ServiceAccount` manifests.
   - `ConfigMap` (`envoy-mcp-sidecar-config`) configuring a loopback Envoy sidecar (`127.0.0.1:15001`) that mints Workload Identity ID tokens via `envoy.filters.http.gcp_authn` and forwards:
     - `/llm` → `https://llm-gateway.<entrypoint-domain>/llm` (Esmeralda `llm-gateway`)
     - `/mcp/` → `https://<entrypoint-domain>/` (Esmeralda governed MCP entry point)
   - Reference coding agent `Pod` using `runtimeClassName: gvisor` (GKE Sandbox) and a native sidecar (`initContainers` with `restartPolicy: Always`) running Envoy.
   - Baseline Dataplane V2 `NetworkPolicy` restricting egress to DNS, the GKE Metadata Server, and Esmeralda's internal entry point IP (`uv run esmeralda status --env <env> --unit layer-2-networking --output entrypoint_address`).

## Connecting to Esmeralda Shared VPC and `llm-gateway`

- **Shared VPC**: Pass `network_id` and `subnet_id` from `layer-2-networking`. Ensure the GKE service project is attached to the Shared VPC host project and that GKE service-agent subnet IAM (`roles/compute.networkUser`, `roles/container.hostServiceAgentUser`) is granted on the host project.
- **`llm-gateway`**: Pass the `role_service_accounts` output emails into the Apigee `llm-gateway` module's `allowed_callers` list so each Scion role's Workload Identity ID token (audience `https://llm-gateway.<entrypoint-domain>`) is verified, quota-enforced, and metered in `esmeralda.usage`.
- **Harness Image**: Build and push `apps/harnesses/scion-gemini-cli/Dockerfile` via `.cloudbuild/scion-gemini-cli.yaml` and deploy Pods by immutable `@sha256:<digest>` reference.
