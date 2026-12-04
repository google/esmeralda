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

"""Offline contract and security guards for Phase 3B Scion Hub on GKE.

Covers:
  - Module `infrastructure/modules/5-workloads/factories/scion-hub-gke`:
    * Non-root securityContext (pod, hub container, Cloud SQL Auth Proxy sidecar), drop ALL,
      RuntimeDefault seccomp, automount_service_account_token = false.
    * Digest pinning for Hub, IAP proxy, and Cloud SQL Auth Proxy images (zero `image = var.*`).
    * Standalone Hub deployment (--enable-hub --enable-web, zero --enable-runtime-broker,
      zero Kubernetes Role/ClusterRole on scion-agents).
    * Storage modes: `pvc` (SQLite on pd-balanced `standard-rwo` PVC, strategy Recreate, replicas=1)
      and `cloudsql` (Cloud SQL Auth Proxy native sidecar with --auto-iam-authn, GCS, GCPSM,
      HA preconditions, zero DB passwords).
    * IAP exposure: static internal IP + GKE Internal LoadBalancer Service + Cloud Run IAP proxy
      (`iap_enabled = true`, IAP service agent sole `roles/run.invoker`, zero `allUsers`), plus
      optional isolated `POST /api/v1/webhooks/github` Exact HTTPRoute.
    * Zero secrets in ConfigMaps, Deployment env literals, or Terraform state (session secret
      bound strictly via `secret_key_ref`).
  - Live units `infrastructure/live/{dev,prd}/layer-5-workloads/factories/scion-hub-gke/terragrunt.hcl`:
    * Dev/prd parity, opt-in `exclude` guard, no hardcoded identities/secrets.
  - `infrastructure/live/{dev,prd}/env.yaml`:
    * Identical `integrations.scion.hub.gke` keys (`enabled = true` in dev, `false` in prd).
"""

from __future__ import annotations

import importlib.util
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
MOD_HUB_GKE = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-hub-gke"
MOD_SECURITY = REPO_ROOT / "infrastructure/modules/3-security"
TLS_PROXY_DIR = REPO_ROOT / "apps/harnesses/scion-hub-tls-proxy"
LIVE = REPO_ROOT / "infrastructure/live"
UNIT = "layer-5-workloads/factories/scion-hub-gke/terragrunt.hcl"
GKE_K8S_UNIT = "layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl"
ENVS = ("dev", "prd")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _tf_blocks(text: str, header_re: str) -> list[tuple[tuple[str, ...], str]]:
    clean = _strip_comments(text)
    found: list[tuple[tuple[str, ...], str]] = []
    for match in re.finditer(header_re + r"\s*\{", clean):
        depth, i = 1, match.end()
        while depth and i < len(clean):
            depth += {"{": 1, "}": -1}.get(clean[i], 0)
            i += 1
        found.append((match.groups(), clean[match.end() : i - 1]))
    return found


def _resources(path: pathlib.Path) -> dict[tuple[str, str], str]:
    text = "\n".join(p.read_text() for p in sorted(path.glob("*.tf"))) if path.is_dir() else path.read_text()
    return {groups: body for groups, body in _tf_blocks(text, r'resource\s+"([^"]+)"\s+"([^"]+)"')}


def _variables(path: pathlib.Path) -> dict[str, str]:
    text = (path / "variables.tf").read_text()
    return {groups[0]: body for groups, body in _tf_blocks(text, r'variable\s+"([^"]+)"')}


def _module_code() -> str:
    return "\n".join(_strip_comments(p.read_text()) for p in sorted(MOD_HUB_GKE.glob("*.tf")))


# ── Module: non-root securityContext, standalone least privilege, digest pins ─


