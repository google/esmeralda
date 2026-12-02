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

    # Broker image resolves tags to digests (image.tf) and never assigns image = var.*.
    image_tf = _strip_comments((MOD_SCION_GKE / "image.tf").read_text())
    assert 'data "google_artifact_registry_docker_image" "broker"' in image_tf


def test_scion_gke_manifest_templates_cover_quotas_spiffe_gsa_and_broker():
    templates_dir = MOD_SCION_GKE / "templates"
    expected = [
        "01-namespaces-and-quotas.yaml.tftpl",
        "02-agent-service-accounts.yaml.tftpl",
        "03-spiffe-admission-policy.yaml.tftpl",
        "04-broker-rbac.yaml.tftpl",
        "05-broker-deployment.yaml.tftpl",
    ]
    for name in expected:
        assert (templates_dir / name).is_file(), f"missing template {name}"

    t1 = (templates_dir / "01-namespaces-and-quotas.yaml.tftpl").read_text()
    assert "kind: ResourceQuota" in t1 and "kind: LimitRange" in t1 and "kind: PriorityClass" in t1
    assert 'esmeralda.dev/scion-agents: "true"' in t1

    t2 = (templates_dir / "02-agent-service-accounts.yaml.tftpl").read_text()
    assert "automountServiceAccountToken: false" in t2
    assert "iam.gke.io/gcp-service-account:" in t2

    t3 = (templates_dir / "03-spiffe-admission-policy.yaml.tftpl").read_text()
    assert "apiVersion: admissionregistration.k8s.io/v1beta1" in t3
    assert "kind: MutatingAdmissionPolicy" in t3
    assert "kind: MutatingAdmissionPolicyBinding" in t3
    assert '"iam.gke.io/identity": "spiffe://${trust_domain}/*"' in t3
    assert '"iam.gke.io/spiffe-identity-type": "agent-identity"' in t3
    assert "failurePolicy: Fail" in t3

    t4 = (templates_dir / "04-broker-rbac.yaml.tftpl").read_text()
    # Render t4 with sample substitutions and verify exact least-privilege RBAC rules via PyYAML.
    rendered_t4 = (
        t4.replace("${system_namespace}", "scion-system")
        .replace("${runtime_namespace}", "scion-agents")
        .replace("${broker_gsa_email}", "sa-scion-gke-brk-dev@esm-factory-mock.iam.gserviceaccount.com")
    )
    docs = list(yaml.safe_load_all(rendered_t4))
    assert [d["kind"] for d in docs] == ["ServiceAccount", "Role", "RoleBinding"]
    role = docs[1]
    assert role["metadata"]["namespace"] == "scion-agents"
    rules_by_resource = {
        (tuple(r["apiGroups"]), tuple(r["resources"])): set(r["verbs"]) for r in role["rules"]
    }
    assert rules_by_resource[(("",), ("pods",))] == {"create", "get", "list", "watch", "delete"}
    assert rules_by_resource[(("",), ("pods/exec",))] == {"create"}
    assert rules_by_resource[(("",), ("pods/log",))] == {"get"}
    assert rules_by_resource[(("",), ("secrets",))] == {"create", "get", "list", "delete"}
    assert rules_by_resource[(("",), ("serviceaccounts",))] == {"list"}
    assert "ClusterRole" not in rendered_t4

    t5 = (templates_dir / "05-broker-deployment.yaml.tftpl").read_text()
    for required in (
        "active_profile: gke",
        "type: kubernetes",
        "type: Recreate",
        '"--enable-runtime-broker"',
        '"--runtime-broker-port=9800"',
        '"--host=0.0.0.0"',
        "SCION_TRANSPORT_MODE",
        "SCION_TRANSPORT_AUDIENCE",
        "kubernetes_service_account_mappings",
        "path: /readyz",
        "path: /healthz",
    ):
        assert required in t5, f"broker deployment template missing {required!r}"
