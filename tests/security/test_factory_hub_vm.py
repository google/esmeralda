# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Offline guards for the Terraform-managed agent factory hub (integrations.scion, runtime "vm").

Layer 3 (modules/3-security/factory_hub.tf) owns the hub's service account and its grants; the
layer-5 unit factories/scion-hub (module 5-workloads/factories/scion-hub-vm) owns the VM and its
Cloud Run IAP proxy. These tests pin the contract: off by default (zero resources), least
privilege, no network resources, IAP only, digest-pinned images, checksum-verified release.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
SECURITY = REPO_ROOT / "infrastructure/modules/3-security"
HUB_TF = SECURITY / "factory_hub.tf"
MODULE = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-hub-vm"
LIVE = REPO_ROOT / "infrastructure/live"
UNIT = "layer-5-workloads/factories/scion-hub/terragrunt.hcl"
ENVS = ("dev", "prd")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _blocks(text: str, header: str) -> list[tuple[tuple[str, ...], str]]:
    """(header groups, body) for every brace-balanced block whose header matches ``header``."""
    clean = _strip_comments(text)
    found = []
    for match in re.finditer(header + r"\s*\{", clean):
        depth, i = 1, match.end()
        while depth and i < len(clean):
            depth += {"{": 1, "}": -1}.get(clean[i], 0)
            i += 1
        found.append((match.groups(), clean[match.end() : i - 1]))
    return found


def _resources(text: str) -> dict[tuple[str, str], str]:
    return {groups: body for groups, body in _blocks(text, r'resource\s+"([^"]+)"\s+"([^"]+)"')}


def _module_code() -> str:
    return "\n".join(p.read_text() for p in sorted(MODULE.glob("*.tf")))


# ── layer 3: the hub's identity ───────────────────────────────────────────────────────────────


def test_hub_identity_is_off_by_default_and_every_resource_is_gated():
    code = HUB_TF.read_text()
    clean = _strip_comments(code)
    assert 'factory_hub_enabled = var.enable_agent_factory && var.factory_hub_sa_id != ""' in clean
    resources = _resources(code)
    assert set(resources) == {
        ("google_service_account", "factory_hub"),
        ("google_project_iam_member", "factory_hub"),
        ("google_artifact_registry_repository_iam_member", "factory_hub_ar_reader"),
    }
    assert re.search(r"count\s*=\s*local\.factory_hub_enabled \? 1 : 0", resources[("google_service_account", "factory_hub")])
    # The project-role and reader maps are built only from the gated member map.
    assert "local.factory_hub_member_keys" in resources[("google_project_iam_member", "factory_hub")]
    assert "local.factory_hub_members" in resources[("google_artifact_registry_repository_iam_member", "factory_hub_ar_reader")]
    assert "local.factory_hub_enabled &&" in resources[("google_artifact_registry_repository_iam_member", "factory_hub_ar_reader")]


def test_hub_identity_is_least_privilege():
    clean = _strip_comments(HUB_TF.read_text())
    roles = set(re.findall(r'"(roles/[A-Za-z.]+)"', clean))
    assert roles == {
        "roles/logging.logWriter",
        "roles/monitoring.metricWriter",
        "roles/cloudtrace.agent",
        "roles/logging.viewer",
        "roles/monitoring.viewer",
        "roles/artifactregistry.reader",
    }, roles
    for forbidden in ("serviceAccountAdmin", "aiplatform.user", "artifactregistry.writer", "roles/owner", "roles/editor"):
        assert forbidden not in clean
    # The hub UI's read roles (Logs and Metrics tabs) follow the telemetry toggle and stay read-only.
    assert 'var.factory_agent_telemetry ? ["roles/logging.viewer", "roles/monitoring.viewer"] : []' in clean
    for broad in ("logging.admin", "logging.privateLogViewer", "monitoring.editor", "monitoring.admin"):
        assert broad not in clean
    # Token creator is granted per agent account in factory_identities.tf, never project-wide.
    project_roles = re.search(r"factory_hub_project_roles = concat\((.*?)\n  \)", clean, re.S).group(1)
    assert "serviceAccountTokenCreator" not in project_roles