def test_hub_deployment_is_non_root_hardened_and_standalone():
    assert MOD_HUB_GKE.is_dir()
    code = _module_code()
    resources = _resources(MOD_HUB_GKE)

    # Hub runs standalone without an in-process broker, so it must create ZERO agent RBAC.
    for forbidden_rbac in (
        "kubernetes_role_v1",
        "kubernetes_role_binding_v1",
        "kubernetes_cluster_role_v1",
        "kubernetes_cluster_role_binding_v1",
    ):
        assert all(rtype != forbidden_rbac for rtype, _ in resources), forbidden_rbac
    assert "--enable-runtime-broker" not in code

    # KSA Workload Identity binding to Layer 3 factory_hub_sa_email with token automount disabled.
    ksa = resources[("kubernetes_service_account_v1", "hub")]
    assert 'name      = "scion-hub"' in ksa
    assert '"iam.gke.io/gcp-service-account" = var.hub_service_account_email' in ksa
    assert "automount_service_account_token = false" in ksa

    wi = resources[("google_service_account_iam_member", "hub_workload_identity_user")]
    assert 'role               = "roles/iam.workloadIdentityUser"' in wi
    assert ".svc.id.goog[${var.system_namespace}/" in wi

    # Deployment securityContext (pod, hub container, cloud-sql-proxy sidecar) + standalone args.
    dep = resources[("kubernetes_deployment_v1", "hub")]
    assert "automount_service_account_token  = false" in dep or "automount_service_account_token = false" in dep
    assert dep.count("run_as_non_root") >= 3
    assert dep.count("run_as_user") >= 3
    assert dep.count("run_as_group") >= 3
    assert "allow_privilege_escalation = false" in dep
    assert 'drop = ["ALL"]' in dep
    assert 'type = "RuntimeDefault"' in dep
    assert 'node_selector = {\n          "scion.dev/pool" = "system"' in dep
    for flag in ('"--foreground"', '"--hosted"', '"--enable-hub"', '"--enable-web"', '"0.0.0.0"', '"--global"'):
        assert flag in dep, f"hub args missing {flag}"
    assert 'path = "/readyz"' in dep
    assert "startup_probe" in dep and "readiness_probe" in dep and "liveness_probe" in dep
    assert "termination_grace_period_seconds = 45" in dep


def test_hub_images_are_digest_pinned():
    image_tf = _strip_comments((MOD_HUB_GKE / "image.tf").read_text())
    assert 'data "google_artifact_registry_docker_image" "image"' in image_tf
    assert re.search(
        r'cloudsql_proxy_image\s*=\s*"gcr\.io/cloud-sql-connectors/cloud-sql-proxy@sha256:[0-9a-f]{64}"',
        image_tf,
    )

    code = _module_code()
    assert not re.search(r"^\s*image\s*=\s*var\.", code, re.M), "never deploy image = var.*"
    resources = _resources(MOD_HUB_GKE)
    dep = resources[("kubernetes_deployment_v1", "hub")]
    assert 'image             = local.image_by_digest["hub"]' in dep
    assert 'image             = local.image_by_digest["tls_proxy"]' in dep
    assert "image             = local.cloudsql_proxy_image" in dep
    proxy = resources[("google_cloud_run_v2_service", "proxy")]
    assert 'image = local.image_by_digest["proxy"]' in proxy


# ── Module: storage modes (pvc vs cloudsql) & internal ClusterIP wiring ───────


