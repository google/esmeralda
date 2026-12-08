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

"""Offline contract and security guards for Phase 3A Scion GKE runtime core.

Covers:
  - Layer 1 (1-projects): enable_factory_gke defaults to false and gates GKE/Fleet/STS APIs.
  - Layer 2 (2-networking/factory_gke.tf): enable_factory_gke defaults to false, adds secondary
    ranges + Shared VPC GKE IAM + control-plane firewalls, with zero SWP/Agent Gateway/Private CA.
  - Layer 5 (5-workloads/factories/scion-gke): GKE Standard (Rapid, DPv2, WI, Fleet, private nodes),
    dedicated system + tainted agent pools (GKE_METADATA), per-(team x agent) SPIFFE/GSA identity
    modes, digest-pinned broker image, least-privilege broker RBAC, and valid K8s manifest templates.
"""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
MOD_PROJECTS = REPO_ROOT / "infrastructure/modules/1-projects"
MOD_NETWORKING = REPO_ROOT / "infrastructure/modules/2-networking"
MOD_SCION_GKE = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-gke"
LIVE = REPO_ROOT / "infrastructure/live"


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
    return {groups[0]: body for groups, body in _tf_blocks((path / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}


# ── Layer 1: 1-projects ───────────────────────────────────────────────────────


def test_layer1_factory_gke_apis_are_lean_and_gated():
    variables = _variables(MOD_PROJECTS)
    assert "enable_factory_gke" in variables
    assert re.search(r"\bdefault\s*=\s*false\b", variables["enable_factory_gke"])

    main = _strip_comments((MOD_PROJECTS / "main.tf").read_text())
    apis_match = re.search(r"factory_gke_apis\s*=\s*\[([^\]]*)\]", main, re.S)
    assert apis_match, "factory_gke_apis local missing in 1-projects/main.tf"
    apis = set(re.findall(r'"([^"]+)"', apis_match.group(1)))
    assert apis == {
        "container.googleapis.com",
        "gkehub.googleapis.com",
        "sts.googleapis.com",
    }
    # Phase 3C APIs (mesh, SWP, CAS, Agent Gateway) must not be enabled in Phase 3A.
    for deferred in ("mesh.googleapis.com", "privateca.googleapis.com", "networkservices.googleapis.com"):
        assert deferred not in apis

    resources = _resources(MOD_PROJECTS)
    assert ("google_project_service", "factory_gke") in resources
    assert "var.enable_agent_factory && var.enable_factory_gke ?" in resources[("google_project_service", "factory_gke")]
    assert ("google_project_service_identity", "factory_container") in resources
    assert (
        "var.enable_agent_factory && var.enable_factory_gke ? 1 : 0"
        in resources[("google_project_service_identity", "factory_container")]
    )

    outputs = (MOD_PROJECTS / "outputs.tf").read_text()
    assert 'output "factory_gke_service_agent"' in outputs
    assert 'output "factory_project_number"' in outputs


# ── Layer 2: 2-networking/factory_gke.tf ──────────────────────────────────────


def test_layer2_factory_gke_networking_has_no_swp_and_gates_every_resource():
    variables = _variables(MOD_NETWORKING)
    assert "enable_factory_gke" in variables
    assert re.search(r"\bdefault\s*=\s*false\b", variables["enable_factory_gke"])
    for var_name in ("factory_gke_pods_cidr", "factory_gke_services_cidr", "factory_gke_master_cidr", "factory_gke_node_tag"):
        assert var_name in variables

    gke_tf = MOD_NETWORKING / "factory_gke.tf"
    assert gke_tf.is_file()
    clean = _strip_comments(gke_tf.read_text())
    # Phase 3A must have zero SWP, Private CA, or Agent Gateway resources.
    for forbidden in (
        "google_network_services_gateway",
        "google_network_security_gateway_security_policy",
        "google_privateca_",
        "google_network_security_tls_inspection_policy",
        "net-swp",
    ):
        assert forbidden not in clean, f"Phase 3C resource {forbidden!r} must not appear in Phase 3A factory_gke.tf"

    resources = _resources(gke_tf)
    assert set(resources) == {
        ("google_compute_subnetwork_iam_member", "factory_gke_robot_network_user"),
        ("google_compute_subnetwork_iam_member", "factory_gke_cloudservices_network_user"),
        ("google_project_iam_member", "factory_gke_host_service_agent_user"),
        ("google_compute_firewall", "factory_gke_master_to_nodes"),
        ("google_compute_firewall", "factory_gke_nodes_and_pods_internal"),
        ("google_compute_firewall", "factory_gke_pods_to_hub"),
    }
    for key, body in resources.items():
        assert re.search(r"count\s*=\s*local\.factory_gke_enabled \? 1 : 0", body), f"{key} not gated"

    assert 'role       = "roles/compute.networkUser"' in resources[("google_compute_subnetwork_iam_member", "factory_gke_robot_network_user")]
    assert 'role       = "roles/compute.networkUser"' in resources[("google_compute_subnetwork_iam_member", "factory_gke_cloudservices_network_user")]
    assert 'role    = "roles/container.hostServiceAgentUser"' in resources[("google_project_iam_member", "factory_gke_host_service_agent_user")]
    pods_to_hub = resources[("google_compute_firewall", "factory_gke_pods_to_hub")]
    assert 'ports    = ["8443"]' in pods_to_hub and '"8080"' not in pods_to_hub

    main_tf = _strip_comments((MOD_NETWORKING / "main.tf").read_text())
    assert 'dynamic "secondary_ip_range"' in main_tf
    assert "for_each = local.factory_gke_secondary_ranges" in main_tf

    outputs = (MOD_NETWORKING / "outputs.tf").read_text()
    for out_name in (
        "factory_gke_pods_range_name",
        "factory_gke_services_range_name",
        "factory_gke_master_cidr",
        "factory_gke_node_tag",
    ):
        assert f'output "{out_name}"' in outputs


@pytest.mark.parametrize("unit", ["layer-1-projects/terragrunt.hcl", "layer-2-networking/terragrunt.hcl"])
def test_layer1_and_layer2_live_units_stay_in_sync_between_dev_and_prd(unit: str):
    dev = (LIVE / "dev" / unit).read_text().splitlines()[1:]
    prd = (LIVE / "prd" / unit).read_text().splitlines()[1:]
    assert dev == prd


# ── Layer 5: 5-workloads/factories/scion-gke ──────────────────────────────────


def test_scion_gke_is_standard_rapid_dpv2_fleet_with_no_legacy_artifacts():
    assert not (MOD_SCION_GKE / "manifests/envoy-mcp-sidecar.yaml").exists(), "legacy Envoy/gVisor manifest must be removed"

    all_tf = "\n".join(_strip_comments(p.read_text()) for p in sorted(MOD_SCION_GKE.glob("*.tf")))
    assert "enable_autopilot" not in all_tf, "Phase 3A uses GKE Standard, not Autopilot"
    assert "gvisor" not in all_tf.lower(), "gVisor is incompatible with ambient networking and removed in Phase 3A"
    assert "envoy" not in all_tf.lower(), "legacy Envoy sidecar must not exist in scion-gke"
    assert "factory_roles" not in all_tf, "legacy role-based SAs replaced by catalog factory_identities"

    resources = _resources(MOD_SCION_GKE)
    cluster = resources[("google_container_cluster", "scion")]
    assert 'datapath_provider = "ADVANCED_DATAPATH"' in cluster
    assert 'networking_mode = "VPC_NATIVE"' in cluster
    assert "enable_private_nodes    = true" in cluster
    assert 'workload_pool = "${var.project_id}.svc.id.goog"' in cluster
    assert "fleet {" in cluster
    assert "min_master_version = var.min_master_version" in cluster
    assert "enable_shielded_nodes = true" in cluster

    for pool_name in ("system", "agents"):
        pool = resources[("google_container_node_pool", pool_name)]
        assert 'mode = "GKE_METADATA"' in pool
        assert "enable_secure_boot          = true" in pool
        assert "enable_integrity_monitoring = true" in pool
        assert "total_min_node_count" in pool and "total_max_node_count" in pool
    assert 'key    = "scion.dev/pool"' in resources[("google_container_node_pool", "agents")]
    assert 'effect = "NO_SCHEDULE"' in resources[("google_container_node_pool", "agents")]

    iam_tf = _strip_comments((MOD_SCION_GKE / "iam.tf").read_text())
    assert 'source = "../../../_shared/agent_identity_trust_domain"' in iam_tf
    assert "local.enable_gsa_identity ? local.identities : {}" in iam_tf
    for broad in ("roles/editor", "roles/owner", "serviceAccountAdmin", "serviceAccountTokenCreator"):
        assert broad not in iam_tf

    # Manifest template files were retired in favor of the declarative scion-gke-k8s Terraform module.
    assert not (MOD_SCION_GKE / "manifests.tf").exists()
    assert not (MOD_SCION_GKE / "templates").exists()


def test_scion_gke_k8s_module_manages_quotas_spiffe_ca_and_broker_declaratively():
    mod_k8s = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-gke-k8s"
    assert mod_k8s.is_dir()

    # Broker and agent harness images resolve tags to digests (image.tf) and never assign image = var.*.
    image_tf = _strip_comments((mod_k8s / "image.tf").read_text())
    assert 'data "google_artifact_registry_docker_image" "broker"' in image_tf
    assert 'data "google_artifact_registry_docker_image" "agent_harness"' in image_tf
    assert 'data "google_artifact_registry_docker_image" "agent_shell"' in image_tf

    # Optional shared_dir_storage_class defaults to empty so GKE never auto-provisions Filestore.
    k8s_vars = _variables(mod_k8s)
    for var_name in ("agent_harness_image", "agent_shell_image", "shared_dir_storage_class", "shared_dir_size"):
        assert var_name in k8s_vars
        assert re.search(r'\bdefault\s*=\s*""', k8s_vars[var_name])

    # Core namespaces, quotas, limit range, priority class, internal CA, and per-(team x agent) KSAs.
    main_tf = _strip_comments((mod_k8s / "main.tf").read_text())
    for required in (
        'resource "kubernetes_namespace_v1" "system"',
        'resource "kubernetes_namespace_v1" "agents"',
        'resource "kubernetes_resource_quota_v1" "agents"',
        'resource "kubernetes_limit_range_v1" "agents"',
        'resource "kubernetes_priority_class_v1" "agents"',
        'resource "kubernetes_config_map_v1" "internal_ca"',
        'resource "kubernetes_config_map_v1" "internal_ca_system"',
        'resource "kubernetes_service_account_v1" "agents"',
        "automount_service_account_token = false",
        '"esmeralda.dev/scion-agents" = "true"',
        '"iam.gke.io/gcp-service-account"',
    ):
        assert required in main_tf, f"scion-gke-k8s/main.tf missing {required!r}"

    # GA MutatingAdmissionPolicy (v1) injects SPIFFE identity + ESMERALDA_ID_TOKEN_MODE + internal CA.
    admission_tf = _strip_comments((mod_k8s / "admission.tf").read_text())
    for required in (
        'apiVersion = "admissionregistration.k8s.io/v1"',
        'kind       = "MutatingAdmissionPolicy"',
        'kind       = "MutatingAdmissionPolicyBinding"',
        "iam.gke.io/identity",
        "iam.gke.io/spiffe-identity-type",
        "agent-identity",
        "ESMERALDA_ID_TOKEN_MODE",
        "esmeralda-internal-ca",
        "ESMERALDA_CA_CERT",
        "SSL_CERT_DIR",
        "/etc/ssl/certs:/etc/esmeralda",
        "/usr/local/bin/entrypoint-wrapper.sh",
        'failurePolicy      = "Fail"',
    ):
        assert required in admission_tf, f"scion-gke-k8s/admission.tf missing {required!r}"

    # Least-privilege namespaced broker RBAC + non-root loopback broker Deployment.
    broker_tf = _strip_comments((mod_k8s / "broker.tf").read_text())
    assert "ClusterRole" not in broker_tf
    for required in (
        'resource "kubernetes_role_v1" "broker"',
        'resource "kubernetes_role_binding_v1" "broker"',
        'resource "kubernetes_config_map_v1" "broker_settings"',
        'resource "kubernetes_persistent_volume_claim_v1" "broker_state"',
        'resource "kubernetes_deployment_v1" "broker"',
        'host        = "127.0.0.1"',
        'type = "Recreate"',
        "run_as_non_root = true",
        "run_as_user     = 1000",
        "image             = local.broker_image_by_digest",
        '"runtime-broker"',
        "SCION_IMAGE_REGISTRY",
        "SCION_SERVER_RUNTIMEBROKER_HUBENDPOINT",
        "SSL_CERT_DIR",
        "/etc/ssl/certs:/etc/esmeralda",
        "esmeralda-internal-ca",
        "SCION_TRANSPORT_MODE",
        "SCION_TRANSPORT_AUDIENCE",
        "kubernetes_service_account_mappings",
        "shared_dir_storage_class",
        "harness_overrides",
        "agent_harness_image_by_digest",
        "agent_shell_image_by_digest",
        "broker_default_resources",
        "default_resources = local.broker_default_resources",
        "var.agent_limit_range.default_request_cpu",
        "var.agent_limit_range.default_request_memory",
        "var.agent_limit_range.default_limit_cpu",
        "esmeralda.dev/settings-sha256",
        "seed_settings_script",
        'verbs      = ["get", "list"]',
        "wait_until_bound = false",
    ):
        assert required in broker_tf, f"scion-gke-k8s/broker.tf missing {required!r}"
    # Omit disk (hard ephemeral eviction limit) and limits.memory (managed by LimitRange)
    # inside broker_default_resources so pods match Scion's K8s conventions.
    res_match = re.search(r"broker_default_resources\s*=\s*\{(.*?)\n  \}", broker_tf, re.DOTALL)
    assert res_match, "scion-gke-k8s/broker.tf missing broker_default_resources block"
    res_block = res_match.group(1)
    assert "disk" not in res_block, "broker_default_resources must omit disk"
    assert "default_limit_memory" not in res_block, "broker_default_resources must omit limits.memory"


# ── Broker image + Cloud Build pipeline ───────────────────────────────────────


def test_scion_broker_dockerfile_and_cloudbuild_pin_release_and_run_non_root():
    dockerfile = (REPO_ROOT / "apps/harnesses/scion-broker/Dockerfile").read_text()
    pipeline = (REPO_ROOT / ".cloudbuild/scion-broker.yaml").read_text()
    dev_env = _strip_comments((LIVE / "dev/env.yaml").read_text())

    version = re.search(r'scion_version\s*=\s*"([^"]+)"', dev_env).group(1)
    sha256 = re.search(r'scion_sha256\s*=\s*"([0-9a-f]{64})"', dev_env).group(1)

    assert f"ARG SCION_VERSION={version}" in dockerfile
    assert f"ARG SCION_SHA256={sha256}" in dockerfile
    assert "SHA256SUMS" in dockerfile and "sha256sum -c -" in dockerfile
    assert "USER 1000:1000" in dockerfile
    assert 'ENTRYPOINT ["/usr/local/bin/scion"]' in dockerfile
    for secret_key in ("GH_TOKEN", "GITHUB_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "PASSWORD", "SECRET"):
        assert not re.search(rf"^(ENV|ARG)\b.*{secret_key}", dockerfile, re.M), secret_key

    assert f"_SCION_VERSION: '{version}'" in pipeline
    assert f"_SCION_SHA256: '{sha256}'" in pipeline
    assert "_IMAGE: 'scion-broker'" in pipeline
    assert "IMAGE_DIGEST=" in pipeline


# ── Layer 3, llm-gateway, iap-egress, env.yaml, and live scion-gke wiring ────


def test_layer3_exports_gke_spiffe_principals_and_grants_only_write_telemetry():
    sec_dir = REPO_ROOT / "infrastructure/modules/3-security"
    variables = _variables(sec_dir)
    assert "enable_factory_gke" in variables
    assert re.search(r"\bdefault\s*=\s*false\b", variables["enable_factory_gke"])
    identities_tf = _strip_comments((sec_dir / "factory_identities.tf").read_text())
    assert 'module "factory_trust_domain"' in identities_tf
    assert 'source = "../_shared/agent_identity_trust_domain"' in identities_tf
    assert "factory_gke_identity_principals" in identities_tf
    assert '"gke_identity/${k}" => principal' in identities_tf
    outputs_tf = (sec_dir / "outputs.tf").read_text()
    assert 'output "factory_gke_identity_principals"' in outputs_tf


def test_scion_gke_iap_access_and_programmatic_client_wiring():
    iam_tf = _strip_comments((MOD_SCION_GKE / "iam.tf").read_text())
    assert 'resource "google_iap_web_cloud_run_service_iam_member" "broker_hub_iap_access"' in iam_tf
    assert 'role                   = "roles/iap.httpsResourceAccessor"' in iam_tf
    assert 'resource "google_iap_settings" "broker_hub_iap_programmatic_client"' in iam_tf
    assert "iap_web/cloud_run-${var.region}/services/${var.hub_proxy_service_name}" in iam_tf
    assert "programmatic_clients = [var.broker_transport_audience]" in iam_tf


def test_live_scion_gke_units_and_env_yaml_wiring_have_dev_prd_parity():
    for unit_name in ("scion-gke", "scion-gke-k8s"):
        dev_unit = (LIVE / f"dev/layer-5-workloads/factories/{unit_name}/terragrunt.hcl").read_text()
        prd_unit = (LIVE / f"prd/layer-5-workloads/factories/{unit_name}/terragrunt.hcl").read_text()
        assert dev_unit.splitlines()[1:] == prd_unit.splitlines()[1:], unit_name
        assert 'get_env("ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID", "")' in dev_unit, unit_name
        assert "exclude {" in dev_unit and "!local.enabled" in dev_unit, unit_name
    k8s_unit = (LIVE / "dev/layer-5-workloads/factories/scion-gke-k8s/terragrunt.hcl").read_text()
    assert "internal_hub_url" in k8s_unit

    for env in ("dev", "prd"):
        l3 = _strip_comments((LIVE / env / "layer-3-security/terragrunt.hcl").read_text())
        assert "enable_factory_gke" in l3 and "integrations.scion.gke.enabled" in l3

        gw = _strip_comments((LIVE / env / "layer-5-workloads/apigee/capabilities/llm-gateway/terragrunt.hcl").read_text())
        assert "factory_gke_identity_principals" in gw
        assert "factory_gke_enabled" in gw

        iap = _strip_comments((LIVE / env / "layer-5-workloads/iap-egress/terragrunt.hcl").read_text())
        assert "factory_gke_identity_principals" in iap
        assert 'principal_type = "agent_identity"' in iap

    # llm-gateway module derives STS issuers from principal:// callers in allowed_callers as well.
    gw_mod = _strip_comments(
        (REPO_ROOT / "infrastructure/modules/5-workloads/apigee/capabilities/llm-gateway/main.tf").read_text()
    )
    assert "spiffe_callers" in gw_mod and 'startswith(principal, "principal://")' in gw_mod

    # env.yaml gke schema parity + dev zonal e2-standard-2 vs prd off/regional.
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_repo_guards", REPO_ROOT / "tests/guards/test_repo_guards.py"
    )
    assert spec and spec.loader
    repo_guards = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(repo_guards)
    dev = repo_guards.load_env_locals(LIVE / "dev/env.yaml")["integrations"]["scion"]["gke"]
    prd = repo_guards.load_env_locals(LIVE / "prd/env.yaml")["integrations"]["scion"]["gke"]
    assert set(dev) == set(prd)
    assert set(dev["system_pool"]) == set(prd["system_pool"])
    assert set(dev["agent_pool"]) == set(prd["agent_pool"])
    assert set(dev["quotas"]) == set(prd["quotas"])
    assert dev["enabled"] is True
    assert dev["broker_transport_mode"] == ""
    assert dev["cluster_location"] == "us-central1-c"
    assert dev["system_pool"]["machine_type"] == "e2-standard-2"
    assert dev["agent_pool"]["machine_type"] == "e2-standard-4"
    assert dev["agent_pool"]["min_nodes"] == 0 and dev["agent_pool"]["max_nodes"] == 4
    assert prd["enabled"] is False
    assert prd["broker_transport_mode"] == ""
    assert prd["cluster_location"] == "us-central1"
    assert prd["deletion_protection"] is True



@pytest.mark.parametrize("env", ("dev", "prd"))
def test_broker_hub_iap_access_is_gated_on_the_hub_vm(env: str):
    """A disabled Terragrunt dependency still returns its mock_outputs: the broker's IAP binding on the
    hub VM proxy must follow hub.vm.enabled, never the mock name, once the VM is retired."""
    code = _strip_comments((LIVE / env / "layer-5-workloads/factories/scion-gke/terragrunt.hcl").read_text())
    assert "enabled     = local.enabled && try(local.scion.hub.vm.enabled, false)" in code
    assert (
        'hub_proxy_service_name    = try(local.scion.hub.vm.enabled, false) ? '
        'try(dependency.scion_hub.outputs.proxy_service_name, "") : ""'
    ) in code
