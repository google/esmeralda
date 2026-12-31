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

"""Fast Apigee PAYG sleep / wake: pause hourly environment billing without recreating the org or instance.

In Apigee Pay-as-you-go, the slow resources (organization, runtime instance, KMS keys, PSC NEG,
envgroup, proxy service account, and org-level API products/keys) take 30-40 minutes to provision
from scratch, whereas the hourly environment charge comes from the active ``google_apigee_environment``
and its attachments (1-3 minutes to tear down or recreate).

* ``apigee_status`` reports whether the Apigee environment is ``awake``, ``asleep``, or ``not_deployed``.
* ``sleep`` destroys enabled ``apigee/capabilities/*`` units in reverse dependency order, then applies
  ``apigee/platform`` with ``-var=environment_enabled=false`` after verifying that ONLY the
  environment-scoped resources in ``SAFE_SLEEP_RESOURCES`` are scheduled for destruction.
* ``wake`` applies ``apigee/platform`` with ``-var=environment_enabled=true``, then re-applies the
  enabled ``apigee/capabilities/*`` units in dependency order.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from esmeralda.ops import deploy, infra, repo
from esmeralda.ops.repo import OpsError

PLATFORM_UNIT = "layer-5-workloads/apigee/platform"
CAPABILITY_PREFIX = "layer-5-workloads/apigee/capabilities/"
PROTECTED_ENVS = ("prd",)
DEFAULT_TIMEOUT = 900.0

# Exact resource addresses permitted to be destroyed in apigee/platform during `sleep`.
# Any plan that would destroy or replace anything outside this set (e.g. google_apigee_organization,
# google_apigee_instance, KMS keys, PSC NEG, or proxy SA) is refused before apply.
SAFE_SLEEP_RESOURCES = frozenset(
    {
        "google_apigee_environment.env",
        "google_apigee_environment.env[0]",
        "google_apigee_environment_addons_config.analytics[0]",
        "google_apigee_envgroup_attachment.env_to_group",
        "google_apigee_envgroup_attachment.env_to_group[0]",
        "google_apigee_instance_attachment.env_to_instance[0]",
        "google_apigee_target_server.entrypoint",
        "google_apigee_target_server.entrypoint[0]",
    }
)


def _default_progress(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _require_apigee_enabled(root: Path, env: str) -> dict[str, Any]:
    repo.env_dir(root, env)
    gov = repo.governance_block(root, env)
    apigee_cfg = (gov.get("apigee") or {}) if gov else {}
    if not apigee_cfg.get("enabled", False):
        raise OpsError(
            f"Apigee is not enabled in infrastructure/live/{env}/env.yaml (governance.apigee.enabled = false)."
        )
    return apigee_cfg


def capability_order(root: Path, env: str) -> list[str]:
    """Enabled ``layer-5-workloads/apigee/capabilities/*`` units in dependency order."""
    return [u for u in deploy.workload_order(root, env) if u.startswith(CAPABILITY_PREFIX)]


def _resource_address(plan_line: str) -> str:
    """Extracts the Terraform resource address from a ``summarize_plan`` line like ``- addr (a, b)``."""
    parts = plan_line.strip().split()
    return parts[1] if len(parts) >= 2 else ""


def _unsafe_sleep_destroys(planned: dict[str, Any]) -> list[str]:
    """Destructive plan lines in ``apigee/platform`` that fall outside ``SAFE_SLEEP_RESOURCES``."""
    unsafe: list[str] = []
    for line in planned.get("resources") or []:
        stripped = line.strip()
        if not stripped.startswith(("-", "-/+", "+/-")):
            continue
        addr = _resource_address(stripped)
        if addr not in SAFE_SLEEP_RESOURCES:
            unsafe.append(stripped)
    return unsafe


def apigee_status(root: Path, env: str) -> dict[str, Any]:
    """Current Apigee platform & environment sleep/wake state from Terraform state."""
    repo.env_dir(root, env)
    gov = repo.governance_block(root, env)
    apigee_cfg = (gov.get("apigee") or {}) if gov else {}
    enabled = bool(apigee_cfg.get("enabled", False))
    env_type = str(apigee_cfg.get("environment_type") or "BASE")
    billing_type = str(apigee_cfg.get("billing_type") or "PAYG")

    platform_state = repo.unit_state(root, env, PLATFORM_UNIT)
    outputs = platform_state.outputs or {}
    org_id = outputs.get("org_id")
    env_id = outputs.get("apigee_env_id")
    env_name = outputs.get("apigee_env_name")

    if platform_state.deployed is False or not org_id:
        state = "not_deployed"
    elif env_id:
        state = "awake"
    elif platform_state.deployed is True:
        state = "asleep"
    else:
        state = "unknown"

    caps: list[dict[str, Any]] = []
    if enabled:
        for unit in capability_order(root, env):
            st = repo.unit_state(root, env, unit)
            caps.append(
                {
                    "unit": unit,
                    "deployed": st.deployed,
                    "resources": st.resources,
                }
            )

    deployed_caps = sum(1 for c in caps if c["deployed"] is True)
    if state == "awake":
        note = (
            f"Apigee environment is AWAKE ({billing_type} / {env_type}). "
            f"Run `esmeralda apigee sleep --env {env}` to pause hourly environment billing."
        )
    elif state == "asleep":
        note = (
            f"Apigee environment is ASLEEP (org and runtime instance kept intact; {deployed_caps} capability unit(s) "
            f"still deployed). Run `esmeralda apigee wake --env {env}` to restore proxies."
        )
    elif state == "not_deployed":
        note = f"Apigee platform is not deployed in {env}."
    else:
        note = f"Apigee platform state is unknown in {env} (check remote state access)."

    return {
        "env": env,
        "apigee_enabled": enabled,
        "billing_type": billing_type,
        "environment_type": env_type,
        "state": state,
        "org_id": org_id,
        "apigee_env_name": env_name,
        "apigee_env_id": env_id,
        "platform_resources": platform_state.resources,
        "capabilities": caps,
        "deployed_capabilities": deployed_caps,
        "note": note,
    }


def sleep(
    root: Path,
    env: str,
    *,
    dry_run: bool = False,
    allow_prd: bool = False,
    allow_local_state: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    progress: Callable[[str], None] = _default_progress,
) -> dict[str, Any]:
    """Pause Apigee PAYG environment billing while keeping the org, runtime instance, and API products intact."""
    if env in PROTECTED_ENVS and not allow_prd:
        raise OpsError(
            f"apigee sleep refuses --env {env} by default. Pass --allow-prd if you explicitly intend to pause {env}."
        )
    _require_apigee_enabled(root, env)
    if not allow_local_state:
        from esmeralda.ops import state as state_mod

        refusal = state_mod.local_state_refusal(root, env, PLATFORM_UNIT)
        if refusal:
            return {"env": env, "action": "sleep", "ok": False, **refusal}

    started = time.monotonic()
    caps = list(reversed(capability_order(root, env)))
    steps: list[dict[str, Any]] = []
    exit_code = 0

    total = len(caps) + 1
    for idx, unit in enumerate(caps, 1):
        step_started = time.monotonic()
        st = repo.unit_state(root, env, unit)
        if st.deployed is False and st.resources == 0:
            steps.append({"step": unit, "kind": "destroy", "status": "skipped", "reason": "no resources in state"})
            continue
        if dry_run:
            progress(f"▶ [{idx}/{total}] [dry-run] destroy {env}/{unit}")
            steps.append({"step": unit, "kind": "destroy", "status": "dry-run"})
            continue
        progress(f"▶ [{idx}/{total}] destroy {env}/{unit}")
        try:
            done = repo.run(
                repo.terragrunt_cmd("destroy", "-auto-approve", "-input=false", "-no-color"),
                cwd=repo.unit_dir(root, env, unit),
                timeout=timeout,
                what=f"terragrunt destroy ({unit})",
            )
            if done.returncode != 0:
                raise repo.failure(f"terragrunt destroy ({unit})", done)
            steps.append(
                {
                    "step": unit,
                    "kind": "destroy",
                    "status": "destroyed",
                    "seconds": round(time.monotonic() - step_started, 1),
                }
            )
        except OpsError as exc:
            steps.append(
                {
                    "step": unit,
                    "kind": "destroy",
                    "status": "failed",
                    "error": str(exc),
                    "seconds": round(time.monotonic() - step_started, 1),
                }
            )
            exit_code = 1
            break

    if exit_code == 0:
        step_started = time.monotonic()
        verb = "[dry-run] plan" if dry_run else "apply"
        progress(f"▶ [{total}/{total}] {verb} {env}/{PLATFORM_UNIT} (environment_enabled=false)")
        try:
            planned = infra.plan_unit(
                root,
                env,
                PLATFORM_UNIT,
                timeout=timeout,
                extra_args=("-var=environment_enabled=false",),
            )
            unsafe = _unsafe_sleep_destroys(planned)
            if unsafe:
                out = root / planned["plan_file"]
                out.unlink(missing_ok=True)
                steps.append(
                    {
                        "step": PLATFORM_UNIT,
                        "kind": "platform-sleep",
                        "status": "refused",
                        "unsafe_resources": unsafe,
                        "reason": (
                            f"Refusing to sleep {env}/{PLATFORM_UNIT}: plan would destroy or replace protected "
                            f"platform resource(s) outside the environment allowlist: {', '.join(unsafe)}"
                        ),
                        "seconds": round(time.monotonic() - step_started, 1),
                    }
                )
                exit_code = 2
            elif dry_run:
                steps.append(
                    {
                        "step": PLATFORM_UNIT,
                        "kind": "platform-sleep",
                        "status": "dry-run",
                        "counts": planned.get("counts"),
                        "resources": planned.get("resources"),
                        "seconds": round(time.monotonic() - step_started, 1),
                    }
                )
            else:
                out = root / planned["plan_file"]
                applied = repo.run(
                    repo.terragrunt_cmd("apply", "-input=false", "-no-color", str(out)),
                    cwd=repo.unit_dir(root, env, PLATFORM_UNIT),
                    timeout=timeout,
                    what=f"terragrunt apply ({PLATFORM_UNIT})",
                )
                out.unlink(missing_ok=True)
                if applied.returncode != 0:
                    raise repo.failure(f"terragrunt apply ({PLATFORM_UNIT})", applied)
                steps.append(
                    {
                        "step": PLATFORM_UNIT,
                        "kind": "platform-sleep",
                        "status": "asleep",
                        "counts": planned.get("counts"),
                        "resources": planned.get("resources"),
                        "seconds": round(time.monotonic() - step_started, 1),
                    }
                )
        except OpsError as exc:
            steps.append(
                {
                    "step": PLATFORM_UNIT,
                    "kind": "platform-sleep",
                    "status": "failed",
                    "error": str(exc),
                    "seconds": round(time.monotonic() - step_started, 1),
                }
            )
            exit_code = 1

    return {
        "env": env,
        "action": "sleep",
        "dry_run": dry_run,
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "steps": steps,
        "seconds": round(time.monotonic() - started, 1),
        "note": (
            f"While Apigee is asleep in {env}, llm-gateway and partner proxies are paused. "
            f"Run `esmeralda apigee wake --env {env}` before running `esmeralda verify --env {env}`."
        ),
    }


def wake(
    root: Path,
    env: str,
    *,
    dry_run: bool = False,
    allow_local_state: bool = False,
    timeout: float = DEFAULT_TIMEOUT,
    progress: Callable[[str], None] = _default_progress,
) -> dict[str, Any]:
    """Recreate the Apigee environment and re-deploy enabled Apigee capability units."""
    _require_apigee_enabled(root, env)
    if not allow_local_state:
        from esmeralda.ops import state as state_mod

        refusal = state_mod.local_state_refusal(root, env, PLATFORM_UNIT)
        if refusal:
            return {"env": env, "action": "wake", "ok": False, **refusal}

    started = time.monotonic()
    caps = capability_order(root, env)
    steps: list[dict[str, Any]] = []
    exit_code = 0
    total = 1 + len(caps)

    # Step 1: wake the platform environment first
    step_started = time.monotonic()
    verb = "[dry-run] plan" if dry_run else "apply"
    progress(f"▶ [1/{total}] {verb} {env}/{PLATFORM_UNIT} (environment_enabled=true)")
    try:
        if dry_run:
            planned = infra.plan_unit(
                root,
                env,
                PLATFORM_UNIT,
                timeout=timeout,
                extra_args=("-var=environment_enabled=true",),
            )
            steps.append(
                {
                    "step": PLATFORM_UNIT,
                    "kind": "platform-wake",
                    "status": "dry-run",
                    "counts": planned.get("counts"),
                    "resources": planned.get("resources"),
                    "seconds": round(time.monotonic() - step_started, 1),
                }
            )
        else:
            res = infra.apply_unit(
                root,
                env,
                PLATFORM_UNIT,
                allow_destroy=False,
                allow_local_state=allow_local_state,
                timeout=timeout,
                extra_args=("-var=environment_enabled=true",),
            )
            if res.get("refused"):
                steps.append(
                    {
                        "step": PLATFORM_UNIT,
                        "kind": "platform-wake",
                        "status": "refused",
                        "reason": res.get("reason"),
                        "destructive_resources": res.get("destructive_resources"),
                        "seconds": round(time.monotonic() - step_started, 1),
                    }
                )
                exit_code = 2
            else:
                steps.append(
                    {
                        "step": PLATFORM_UNIT,
                        "kind": "platform-wake",
                        "status": "applied",
                        "counts": res.get("counts"),
                        "seconds": round(time.monotonic() - step_started, 1),
                    }
                )
    except OpsError as exc:
        steps.append(
            {
                "step": PLATFORM_UNIT,
                "kind": "platform-wake",
                "status": "failed",
                "error": str(exc),
                "seconds": round(time.monotonic() - step_started, 1),
            }
        )
        exit_code = 1

    # Step 2: re-apply enabled capability units in dependency order
    if exit_code == 0:
        for idx, unit in enumerate(caps, 2):
            step_started = time.monotonic()
            progress(f"▶ [{idx}/{total}] {verb} {env}/{unit}")
            try:
                if dry_run:
                    planned = infra.plan_unit(root, env, unit, timeout=timeout)
                    steps.append(
                        {
                            "step": unit,
                            "kind": "apply",
                            "status": "dry-run",
                            "counts": planned.get("counts"),
                            "seconds": round(time.monotonic() - step_started, 1),
                        }
                    )
                else:
                    res = infra.apply_unit(
                        root,
                        env,
                        unit,
                        allow_destroy=False,
                        allow_local_state=allow_local_state,
                        timeout=timeout,
                    )
                    if res.get("refused"):
                        steps.append(
                            {
                                "step": unit,
                                "kind": "apply",
                                "status": "refused",
                                "reason": res.get("reason"),
                                "destructive_resources": res.get("destructive_resources"),
                                "seconds": round(time.monotonic() - step_started, 1),
                            }
                        )
                        exit_code = 2
                        break
                    steps.append(
                        {
                            "step": unit,
                            "kind": "apply",
                            "status": "applied",
                            "counts": res.get("counts"),
                            "seconds": round(time.monotonic() - step_started, 1),
                        }
                    )
            except OpsError as exc:
                steps.append(
                    {
                        "step": unit,
                        "kind": "apply",
                        "status": "failed",
                        "error": str(exc),
                        "seconds": round(time.monotonic() - step_started, 1),
                    }
                )
                exit_code = 1
                break

    return {
        "env": env,
        "action": "wake",
        "dry_run": dry_run,
        "ok": exit_code == 0,
        "exit_code": exit_code,
        "steps": steps,
        "seconds": round(time.monotonic() - started, 1),
        "note": f"Verify end to end with `esmeralda verify --env {env} --partner`.",
    }