def test_storage_modes_support_lean_pvc_and_cloudsql_iam_ha():
    variables = _variables(MOD_HUB_GKE)
    assert 'contains(["pvc", "cloudsql"], var.hub_storage_mode)' in variables["hub_storage_mode"]
    assert 'default     = "pvc"' in variables["hub_storage_mode"]
    assert 'default     = "standard-rwo"' in variables["hub_pvc_storage_class"]

    resources = _resources(MOD_HUB_GKE)
    pvc = resources[("kubernetes_persistent_volume_claim_v1", "hub_state")]
    assert "count = local.is_cloudsql ? 0 : 1" in pvc
    assert 'access_modes       = ["ReadWriteOnce"]' in pvc
    assert "storage_class_name = var.hub_pvc_storage_class" in pvc
    assert "wait_until_bound = false" in pvc

    dep = resources[("kubernetes_deployment_v1", "hub")]
    assert 'type = local.use_rolling_update ? "RollingUpdate" : "Recreate"' in dep
    assert "local.is_cloudsql || var.hub_replicas == 1" in dep
    assert '!local.is_cloudsql || var.cloudsql_instance_connection_name != ""' in dep
    assert '!local.is_cloudsql || var.hub_gcs_bucket != ""' in dep
    assert '!local.is_cloudsql || var.session_secret_name != ""' in dep
    # Cloud SQL Auth Proxy native sidecar uses IAM auth only (no DB password).
    assert 'restart_policy    = "Always"' in dep
    assert '"--auto-iam-authn"' in dep
    assert '"--private-ip"' in dep
    assert "read_only_root_filesystem  = true" in dep

    main_tf = _strip_comments((MOD_HUB_GKE / "main.tf").read_text())
    assert 'driver = "sqlite"' in main_tf
    assert 'driver             = "postgres"' in main_tf
    assert 'provider = "gcs"' in main_tf
    assert 'backend        = "gcpsm"' in main_tf
    assert 'exclude = ["agent.user.prompt"]' in main_tf
    # PVC mode omits server.hub.hub_id unless explicitly set so migrated /home/scion/.scion/hub-id wins.
    assert 'local.is_cloudsql || var.hub_id != "" ? { hub_id = local.hub_id } : {}' in main_tf

    # Internal ClusterIP Service and server.hub.agent_endpoint wiring (HTTPS :8443 when TLS enabled).
    svc = resources[("kubernetes_service_v1", "hub_internal")]
    assert 'name      = "scion-hub"' in svc
    assert 'type     = "ClusterIP"' in svc
    assert 'name        = "https"' in svc
    assert "port        = var.hub_tls_port" in svc
    assert "for_each = !local.internal_tls_enabled || var.webhook_gateway_name != \"\" ? [1] : []" in svc
    assert "agent_endpoint = local.agent_endpoint" in main_tf
    assert 'https://scion-hub.${var.system_namespace}.svc.cluster.local:${var.hub_tls_port}' in main_tf
    assert 'http://scion-hub.${var.system_namespace}.svc.cluster.local:${var.hub_port}' in main_tf


# ── Module: IAP exposure & isolated GitHub webhook HTTPRoute ──────────────────


def test_iap_exposure_is_private_ilb_plus_cloud_run_iap_and_isolated_webhook_route():
    resources = _resources(MOD_HUB_GKE)

    # Static internal IP on Shared VPC factory subnet + Internal LoadBalancer Service.
    addr = resources[("google_compute_address", "hub_ilb")]
    assert 'address_type = "INTERNAL"' in addr
    assert "subnetwork   = var.subnet_id" in addr
    assert 'purpose      = "GCE_ENDPOINT"' in addr

    ilb = resources[("kubernetes_service_v1", "hub_ilb")]
    assert '"networking.gke.io/load-balancer-type" = "Internal"' in ilb
    assert 'type                    = "LoadBalancer"' in ilb
    assert "load_balancer_ip        = google_compute_address.hub_ilb.address" in ilb

    # Cloud Run IAP proxy: IAP enabled, sole invoker is IAP service agent, Direct VPC egress.
    proxy = resources[("google_cloud_run_v2_service", "proxy")]
    assert "iap_enabled         = true" in proxy
    assert 'egress = "ALL_TRAFFIC"' in proxy
    assert "subnetwork = var.subnet_id" in proxy
    assert 'value = "http://${google_compute_address.hub_ilb.address}:${var.hub_port}"' in proxy

    invoker = resources[("google_cloud_run_v2_service_iam_member", "iap_invoker")]
    assert "google_project_service_identity.iap.email" in invoker
    assert 'role     = "roles/run.invoker"' in invoker

    # Zero public IAM bindings anywhere in the module.
    for public in ("allUsers", "allAuthenticatedUsers"):
        assert all(public not in body for body in resources.values()), f"{public} found in module"

    # Optional isolated GitHub webhook HTTPRoute matches ONLY Exact POST /api/v1/webhooks/github.
    wh = resources[("kubernetes_manifest", "github_webhook_route")]
    assert 'count = var.webhook_gateway_name != "" ? 1 : 0' in wh
    assert 'apiVersion = "gateway.networking.k8s.io/v1"' in wh
    assert 'kind       = "HTTPRoute"' in wh
    assert 'method = "POST"' in wh
    assert 'type  = "Exact"' in wh
    assert 'value = "/api/v1/webhooks/github"' in wh

    outputs = (MOD_HUB_GKE / "outputs.tf").read_text()
    for out_name in (
        "hub_url",
        "internal_hub_url",
        "hub_service_name",
        "hub_proxy_service_name",
        "factory_admin_sa_email",
    ):
        assert f'output "{out_name}"' in outputs, out_name


