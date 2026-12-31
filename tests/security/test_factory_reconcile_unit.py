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

"""Offline guards for the scheduled agent factory run reconciliation (factories/scion-reconcile).

Pins the contract of the layer-5 unit, module and job image:
- excluded in prd and whenever scion / a Terraform-managed hub (GKE or VM) / reconcile is off; the
  GKE Hub wins over the VM; dev and prd units stay identical;
- least-privilege IAM (read-only BigQuery, self-signJwt only, IAP access on the hub proxy only,
  run.invoker on this job only, repository-scoped AR reader for the governance Cloud Run agent);
- digest-pinned container image (`local.image_by_digest`), non-root Dockerfile with pinned uv and
  hash-pinned requirements.lock;
- alert policies watch the exact structured log markers emitted by `esmeralda.ops.factory_reconcile`
  and wire layer-4's `alert_notification_channels`.
"""

from __future__ import annotations

import pathlib
import re

import pytest

from esmeralda.ops import factory_reconcile as rec

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
MODULE = REPO_ROOT / "infrastructure/modules/5-workloads/factories/scion-reconcile"
LIVE = REPO_ROOT / "infrastructure/live"
UNIT = "layer-5-workloads/factories/scion-reconcile/terragrunt.hcl"
DOCKERFILE = REPO_ROOT / "apps/jobs/factory-reconcile/Dockerfile"
ENVS = ("dev", "prd")


def _strip_comments(text: str) -> str:
    return "\n".join(re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in text.splitlines())


def _blocks(text: str, header: str) -> list[tuple[tuple[str, ...], str]]:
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


# ── layer 5: live units & env toggles ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("env", ENVS)
def test_unit_is_excluded_unless_scion_hub_and_reconcile_are_enabled(env: str):
    code = _strip_comments((LIVE / env / UNIT).read_text())
    assert 'contains(try(local.env_vars.locals.integrations.enabled, []), "scion")' in code
    # GKE Hub (factories/scion-hub-gke exclude condition) or hub VM (factories/scion-hub).
    assert "try(local.scion.gke.enabled, false)" in code
    assert "try(local.scion.hub.gke.enabled, false)" in code
    assert 'try(local.scion.runtime, "vm") == "vm"' in code
    assert "try(local.scion.hub.vm.enabled, false)" in code
    assert "try(local.reconcile.enabled, false)" in code
    assert "enabled = (local.hub_gke || local.hub_vm) && try(local.reconcile.enabled, false)" in code
    (_, exclude), = _blocks(code, r"(exclude)")
    assert "!local.enabled" in exclude and '"all"' in exclude
    for literal in ("esm-dev-", "esm-prd-", "sa-factory-reconcile-"):
        assert literal not in code, f"{env}: literal {literal!r}"
    assert "dependency.governance.outputs.alert_notification_channels" in code


@pytest.mark.parametrize("env", ENVS)
def test_unit_prefers_the_gke_hub_and_falls_back_to_the_vm(env: str):
    """The GKE Hub wins whenever enabled (also during dual-run), matching scion-gke-k8s and the CLI;
    exactly one hub dependency is enabled, and both are literal paths (the CLI's DAG parser)."""
    code = _strip_comments((LIVE / env / UNIT).read_text())
    deps = {groups[0]: body for groups, body in _blocks(code, r'dependency\s+"([^"]+)"')}
    assert 'config_path = "../scion-hub-gke"' in deps["hub_gke"]
    assert "enabled     = local.hub_gke" in deps["hub_gke"]
    assert 'config_path = "../scion-hub"' in deps["hub"]
    assert "enabled     = !local.hub_gke && local.hub_vm" in deps["hub"]
    assert (
        'hub_url                = local.hub_gke ? try(dependency.hub_gke.outputs.hub_url, "") '
        ': try(dependency.hub.outputs.hub_url, "")'
    ) in code
    assert (
        'hub_proxy_service_name = local.hub_gke ? try(dependency.hub_gke.outputs.proxy_service_name, "") '
        ': try(dependency.hub.outputs.proxy_service_name, "")'
    ) in code


def test_unit_is_identical_in_dev_and_prd():
    dev = (LIVE / "dev" / UNIT).read_text().splitlines()[1:]
    prd = (LIVE / "prd" / UNIT).read_text().splitlines()[1:]
    assert dev == prd


def test_reconcile_toggle_is_on_in_dev_and_off_in_prd():
    for env, expected in (("dev", "true"), ("prd", "false")):
        text = _strip_comments((LIVE / env / "env.yaml").read_text())
        reconcile = text[text.index("reconcile = {") :]
        reconcile = reconcile[: reconcile.index("}")]
        assert re.search(rf"\benabled\s*=\s*{expected}\b", reconcile), f"{env}: expected enabled={expected}"
        assert re.search(r'\bschedule\s*=\s*"[^"]+"', reconcile), f"{env}: missing schedule"