def test_hub_account_is_terraform_managed_with_no_legacy_adoption():
    assert not _blocks(HUB_TF.read_text(), r"(import)"), "legacy hub SA adoption was retired"
    variables = {g[0]: b for g, b in _blocks((SECURITY / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}
    assert "factory_hub_adopt_existing_sa" not in variables
    assert "factory_hub_vm_sa_id" not in variables
    for env in ENVS:
        text = _strip_comments((LIVE / f"{env}/env.yaml").read_text())
        assert "adopt_existing_service_account" not in text, env
        vm = text[text.index("vm = {") :]
        assert "service_account_id" not in vm[: vm.index("}")], f"{env}: vm.service_account_id was retired"


def test_layer3_outputs_feed_layer5():
    outputs = {g[0]: b for g, b in _blocks((SECURITY / "outputs.tf").read_text(), r'output\s+"([^"]+)"')}
    assert "factory_hub_sa_email" in outputs
    assert "factory_hub_vm_sa_email" not in outputs
    assert "google_service_account.factory_hub[0].email" in outputs["factory_hub_sa_email"]


# ── layer 5: the unit ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("env", ENVS)
def test_unit_is_excluded_unless_scion_runs_a_terraform_managed_vm_hub(env: str):
    code = _strip_comments((LIVE / env / UNIT).read_text())
    assert 'contains(try(local.env_vars.locals.integrations.enabled, []), "scion")' in code
    assert 'try(local.scion.runtime, "vm") == "vm"' in code
    assert "try(local.vm.enabled, false)" in code
    (_, exclude), = _blocks(code, r"(exclude)")
    assert "!local.enabled" in exclude and '"all"' in exclude
    # No literal identities, projects or people in the unit.
    emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", code)
    assert emails == ["hub-mock@mock.iam.gserviceaccount.com"], f"{env}: literal emails {emails}"
    for literal in ("esm-dev-", "esm-prd-", '"scion-hub-'):
        assert literal not in code, f"{env}: literal {literal!r}"
    assert 'get_env("ESMERALDA_FACTORY_HUB_MEMBERS", "")' in code
    assert "dependency.security.outputs.factory_hub_sa_email" in code


def test_unit_is_identical_in_dev_and_prd():
    dev = (LIVE / "dev" / UNIT).read_text().splitlines()[1:]
    prd = (LIVE / "prd" / UNIT).read_text().splitlines()[1:]
    assert dev == prd


def test_prd_keeps_the_factory_off():
    prd = _strip_comments((LIVE / "prd/env.yaml").read_text())
    assert re.search(r"enabled\s*=\s*\[\s*\]", prd)
    vm = prd[prd.index("vm = {") :]
    assert re.search(r"enabled\s*=\s*false", vm[: vm.index("}")])


# ── layer 5: the module ───────────────────────────────────────────────────────────────────────


def test_module_creates_no_network_resources_and_no_iam_on_layer3_identities():
    resources = _resources(_module_code())
    assert {rtype for rtype, _ in resources} == {
        "google_compute_address",
        "google_compute_disk",
        "google_compute_instance",
        "google_dns_record_set",
        "google_service_account",
        "google_service_account_iam_member",
        "google_project_service_identity",
        "google_cloud_run_v2_service",
        "google_cloud_run_v2_service_iam_member",
        "google_iap_web_cloud_run_service_iam_member",
    }, set(resources)
    # Only an A record inside the existing Layer-2 private zone (never a VPC, subnet, firewall, or zone).
    dns_records = {name: body for (rtype, name), body in resources.items() if rtype == "google_dns_record_set"}
    assert set(dns_records) == {"hub_internal"}
    assert 'type         = "A"' in dns_records["hub_internal"]
    assert "local.internal_tls_enabled" in dns_records["hub_internal"]
    # SA IAM bindings target only the module's own zero-privilege SAs (transport, bootstrap_admin), never layer 3.
    sa_bindings = {name: body for (rtype, name), body in resources.items() if rtype == "google_service_account_iam_member"}
    assert set(sa_bindings) == {
        "hub_mint_transport_tokens",
        "bootstrap_admin_token_creators",
        "bootstrap_admin_self_sign",
    }
    assert "google_service_account.transport[0].name" in sa_bindings["hub_mint_transport_tokens"]
    assert '"roles/iam.serviceAccountOpenIdTokenCreator"' in sa_bindings["hub_mint_transport_tokens"]
    assert "google_service_account.bootstrap_admin.name" in sa_bindings["bootstrap_admin_token_creators"]
    assert '"roles/iam.serviceAccountTokenCreator"' in sa_bindings["bootstrap_admin_token_creators"]
    assert "toset(var.iap_members)" in sa_bindings["bootstrap_admin_token_creators"]
    assert "google_service_account.bootstrap_admin.name" in sa_bindings["bootstrap_admin_self_sign"]
    assert '"roles/iam.serviceAccountTokenCreator"' in sa_bindings["bootstrap_admin_self_sign"]
    assert "google_service_account.bootstrap_admin.email" in sa_bindings["bootstrap_admin_self_sign"]


def test_bootstrap_admin_sa_is_zero_gcp_privilege_and_auto_provisioned_as_hub_admin():
    code = _module_code()
    resources = _resources(code)
    assert ("google_service_account", "bootstrap_admin") in resources
    assert "google_project_iam_member" not in {rtype for rtype, _ in resources}
    iap_access = resources[("google_iap_web_cloud_run_service_iam_member", "bootstrap_admin_access")]
    assert '"roles/iap.httpsResourceAccessor"' in iap_access
    assert "google_service_account.bootstrap_admin.email" in iap_access
    main_tf = _strip_comments((MODULE / "main.tf").read_text())
    assert "google_service_account.bootstrap_admin.email" in main_tf
    outputs = {g[0]: b for g, b in _blocks((MODULE / "outputs.tf").read_text(), r'output\s+"([^"]+)"')}
    assert "factory_admin_sa_email" in outputs
    assert "google_service_account.bootstrap_admin.email" in outputs["factory_admin_sa_email"]


def test_vm_is_private_and_shielded():
    vm = _resources(_module_code())[("google_compute_instance", "hub")]
    assert "access_config" not in vm, "the hub VM must not get an external IP"
    for flag in ("enable_secure_boot", "enable_vtpm", "enable_integrity_monitoring"):
        assert re.search(rf"{flag}\s*=\s*true", vm)
    assert re.search(r'enable-oslogin\s*=\s*"TRUE"', vm)
    assert re.search(r'update-policy\s*=\s*"disabled"', vm)
    assert 'file("${path.module}/converge.sh")' in vm
    assert 'device_name = "scion-data"' in vm


def test_proxy_is_iap_only_and_runs_a_digest():
    code = _module_code()
    resources = _resources(code)
    service = resources[("google_cloud_run_v2_service", "proxy")]
    assert re.search(r"iap_enabled\s*=\s*true", service)
    assert 'image = local.image_by_digest["proxy"]' in service
    assert 'egress = "ALL_TRAFFIC"' in service
    invoker = resources[("google_cloud_run_v2_service_iam_member", "iap_invoker")]
    assert "google_project_service_identity.iap.email" in invoker
    for public in ("allUsers", "allAuthenticatedUsers"):
        assert all(public not in body for body in resources.values()), f"{public} granted somewhere"
    variables = {g[0]: b for g, b in _blocks((MODULE / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}
    assert "^(user|group):" in variables["iap_members"]
    assert 'local.image_by_digest["harness"]' in resources[("google_compute_instance", "hub")]
    assert 'local.image_by_digest["shell"]' in resources[("google_compute_instance", "hub")]


def test_release_pin_rejects_moving_channels():
    variables = {g[0]: b for g, b in _blocks((MODULE / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}
    pattern = re.search(r'regex\("([^"]+)", var\.scion_version\)', variables["scion_version"]).group(1)
    pattern = pattern.replace("\\\\", "\\")
    assert re.match(pattern, "v0.4.0-preview.5") and re.match(pattern, "v1.2.3")
    assert not re.match(pattern, "nightly-20261023") and not re.match(pattern, "latest")


def test_converge_script_verifies_the_release_and_never_trusts_unverified_input():
    script = (MODULE / "converge.sh").read_text()
    assert "SHA256SUMS" in script and "sha256sum -c -" in script
    assert "EMPTY_SHA256" in script
    assert 'Terraform pins ${SCION_SHA256}' in script
    assert "ALLOW_UNVERIFIED_RELEASE" not in script
    assert "default_gcp_identity_mode: ${IDENTITY_MODE}" in script
    assert "mode: proxy" in script and "provider: iap" in script
    assert "openssl rand -base64 32" in script, "the session secret is generated on the VM, never in Terraform"
    assert "@sha256:" in script, "the harness is pulled by digest only"


def test_converge_script_provides_scion_base_from_a_digest_pinned_shell_image():
    """The stock `shell` harness runs localhost/scion/scion-base: converge.sh tags it from a digest."""
    script = (MODULE / "converge.sh").read_text()
    assert 'SHELL_IMAGE="$(md_opt shell-image)"' in script
    assert '"$SHELL_IMAGE" =~ $AR_DIGEST_RE' in script and '"$HARNESS_IMAGE" =~ $AR_DIGEST_RE' in script
    assert "@sha256:[0-9a-f]{64}$" in script
    assert 'local_image "$HARNESS_IMAGE" "$HARNESS_LOCAL"' in script
    assert 'local_image "$SHELL_IMAGE" "$SHELL_LOCAL"' in script
    # Both local names the broker resolves: :latest and the release-versioned tag.
    assert '-t "localhost/scion/${name}:latest"' in script
    assert '-t "localhost/scion/${name}:${SCION_VERSION}"' in script
    variables = {g[0]: b for g, b in _blocks((MODULE / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}
    assert re.search(r'default\s*=\s*"scion-base"', variables["shell_local_image"])
    vm = _resources(_module_code())[("google_compute_instance", "hub")]
    assert re.search(r'shell-image\s*=\s*var\.shell_image == "" \? "" : local\.image_by_digest\["shell"\]', vm)


def test_converge_script_renders_hub_telemetry_for_the_ui():
    """settings.yaml turns on GCP telemetry in the factory project (Logs/Metrics tabs), never prompts."""
    script = (MODULE / "converge.sh").read_text()
    assert 'AGENT_TELEMETRY="$(md_opt agent-telemetry)"' in script
    assert '"$AGENT_TELEMETRY" =~ ^(cloud|off)$' in script
    block = script[script.index('telemetry_yaml="telemetry:') :]
    block = block[: block.index('"\nfi')]
    for line in (
        "enabled: true",
        "provider: gcp",
        'gcp_project_id: \\"${FACTORY_PROJECT}\\"',
        "cloud_logging: true",
        '- \\"agent.user.prompt\\"',
    ):
        assert line in block, line
    assert "logPrompts" not in block and "log_prompts" not in block
    assert "${telemetry_yaml}server:" in script
    # The hub (and its Cloud Logging/Monitoring queries) uses the factory project.
    assert "SCION_GCP_PROJECT_ID=${FACTORY_PROJECT}" in script
    vm = _resources(_module_code())[("google_compute_instance", "hub")]
    assert re.search(r'agent-telemetry\s*=\s*var\.agent_telemetry \? "cloud" : "off"', vm)
    variables = {g[0]: b for g, b in _blocks((MODULE / "variables.tf").read_text(), r'variable\s+"([^"]+)"')}
    assert re.search(r"default\s*=\s*true", variables["agent_telemetry"])


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_converge_script_renders_valid_settings_yaml(tmp_path: pathlib.Path):
    """Render the settings.yaml block of converge.sh with sample inputs and parse it."""
    import yaml

    script = (MODULE / "converge.sh").read_text()
    start = script.index('admins_yaml=""')
    end = script.index('settings_file="$SCION_HOME/.scion/settings.yaml"')
    snippet = tmp_path / "render.sh"
    for telemetry in ("cloud", "off"):
        snippet.write_text(
            "set -euo pipefail\n"
            "ADMINS=(alice@example.com)\nDEFAULT_HARNESS=gemini-cli\nIDENTITY_MODE=block\n"
            "HUB_NAME=factory\nUPDATE_POLICY=disabled\nINSTALL_ROOT=/opt/scion\nSCION_HOME=/home/scion\n"
            "IAP_AUDIENCE=/projects/1/locations/r/services/s\nFACTORY_PROJECT=example-factory-project\n"
            f"AGENT_TELEMETRY={telemetry}\n" + script[start:end] + '\nprintf "%s" "$settings"\n'
        )
        rendered = yaml.safe_load(subprocess.run(["bash", str(snippet)], check=True, capture_output=True, text=True).stdout)
        assert rendered["server"]["auth"]["mode"] == "proxy"
        assert rendered["server"]["hub"]["admin_emails"] == ["alice@example.com"]
        if telemetry == "off":
            assert "telemetry" not in rendered
            continue
        assert rendered["telemetry"] == {
            "enabled": True,
            "cloud": {
                "enabled": True,
                "provider": "gcp",
                "gcp_project_id": "example-factory-project",
                "cloud_logging": True,
            },
            "filter": {"events": {"exclude": ["agent.user.prompt"]}},
        }

    # Verify trusted_proxies, public_url, and server.auth.transport render validly when set.
    snippet.write_text(
        "set -euo pipefail\n"
        "ADMINS=(alice@example.com)\nDEFAULT_HARNESS=gemini-cli\nIDENTITY_MODE=block\n"
        "HUB_NAME=factory\nUPDATE_POLICY=disabled\nINSTALL_ROOT=/opt/scion\nSCION_HOME=/home/scion\n"
        "IAP_AUDIENCE=/projects/1/locations/r/services/s\nFACTORY_PROJECT=example-factory-project\n"
        "AGENT_TELEMETRY=off\nPUBLIC_URL=https://hub.example.run.app\nTRUSTED_PROXIES=10.14.0.0/24\n"
        "TRANSPORT_AUDIENCE=123456-abc.apps.googleusercontent.com\n"
        "TRANSPORT_SA=scion-hub-factory-xport@example-factory-project.iam.gserviceaccount.com\n"
        + script[start:end]
        + '\nprintf "%s" "$settings"\n'
    )
    rendered_remote = yaml.safe_load(
        subprocess.run(["bash", str(snippet)], check=True, capture_output=True, text=True).stdout
    )
    assert rendered_remote["server"]["trusted_proxies"] == ["10.14.0.0/24"]
    assert rendered_remote["server"]["hub"]["public_url"] == "https://hub.example.run.app"
    assert rendered_remote["server"]["auth"]["transport"] == {
        "mode": "iap",
        "oidc_audience": "123456-abc.apps.googleusercontent.com",
        "platform_auth_sa": "scion-hub-factory-xport@example-factory-project.iam.gserviceaccount.com",
    }

    # Verify internal VPC TLS renders loopback trusted_proxies, agent_endpoint, and Docker bridge override
    # even when TRANSPORT_AUDIENCE / TRANSPORT_SA are also present in the environment.
    snippet.write_text(
        "set -euo pipefail\n"
        "ADMINS=(alice@example.com)\nDEFAULT_HARNESS=gemini-cli\nIDENTITY_MODE=block\n"
        "HUB_NAME=factory\nUPDATE_POLICY=disabled\nINSTALL_ROOT=/opt/scion\nSCION_HOME=/home/scion\n"
        "IAP_AUDIENCE=/projects/1/locations/r/services/s\nFACTORY_PROJECT=example-factory-project\n"
        "AGENT_TELEMETRY=off\nPUBLIC_URL=https://hub.example.run.app\n"
        "TRUSTED_PROXIES=10.14.0.0/24,127.0.0.1/32,::1/128\n"
        "TRANSPORT_AUDIENCE=123456-abc.apps.googleusercontent.com\n"
        "TRANSPORT_SA=scion-hub-factory-xport@example-factory-project.iam.gserviceaccount.com\n"
        "INTERNAL_TLS_SECRET=projects/example-gw/secrets/esmeralda-scion-hub-tls-dev\n"
        "INTERNAL_TLS_HOSTNAME=scion-hub.esmeralda.internal\n"
        + script[start:end]
        + '\nprintf "%s" "$settings"\n'
    )
    rendered_tls = yaml.safe_load(
        subprocess.run(["bash", str(snippet)], check=True, capture_output=True, text=True).stdout
    )
    assert rendered_tls["server"]["trusted_proxies"] == ["10.14.0.0/24", "127.0.0.1/32", "::1/128"]
    assert rendered_tls["server"]["hub"]["public_url"] == "https://hub.example.run.app"
    assert rendered_tls["server"]["hub"]["agent_endpoint"] == "https://scion-hub.esmeralda.internal:8443"
    assert rendered_tls["server"]["broker"]["container_hub_endpoint"] == "http://host.docker.internal:8080"
    assert "transport" not in rendered_tls["server"]["auth"]


def test_internal_vpc_tls_keeps_ca_and_leaf_keys_out_of_metadata_and_hardens_nginx():
    pki = _strip_comments((SECURITY / "pki.tf").read_text())
    pki_resources = _resources(pki)
    assert "factory_hub_internal_tls_enabled = local.factory_hub_enabled && var.enable_factory_gke" in pki
    for rtype, rname in (
        ("tls_private_key", "factory_hub_tls"),
        ("tls_cert_request", "factory_hub_tls"),
        ("tls_locally_signed_cert", "factory_hub_tls"),
        ("google_secret_manager_secret", "factory_hub_tls"),
        ("google_secret_manager_secret_version", "factory_hub_tls"),
        ("google_secret_manager_secret_iam_member", "factory_hub_tls_accessor"),
    ):
        assert (rtype, rname) in pki_resources
        assert "local.factory_hub_internal_tls_enabled ? 1 : 0" in pki_resources[(rtype, rname)]
    assert '"scion-hub.${var.internal_domain}"' in pki_resources[("tls_cert_request", "factory_hub_tls")]
    tls_iam = pki_resources[("google_secret_manager_secret_iam_member", "factory_hub_tls_accessor")]
    assert '"roles/secretmanager.secretAccessor"' in tls_iam
    assert "google_service_account.factory_hub[0].email" in tls_iam

    outputs = {g[0]: b for g, b in _blocks((SECURITY / "outputs.tf").read_text(), r'output\s+"([^"]+)"')}
    assert "factory_hub_tls_secret_id" in outputs
    assert "internal_ca_private_key" not in outputs
    assert "private_key_pem" not in outputs["factory_hub_tls_secret_id"]

    vm = _resources(_module_code())[("google_compute_instance", "hub")]
    assert "internal-tls-secret" in vm and "internal-tls-hostname" in vm
    assert "private_key" not in vm and "key_pem" not in vm
    main_tf = _strip_comments((MODULE / "main.tf").read_text())
    assert '"127.0.0.1/32"' in main_tf and '"::1/128"' in main_tf

    script = (MODULE / "converge.sh").read_text()
    for required in (
        "listen 8443 ssl;",
        "ssl_protocols       TLSv1.2 TLSv1.3;",
        "client_max_body_size 0;",
        "proxy_pass http://127.0.0.1:8080;",
        "proxy_set_header Upgrade",
        "proxy_set_header Connection",
        "proxy_set_header X-Forwarded-Proto https;",
        'proxy_set_header X-Goog-IAP-JWT-Assertion \\"\\";',
        "proxy_read_timeout 3600s;",
        "proxy_buffering off;",
        "rm -f /etc/nginx/sites-enabled/default",
        "nginx -t",
    ):
        assert required in script, f"converge.sh missing {required!r}"


@pytest.mark.skipif(not shutil.which("bash"), reason="bash not available")
def test_converge_script_parses():
    subprocess.run(["bash", "-n", str(MODULE / "converge.sh")], check=True)


@pytest.mark.parametrize("env", ENVS)
def test_env_pins_the_release_both_images_and_matches_the_build_pipelines(env: str):
    block = _strip_comments((LIVE / env / "env.yaml").read_text())
    vm = block[block.index("vm = {") :]
    vm = vm[: vm.index("}")]
    version = re.search(r'scion_version\s*=\s*"([^"]+)"', vm).group(1)
    assert re.search(r'scion_sha256\s*=\s*"[0-9a-f]{64}"', vm)
    assert re.search(r'harness_image\s*=\s*"scion-gemini-cli"', vm)
    assert re.search(r'proxy_image\s*=\s*"scion-hub-iap-proxy"', vm)
    assert re.search(r'shell_image\s*=\s*"scion-base"', vm)
    pipeline = (REPO_ROOT / ".cloudbuild/scion-gemini-cli.yaml").read_text()
    assert "_SHELL_IMAGE: 'scion-base'" in pipeline, "the build pushes the shell image the env deploys"
    for pipeline in ("scion-gemini-cli.yaml", "scion-hub-iap-proxy.yaml"):
        text = (REPO_ROOT / ".cloudbuild" / pipeline).read_text()
        assert f"_SCION_VERSION: '{version}'" in text, f"{pipeline} builds another Scion release than {env} pins"
        assert re.search(r"_SCION_COMMIT: '[0-9a-f]{40}'", text)