def test_bootstrap_admin_sa_is_zero_gcp_privilege_and_auto_provisioned_as_hub_admin():
    """Phase 1b (#334) parity: zero-GCP-role headless admin SA for `esmeralda factory --auth sa`."""
    resources = _resources(MOD_HUB_GKE)
    rtypes = {rtype for rtype, _ in resources}
    for forbidden_project_iam in (
        "google_project_iam_member",
        "google_project_iam_binding",
        "google_project_iam_policy",
    ):
        assert forbidden_project_iam not in rtypes, forbidden_project_iam

    admin_sa = resources[("google_service_account", "bootstrap_admin")]
    assert "account_id   = local.admin_sa_id" in admin_sa

    iap_access = resources[("google_iap_web_cloud_run_service_iam_member", "bootstrap_admin_access")]
    assert "cloud_run_service_name = google_cloud_run_v2_service.proxy.name" in iap_access
    assert 'role                   = "roles/iap.httpsResourceAccessor"' in iap_access
    assert '"serviceAccount:${google_service_account.bootstrap_admin.email}"' in iap_access

    # Exact set of SA IAM bindings in the module: WI user, optional transport, and bootstrap_admin only.
    sa_bindings = {name: body for (rtype, name), body in resources.items() if rtype == "google_service_account_iam_member"}
    assert set(sa_bindings) == {
        "hub_workload_identity_user",
        "hub_mint_transport_tokens",
        "bootstrap_admin_token_creators",
        "bootstrap_admin_self_sign",
    }
    creators = sa_bindings["bootstrap_admin_token_creators"]
    assert "for_each           = toset(var.iap_members)" in creators
    assert "service_account_id = google_service_account.bootstrap_admin.name" in creators
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in creators
    assert "member             = each.value" in creators

    self_sign = sa_bindings["bootstrap_admin_self_sign"]
    assert "service_account_id = google_service_account.bootstrap_admin.name" in self_sign
    assert 'role               = "roles/iam.serviceAccountTokenCreator"' in self_sign
    assert '"serviceAccount:${google_service_account.bootstrap_admin.email}"' in self_sign

    # 30-character GCP SA limit guard and auto-provisioning via server.hub.admin_emails.
    main_tf = _strip_comments((MOD_HUB_GKE / "main.tf").read_text())
    assert 'length("${local.instance_name}-admin") <= 30' in main_tf
    assert "google_service_account.bootstrap_admin.email" in main_tf
    assert re.search(
        r"admin_emails\s*=\s*distinct\(concat\([\s\S]*?google_service_account\.bootstrap_admin\.email",
        main_tf,
    )

    outputs = {g[0]: b for g, b in _tf_blocks((MOD_HUB_GKE / "outputs.tf").read_text(), r'output\s+"([^"]+)"')}
    assert "factory_admin_sa_email" in outputs
    assert "google_service_account.bootstrap_admin.email" in outputs["factory_admin_sa_email"]


def test_trusted_proxies_excludes_gke_pods_cidr_and_documents_tls_policy():
    """Never trust GKE Pods CIDR (prevents agent Pods from forging X-Forwarded-Proto: https on :8080)."""
    for env in ENVS:
        code = _strip_comments((LIVE / env / UNIT).read_text())
        assert "pods_cidr" not in code, f"{env}: trusted_proxies must not include gke.pods_cidr"
        assert "local.scion.subnet_cidr" in code
        assert "factory_hub_tls_secret_id" in code
        assert "iap_proxy_source_cidrs" in code

        k8s_code = _strip_comments((LIVE / env / GKE_K8S_UNIT).read_text())
        assert "try(local.scion.hub.gke.enabled, false)" in k8s_code
        assert "!try(local.scion.hub.vm.enabled, false)" not in k8s_code, (
            f"{env}: hub_endpoint must prefer GKE Hub during dual-run even when hub.vm.enabled = true"
        )
        assert ".svc.cluster.local:8443" in k8s_code

    dev_k8s = (LIVE / "dev" / GKE_K8S_UNIT).read_text().replace("/dev/", "/<env>/")
    prd_k8s = (LIVE / "prd" / GKE_K8S_UNIT).read_text().replace("/prd/", "/<env>/")
    assert dev_k8s == prd_k8s, "dev and prd scion-gke-k8s/terragrunt.hcl must stay in parity"

    main_tf = _strip_comments((MOD_HUB_GKE / "main.tf").read_text())
    assert '"127.0.0.1/32"' in main_tf and '"::1/128"' in main_tf
    assert "effective_trusted_proxies" in main_tf
    assert "launch_timeout = var.hub_launch_timeout" in main_tf

    readme = (MOD_HUB_GKE / "README.md").read_text()
    for token in ("transport_not_confidential", "CheckHubTransport", "checkAgentHubEndpoint", ":8443"):
        assert token in readme, f"README.md missing v0.4.0-preview.5 TLS finding {token!r}"

    variables = _variables(MOD_HUB_GKE)
    assert "^https?://" in variables["agent_endpoint_override"]
    assert '"15m"' in variables["hub_launch_timeout"]