# ── layer 5: the module ───────────────────────────────────────────────────────────────────────


def test_module_creates_only_expected_resources_and_no_keys_or_network():
    resources = {rtype for rtype, _ in _resources(_module_code())}
    assert resources == {
        "google_project_service",
        "google_project_service_identity",
        "google_artifact_registry_repository_iam_member",
        "google_service_account",
        "google_project_iam_member",
        "google_bigquery_dataset_iam_member",
        "google_service_account_iam_member",
        "google_iap_web_cloud_run_service_iam_member",
        "google_cloud_run_v2_job",
        "google_cloud_run_v2_job_iam_member",
        "google_cloud_scheduler_job",
        "google_monitoring_alert_policy",
    }, resources
    assert "google_service_account_key" not in resources


def test_reconciler_iam_is_least_privilege():
    code = _module_code()
    clean = _strip_comments(code)
    roles = set(re.findall(r'"(roles/[A-Za-z.]+)"', clean))
    assert roles == {
        "roles/artifactregistry.reader",
        "roles/bigquery.jobUser",
        "roles/bigquery.dataViewer",
        "roles/iam.serviceAccountTokenCreator",
        "roles/iap.httpsResourceAccessor",
        "roles/run.invoker",
    }, roles
    for forbidden in (
        "bigquery.dataEditor",
        "bigquery.admin",
        "serviceAccountAdmin",
        "aiplatform.user",
        "artifactregistry.writer",
        "roles/owner",
        "roles/editor",
        "allUsers",
        "allAuthenticatedUsers",
    ):
        assert forbidden not in clean
    resources = _resources(code)
    # signJwt is bound on its own service account only (never project-wide or on hub/agent accounts).
    self_sign = resources[("google_service_account_iam_member", "self_sign")]
    assert "google_service_account.reconciler.name" in self_sign
    assert "google_service_account.reconciler.email" in self_sign
    # IAP access is scoped to the single hub proxy Cloud Run service.
    hub_access = resources[("google_iap_web_cloud_run_service_iam_member", "hub_access")]
    assert "var.hub_proxy_service_name" in hub_access
    # Scheduler invoker is scoped to this Cloud Run job only.
    invoker = resources[("google_cloud_run_v2_job_iam_member", "scheduler_invoker")]
    assert "google_cloud_run_v2_job.reconcile.name" in invoker


def test_job_runs_digest_pinned_image_in_scheduled_mode():
    resources = _resources(_module_code())
    job = resources[("google_cloud_run_v2_job", "reconcile")]
    assert "image = local.image_by_digest" in job
    assert 'args  = ["factory", "reconcile", "--scheduled"]' in job
    assert "service_account = google_service_account.reconciler.email" in job
    for var_name in (
        rec.ENV_VAR,
        rec.HUB_URL_VAR,
        rec.PROJECTS_VAR,
        rec.GOVERNANCE_PROJECT_VAR,
        rec.DATASET_VAR,
        "ESMERALDA_FACTORY_HUB_SA",
    ):
        assert f'"{var_name}"' in job, f"missing env var {var_name}"
    scheduler = resources[("google_cloud_scheduler_job", "daily")]
    assert 'time_zone   = "Etc/UTC"' in scheduler
    assert "oauth_token" in scheduler
    assert "google_service_account.reconciler.email" in scheduler


def test_alert_policies_match_python_markers_and_use_layer4_channels():
    alerts = (MODULE / "alerts.tf").read_text()
    assert f'marker_discrepancies = "{rec.MARKER_DISCREPANCIES}"' in alerts
    assert f'marker_failed        = "{rec.MARKER_FAILED}"' in alerts
    resources = _resources(alerts)
    discrepancies = resources[("google_monitoring_alert_policy", "discrepancies")]
    failures = resources[("google_monitoring_alert_policy", "failures")]
    assert "condition_matched_log" in discrepancies
    assert "${local.marker_discrepancies}" in discrepancies
    assert "notification_channels = var.notification_channels" in discrepancies
    assert "condition_matched_log" in failures
    assert "severity>=ERROR" in failures
    assert "scheduler_logs" in failures
    assert "notification_channels = var.notification_channels" in failures


# ── job image ─────────────────────────────────────────────────────────────────────────────────


def test_dockerfile_is_nonroot_pinned_and_hash_verified():
    text = _strip_comments(DOCKERFILE.read_text())
    assert re.search(r"ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+", text), "uv image must be version-pinned"
    assert ":latest" not in text
    assert "--require-hashes" in text
    assert "USER 65532:65532" in text
    assert 'ENTRYPOINT [".venv/bin/esmeralda"]' in text
    assert 'CMD ["factory", "reconcile", "--scheduled"]' in text