def test_in_cluster_tls_sidecar_csi_and_network_policy_isolation():
    """Option A pure-Go :8443 sidecar mounts CSI secret strictly in tls-proxy and isolates :8080."""
    # Layer 3 PKI includes in-cluster Service SANs and create_before_destroy for zero-downtime VM sync.
    pki_resources = _resources(MOD_SECURITY / "pki.tf")
    csr = pki_resources[("tls_cert_request", "factory_hub_tls")]
    assert '"scion-hub.${var.internal_domain}"' in csr
    assert '"scion-hub.${var.factory_gke_system_namespace}.svc"' in csr
    assert '"scion-hub.${var.factory_gke_system_namespace}.svc.cluster.local"' in csr
    assert "create_before_destroy = true" in csr
    assert "create_before_destroy = true" in pki_resources[("tls_locally_signed_cert", "factory_hub_tls")]
    assert "create_before_destroy = true" in pki_resources[("google_secret_manager_secret_version", "factory_hub_tls")]

    # Pure-Go stdlib-only sidecar (zero external dependencies, no go.sum, distroless non-root image).
    go_mod = (TLS_PROXY_DIR / "go.mod").read_text()
    assert "require " not in go_mod and "require(" not in go_mod
    assert not (TLS_PROXY_DIR / "go.sum").exists()
    dockerfile = (TLS_PROXY_DIR / "Dockerfile").read_text()
    assert "gcr.io/distroless/static-debian12:nonroot" in dockerfile
    assert "CGO_ENABLED=0" in dockerfile
    assert "USER 65532:65532" in dockerfile
    pipeline = (REPO_ROOT / ".cloudbuild/scion-hub-tls-proxy.yaml").read_text()
    assert "_IMAGE: 'scion-hub-tls-proxy'" in pipeline

    # Managed GKE Secret Manager CSI add-on (provider: gke, zero native K8s Secret sync).
    resources = _resources(MOD_HUB_GKE)
    spc = resources[("kubernetes_manifest", "hub_tls_spc")]
    assert 'apiVersion = "secrets-store.csi.x-k8s.io/v1"' in spc
    assert 'kind       = "SecretProviderClass"' in spc
    assert 'provider = "gke"' in spc
    assert "secretObjects" not in spc

    ksa_iam = resources[("google_secret_manager_secret_iam_member", "hub_tls_ksa_accessor")]
    assert 'role      = "roles/secretmanager.secretAccessor"' in ksa_iam
    assert "principal://iam.googleapis.com/projects/" in ksa_iam
    assert "/subject/ns/${var.system_namespace}/sa/" in ksa_iam

    # CSI volume is mounted strictly inside tls-proxy (1 mount only, never in scion-hub).
    dep = resources[("kubernetes_deployment_v1", "hub")]
    assert 'driver    = "secrets-store-gke.csi.k8s.io"' in dep
    assert dep.count('name       = "hub-tls"') == 1
    assert 'mount_path = "/var/run/secrets/scion-tls"' in dep
    assert '"-upstream-url=http://127.0.0.1:${var.hub_port}"' in dep
    assert '!local.internal_tls_enabled || var.tls_proxy_image != ""' in dep

    # Dataplane V2 NetworkPolicy isolates :8080 to ip_block (IAP subnet) and :8443 to broker + agents.
    np = resources[("kubernetes_network_policy_v1", "hub_ingress")]
    assert 'policy_types = ["Ingress"]' in np
    assert "port     = tostring(var.hub_tls_port)" in np
    assert 'app = "scion-broker"' in np
    assert '"esmeralda.dev/scion-agents" = "true"' in np
    assert "port     = tostring(var.hub_port)" in np
    assert "ip_block" in np
    assert "tls_proxy_health_port" not in np

    outputs = (MOD_HUB_GKE / "outputs.tf").read_text()
    assert 'output "internal_tls_enabled"' in outputs
    assert 'output "tls_proxy_image"' in outputs


# ── Module: zero secrets in manifests, ConfigMaps, or Terraform state ─────────


def test_zero_secrets_in_manifests_configmaps_or_terraform_state():
    code = _module_code()
    resources = _resources(MOD_HUB_GKE)

    # Never generate passwords/secrets inside Terraform state.
    for forbidden in ("random_password", "random_bytes", "random_string", "db_password"):
        assert forbidden not in code, f"{forbidden} must not appear in scion-hub-gke"

    # Session secret arrives strictly via secretKeyRef, never in ConfigMap or env literal.
    cm = resources[("kubernetes_config_map_v1", "hub_settings")]
    assert "SESSION_SECRET" not in cm
    dep = resources[("kubernetes_deployment_v1", "hub")]
    assert 'name = "SCION_SERVER_SESSION_SECRET"' in dep
    assert "secret_key_ref" in dep
    assert not re.search(r'SCION_SERVER_SESSION_SECRET"\s*,\s*value\s*=', code)
    assert 'default_mode = "0444"' in dep

    # iap_members validation rejects domains, wildcards, and service accounts.
    variables = _variables(MOD_HUB_GKE)
    assert "^(user|group):" in variables["iap_members"]


# ── Live Terragrunt units & env.yaml parity ───────────────────────────────────


def test_live_scion_hub_gke_units_have_dev_prd_parity_and_exclude_guard():
    dev_text = (LIVE / "dev" / UNIT).read_text()
    prd_text = (LIVE / "prd" / UNIT).read_text()
    assert dev_text.splitlines()[1:] == prd_text.splitlines()[1:]

    for env in ENVS:
        code = _strip_comments((LIVE / env / UNIT).read_text())
        assert 'contains(try(local.env_vars.locals.integrations.enabled, []), "scion")' in code
        assert "try(local.gke.enabled, false)" in code
        assert "try(local.hub_gke.enabled, false)" in code
        assert "exclude {" in code and "!local.enabled" in code
        assert 'get_env("ESMERALDA_FACTORY_HUB_MEMBERS", "")' in code
        assert "dependency.security.outputs.factory_hub_sa_email" in code
        assert "dependency.scion_gke_k8s.outputs.system_namespace" in code

        # No hardcoded real emails, projects, or OAuth clients.
        emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", code)
        assert emails == ["hub-mock@mock.iam.gserviceaccount.com"], f"{env}: literal emails {emails}"
        for literal in ("esm-dev-", "esm-prd-", ".apps.googleusercontent.com"):
            assert literal not in code, f"{env}: literal {literal!r}"


def test_env_yaml_hub_gke_schema_parity_and_opt_in_disabled():
    spec = importlib.util.spec_from_file_location(
        "_repo_guards", REPO_ROOT / "tests/guards/test_repo_guards.py"
    )
    assert spec and spec.loader
    repo_guards = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(repo_guards)

    dev = repo_guards.load_env_locals(LIVE / "dev/env.yaml")["integrations"]["scion"]["hub"]["gke"]
    prd = repo_guards.load_env_locals(LIVE / "prd/env.yaml")["integrations"]["scion"]["hub"]["gke"]

    assert set(dev) == set(prd)
    assert dev["enabled"] is True
    assert prd["enabled"] is False
    assert dev["storage_mode"] == "pvc"
    assert dev["replicas"] == 1
    assert prd["storage_mode"] == "cloudsql"
    assert prd["replicas"] == 2
    assert dev["hub_image"] == "scion-broker"
    assert prd["hub_image"] == "scion-broker"
    assert dev["proxy_image"] == "scion-hub-iap-proxy"
    assert prd["proxy_image"] == "scion-hub-iap-proxy"
