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

"""``esmeralda`` command line.

Container & agent runtime commands:
* ``esmeralda run -- <command> [args...]``: the container entrypoint. Installs the Agent Gateway
  root CA, then replaces itself with the server command (``exec``), so the server keeps PID 1 and
  receives signals directly.
* ``esmeralda serve [options]``: serves an agent (ADK API server or A2A server) the same way locally
  and in the container. ``--local`` applies ``local_env`` from ``agent.yaml``; ``--local-mcp`` also
  runs the agent's local MCP servers while it serves (``esmeralda.local_mcp``).
* ``esmeralda query [options] MESSAGE``: queries an agent (ADK or A2A) in-process, on a running
  server (``--url``) or on Agent Runtime (``--engine``), and exits non-zero if the run failed.
  ``--local-mcp`` starts the agent's local MCP servers for an in-process run (``esmeralda.local_mcp``).
* ``esmeralda mcp [--repo PATH]``: a read-only MCP server (stdio) to operate the checkout: status,
  plans, agent queries, gateway probes and agent logs (see ``esmeralda.ops``).

Repository & platform operations (backed by ``esmeralda.ops``):
* ``esmeralda status [--env dev|prd] [--unit <unit> [--output <name>]] [--json]``
* ``esmeralda doctor [--env dev|prd] [--json]``
* ``esmeralda units [--env dev|prd] [--layer 0..5] [--json]``
* ``esmeralda plan <unit|--all> [--env dev|prd] [--json]``
* ``esmeralda apply <unit> [--env dev|prd] [--allow-destroy] [--allow-local-state] [--json]``
* ``esmeralda deploy <unit>... | --layer N | --all [--env dev|prd] [--allow-destroy] [--allow-local-state]
  [--dry-run] [--json]``
* ``esmeralda destroy --env dev --confirm dev [--dry-run] [--json]``
* ``esmeralda build <agents|services|images|package|<image>> [--tag T] [--skip-tests] [--dry-run] [--verify]``
* ``esmeralda lock [PKG...] [--dry-run] | esmeralda lock --check``
* ``esmeralda lock --terraform | esmeralda lock --terraform --check``
* ``esmeralda release status|promote [--version vX.Y.Z --source dev-<sha> [--verified DATE] [--dry-run]] [--json]``
* ``esmeralda verify [--env dev|prd] [--scenario store|factory|all] [--runtime auto|vm|gke] [--team TEAM]
  [--keep-agent] [--probe <name>] [--skip-query] [--skip-catalog] [--catalog-strict] [--partner]
  [--model-armor] [--json]``
* ``esmeralda logs <target> [--env dev|prd] [--minutes 30] [--severity DEFAULT] [--limit 50] [--json]``
* ``esmeralda contracts [--section all|entrypoint|gateway_adapter|agent_card|env_yaml] [--json]``
* ``esmeralda guard [--staged | --diff <range> | --all] [--json]``
* ``esmeralda state status [--env all|shared|dev|prd] [--json]``
* ``esmeralda state migrate [--bucket <name>] [--env all|shared|dev|prd] [--dry-run] [--yes] [--write-env]
  [--backup-dir <dir>] [--json]``
* ``esmeralda catalog resolve [--env <env>|all] [--format json|hcl|terraform] [--write | --check]``
* ``esmeralda catalog show [--env <env>] [--target <name>] [--caller <name>] [--issues <kind>]
  [--wide-open-threshold N] [--provenance] [--inventory] [--format dashboard|table|tree] [--limit N] [--all]
  [--legend | --no-legend] [--json]``
* ``esmeralda catalog sources [--env <env>] [--json]``
* ``esmeralda catalog fetch --source <name>|all [--env <env>] [--dry-run] [--json]``
* ``esmeralda catalog diff [--env <env>] [--live] [--json]``
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from esmeralda import certs

USAGE = (
    "usage: esmeralda {run,serve,query,mcp,status,doctor,units,plan,apply,deploy,destroy,build,lock,release,verify,"
    "logs,contracts,guard,state,catalog,factory} ...  "
    "(esmeralda run -- <command> [args...])"
)


def _run(command: list[str]) -> int:
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print(USAGE, file=sys.stderr)
        return 2

    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        installed = certs.install_gateway_ca()
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    if installed:
        print(f"✅ Installed {installed} Agent Gateway root certificate(s) from {certs.ENV_VAR}", flush=True)

    sys.stdout.flush()
    os.execvp(command[0], command)
    return 0  # unreachable: execvp only returns by raising


def _query(args: argparse.Namespace) -> int:
    from esmeralda import query as q
    from esmeralda.config import AgentConfig
    from esmeralda.report import Report

    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    try:
        q.validate_targets(url=args.url, engine=args.engine)
        config = AgentConfig.load(args.agent_dir)
        user_token = getattr(args, "user_token", None) or os.environ.get("ESMERALDA_USER_TOKEN") or None
        request = q.Query(
            message=args.message,
            user_id=args.user,
            session_id=args.session,
            caller=q.parse_caller(args.caller) if args.caller else None,
            user_token=user_token,
            timeout=args.timeout,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2

    report = Report(verbose=args.verbose)
    if getattr(args, "local_mcp", False):
        from esmeralda import local_mcp

        try:
            with local_mcp.sigterm_as_interrupt():
                servers = local_mcp.servers_for(config.local_env)
                if not servers:
                    print("ℹ️  agent.yaml local_env points at no local MCP server: nothing to start", file=sys.stderr)
                with local_mcp.running(local_mcp.find_root(config.directory), servers):
                    return _run_query(args, config, request, report)
        except local_mcp.LocalMcpError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("Interrupted.", file=sys.stderr)
            return 130
    return _run_query(args, config, request, report)


def _run_query(args: argparse.Namespace, config: Any, request: Any, report: Any) -> int:
    from esmeralda import query as q

    try:
        asyncio.run(q.run(config, request, report, url=args.url, engine=args.engine))
    except Exception as exc:  # report transport and agent failures as a failed query
        report.errors.append(f"{type(exc).__name__}: {exc}")
        if args.verbose:
            import traceback

            traceback.print_exc()
    return report.summary(fail_on_tool_error=args.fail_on_tool_error)


def _serve(args: argparse.Namespace) -> int:
    from esmeralda import serve
    from esmeralda.config import AgentConfig

    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        config = AgentConfig.load(args.agent_dir)
        options = dict(
            host=args.host,
            port=args.port,
            local=args.local or args.local_mcp,
            web=args.web,
            otel_to_cloud=args.otel_to_cloud,
        )
        if args.local_mcp:
            return _serve_with_local_mcp(config, options)
        return serve.serve(config, **options)
    except (FileNotFoundError, ValueError) as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2


def _serve_with_local_mcp(config: Any, options: dict[str, Any]) -> int:
    """``serve --local-mcp``: the agent's local MCP servers up for as long as the server runs.

    ``local_mcp`` is imported here only: it is a development helper that agent images never load.
    """
    from esmeralda import local_mcp, serve

    try:
        with local_mcp.sigterm_as_interrupt():
            servers = local_mcp.servers_for(config.local_env)
            if not servers:
                print("ℹ️  agent.yaml local_env points at no local MCP server: nothing to start", file=sys.stderr)
            with local_mcp.running(local_mcp.find_root(config.directory), servers):
                return serve.serve(config, replace_process=False, **options)
    except local_mcp.LocalMcpError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


def _resolve_root(repo_arg: str | None) -> Path:
    from esmeralda.ops import repo

    return repo.checkout(repo_arg) if repo_arg else repo.repo_root()


def _format_status(data: dict[str, Any]) -> str:
    lines: list[str] = []
    g = data.get("git") or {}
    state_label = f"dirty ({g.get('dirty_files', 0)} file(s))" if g.get("dirty") else "clean"
    wts = g.get("worktrees") or []
    lines.append(
        f"🔀 Git: {g.get('branch', 'unknown')} @ {g.get('head_sha', 'unknown')} "
        f"({state_label}) — {len(wts)} worktree(s)"
    )
    for wt in wts:
        lines.append(f"   • {wt.get('branch', '?')} @ {wt.get('head', '?')}  {wt.get('path', '')}")

    env = data.get("env", "dev")
    backend = data.get("backend", "local")
    deployed = data.get("deployed", 0)
    total = data.get("units", 0)
    local_units = data.get("local_state_units") or []
    lines.append(
        f"📦 Environment '{env}' ({backend} backend): {deployed}/{total} unit(s) deployed "
        f"({len(local_units)} local state file(s))"
    )

    imgs = data.get("images") or {}
    if imgs:
        lines.append(
            f"🐳 Images: repo={imgs.get('image_repository')} tag={imgs.get('container_tag')} "
            f"(HEAD tag: {imgs.get('expected_sha_tag')})"
        )
        for u, dlist in (imgs.get("digests") or {}).items():
            for d in dlist:
                short_d = d.rsplit("/", 1)[-1]
                lines.append(f"   • {u}: {short_d[:64]}")

    if ep := data.get("entry_point"):
        lines.append(
            f"🚪 Entry point: ip={ep.get('ip') or '-'} domain={ep.get('domain') or '-'} "
            f"routing={ep.get('routing')}"
        )
    if gws := data.get("gateways"):
        for gw_name, gw_info in gws.items():
            routes = ", ".join(gw_info.get("routes") or []) or "(no routes)"
            lines.append(f"🌐 Gateway '{gw_name}': {routes}")
    if agents := data.get("agents"):
        for ag_name, ag_info in agents.items():
            lines.append(f"🤖 Agent '{ag_name}': {ag_info.get('engine_id')}")
    if mcps := data.get("mcp_services"):
        for svc_name, uri in mcps.items():
            lines.append(f"🔧 MCP '{svc_name}': {uri}")
    if not_dep := data.get("not_deployed"):
        lines.append(f"⏳ Not deployed: {', '.join(not_dep)}")
    return "\n".join(lines)


def _format_doctor(data: dict[str, Any]) -> str:
    icons = {"ok": "✅", "warn": "⚠️", "fail": "❌"}
    lines = [f"🩺 Esmeralda Doctor (env={data.get('env', 'dev')}):"]
    for c in data.get("checks") or []:
        icon = icons.get(c.get("status", ""), "•")
        req = "" if c.get("required", True) else " [optional]"
        lines.append(f"  {icon} {c.get('name', ''):<30} {c.get('detail', '')}{req}")
    verdict = (
        "✅ All required checks passed."
        if data.get("ok")
        else f"❌ {data.get('failed', 1)} required check(s) failed."
    )
    lines.append(verdict)
    for c in data.get("checks") or []:
        if c.get("action"):
            lines.append(f"👉 {c['action']}")
    return "\n".join(lines)


def _format_units(data: dict[str, Any]) -> str:
    units = data.get("units") or []
    layer_suffix = f" (layer {data['layer']})" if data.get("layer") is not None else ""
    lines = [f"🧱 Units in '{data.get('env', 'dev')}'{layer_suffix} ({data.get('backend', 'local')} backend):"]
    if not units:
        lines.append("  (no matching units)")
        return "\n".join(lines)
    w_unit = max(len(str(u.get("unit", ""))) for u in units)
    lines.append(f"  {'UNIT':<{w_unit}}  LAYER  STATE     ENABLED  DEPS")
    for u in units:
        state_str = "deployed" if u.get("deployed") else ("local" if u.get("local_state") else "none")
        en_str = "yes" if u.get("enabled", True) else "excluded"
        deps = ", ".join(u.get("dependencies") or []) or "-"
        lyr = str(u.get("layer") if u.get("layer") is not None else "-")
        lines.append(f"  {u.get('unit', ''):<{w_unit}}  {lyr:<5}  {state_str:<8}  {en_str:<7}  {deps}")
    return "\n".join(lines)


def _format_single_plan(data: dict[str, Any]) -> str:
    counts = data.get("counts") or {}
    to_add = counts.get("add", 0)
    to_change = counts.get("change", 0)
    to_destroy = counts.get("destroy", 0)
    to_replace = counts.get("replace", 0)
    label = f"{data.get('env', 'dev')}/{data.get('unit', '?')}"
    lines = [
        f"📋 Plan {label}: {to_add} to add, {to_change} to change, {to_destroy} to destroy"
        + (f", {to_replace} to replace" if to_replace else "")
        + f" ({data.get('seconds', 0)}s)"
    ]
    for r in data.get("resources") or []:
        lines.append(f"  {r}")
    if out_changes := data.get("output_changes"):
        lines.append(f"  outputs changed: {', '.join(out_changes)}")
    return "\n".join(lines)


def _format_plan(data: dict[str, Any]) -> str:
    if data.get("all"):
        counts = data.get("counts") or {}
        lines = [
            f"📋 Plan all enabled units in '{data.get('env', 'dev')}': "
            f"{counts.get('add', 0)} to add, {counts.get('change', 0)} to change, "
            f"{counts.get('destroy', 0)} to destroy"
            + (f", {counts.get('replace', 0)} to replace" if counts.get("replace") else "")
        ]
        for u_plan in data.get("units") or []:
            lines.append(_format_single_plan(u_plan))
        return "\n".join(lines)
    return _format_single_plan(data)


def _format_apply(data: dict[str, Any]) -> str:
    if data.get("local_state_guard"):
        return f"⛔ {data.get('reason')}"
    lines = [_format_single_plan(data)]
    if data.get("refused"):
        lines.append(f"⛔ {data.get('reason')}")
    elif data.get("applied"):
        lines.append(f"✅ Applied {data.get('env')}/{data.get('unit')} ({data.get('apply_seconds', 0)}s)")
    return "\n".join(lines)


_ALLOW_LOCAL_STATE_HELP = (
    "apply with local Terraform state even though layer 0 already created the GCS state bucket "
    "(otherwise units other than shared/layer-0-cicd exit 2 until `esmeralda state migrate`)"
)

_STEP_ICONS = {
    "applied": "✅", "planned": "📋", "built": "✅", "passed": "✅", "destroyed": "🧹", "dry-run": "📝",
    "refused": "⛔", "failed": "❌", "skipped": "⏭️", "pending": "⏸️",
}


def _format_deploy(data: dict[str, Any]) -> str:
    action = "Destroy" if data.get("destroy") else "Deploy"
    mode = " (dry run: plans only, nothing applied)" if data.get("dry_run") else ""
    lines = [f"🚀 {action} '{data.get('env')}'{mode}:"]
    for step in data.get("steps") or []:
        icon = _STEP_ICONS.get(step.get("status", ""), "•")
        label = step["step"] if step.get("kind") == "unit" else f"{step.get('kind')} {step['step']}"
        detail = ""
        if not step.get("local_state_guard") and (
            "counts" in step or step.get("status") in ("planned", "applied", "refused")
        ):
            c = step.get("counts") or {}
            detail = f"+{c.get('add', 0)} ~{c.get('change', 0)} -{c.get('destroy', 0)}"
            detail += f" ±{c['replace']}" if c.get("replace") else ""
        if step.get("would_refuse"):
            detail += "  ⚠️  destroy/replace: apply would refuse without --allow-destroy"
        if step.get("status") == "refused":
            detail += f"  {step.get('reason', '')}"
        if step.get("error"):
            detail += f"  {step['error']}"
        if step.get("reason") and step.get("status") == "skipped":
            detail += step["reason"]
        seconds = f" ({step['seconds']}s)" if step.get("seconds") is not None else ""
        lines.append(f"  {icon} {step.get('status', ''):<9} {label}{seconds}  {detail}".rstrip())
        for command in step.get("commands") or []:
            lines.append(f"      $ {command}")
        for image in step.get("images") or []:
            for command in image.get("commands") or []:
                lines.append(f"      $ {command}")
            if image.get("status") == "failed":
                lines.append(f"      ❌ {image['image']}: see {image.get('log')}")
        for resource in (step.get("resources") or []) if step.get("status") in ("planned", "refused") else []:
            lines.append(f"      {resource}")
    done = sum(1 for s in data.get("steps") or [] if s.get("status") not in ("pending", "skipped"))
    total = len(data.get("steps") or [])
    if data.get("ok"):
        lines.append(f"✅ {action} {'plan ' if data.get('dry_run') else ''}finished: {done}/{total} step(s).")
    else:
        lines.append(f"❌ {action} stopped at step {done}/{total}; later steps did not run.")
    return "\n".join(lines)


def _format_build(data: dict[str, Any]) -> str:
    if data.get("target") == "package":
        if data.get("dry_run"):
            return "\n".join(f"$ {c}" for c in data.get("commands") or [])
        lines = [f"📦 {name}" for name in data.get("files") or []]
        lines += [f"⛔ {p}" for p in data.get("problems") or []]
        if data.get("ok"):
            lines.append(f"✅ Verified wheel contents: {data.get('wheel')}")
        return "\n".join(lines)
    lines = [
        f"🏗️  Build {data.get('target')} (:{data.get('tag')}, :{data.get('sha_tag')})"
        + (" (dry run)" if data.get("dry_run") else "")
    ]
    if data.get("tests") == "failed":
        lines.append("❌ Tests failed: no image was built.")
    for image in data.get("images") or []:
        icon = _STEP_ICONS.get(image.get("status", ""), "•")
        timing = f" ({image['seconds']}s, log {image['log']})" if "log" in image else ""
        lines.append(f"  {icon} {image['image']}{timing}")
        for command in image.get("commands") or []:
            lines.append(f"      $ {command}")
        if image.get("status") == "failed":
            lines.append(f"      {image.get('error') or image.get('failed_command', '')}")
            lines.extend(f"      | {line}" for line in image.get("tail") or [])
    if not data.get("dry_run"):
        lines.append("✅ All images built and pushed!" if data.get("ok") else "❌ Build failed.")
    return "\n".join(lines)


def _format_lock_check(data: dict[str, Any]) -> str:
    icons = {"ok": "✅", "skipped": "⚠️ ", "stale": "❌", "error": "❌"}
    return f"{icons.get(data.get('status', ''), '•')} {data.get('detail', '')}"


def _format_lock(data: dict[str, Any]) -> str:
    if data.get("dry_run"):
        lines = [f"📝 Files sent to Cloud Build: {', '.join(data.get('files') or [])}"]
        if data.get("note"):
            lines.append(f"⚠️  {data['note']}")
        lines.append("cloudbuild.yaml:")
        lines += [f"  {line}" for line in data.get("cloudbuild_yaml", "").splitlines()]
        lines += [f"$ {cmd}" for cmd in data.get("commands") or []]
        return "\n".join(lines)
    if data.get("error"):
        return f"❌ {data['error']}"
    lines = []
    if data.get("check"):
        lines.append(_format_lock_check(data["check"]))
    if data.get("exit_code"):
        lines.append("❌ The new uv.lock does not pass the offline check: review it (git diff uv.lock).")
    elif data.get("changed"):
        lines.append("✅ uv.lock updated. Review it (git diff uv.lock) and commit it.")
    else:
        lines.append("✅ uv.lock was already up to date.")
    return "\n".join(lines)


def _format_provider_lock_check(data: dict[str, Any]) -> str:
    icon = "✅" if data.get("status") == "ok" else "❌"
    return "\n".join([f"{icon} {data.get('detail', '')}", *(f"   • {p}" for p in data.get("problems") or [])])


def _format_provider_lock(data: dict[str, Any]) -> str:
    lines = [_format_provider_lock_check(data.get("check") or {})]
    if data.get("changed"):
        lines.append(f"✅ {data.get('lock')} updated. Review it (git diff), plan every unit, and commit it.")
    else:
        lines.append(f"✅ {data.get('lock')} was already up to date.")
    return "\n".join(lines)


def _format_verify(data: dict[str, Any]) -> str:
    lines = [f"🔎 Verify '{data.get('env', 'dev')}':"]
    for step in data.get("steps") or []:
        icon = ("⚠️ " if step.get("warning") else "✅") if step.get("passed") else "❌"
        lines.append(f"  {icon} {step.get('step', ''):<28} ({step.get('seconds', 0)}s)  {step.get('detail', '')}")
    verdict = "✅ Verification passed." if data.get("passed") else "❌ Verification failed."
    lines.append(verdict)
    return "\n".join(lines)


def _format_logs(data: dict[str, Any]) -> str:
    lines = [
        f"📜 Logs for '{data.get('target') or data.get('agent')}' in '{data.get('env')}' "
        f"(since={data.get('since')}, severity{data.get('severity')}, returned={data.get('returned', 0)}):"
    ]
    entries = data.get("entries") or []
    if not entries:
        lines.append("  (no log entries)")
    for e in entries:
        cnt = f" (x{e['count']})" if e.get("count", 1) > 1 else ""
        lines.append(f"  [{e.get('time', '?')}] {e.get('severity', 'DEFAULT'):<8}{cnt} {e.get('message', '')}")
    return "\n".join(lines)


def _format_contracts(data: dict[str, Any]) -> str:
    lines = ["📐 Esmeralda Architectural Contracts:"]
    if "section" in data:
        sec = data["section"]
        lines.append(f"\n=== {sec} ===")
        val = data.get(sec)
        lines.append(val if isinstance(val, str) else json.dumps(val, indent=2))
        if "envs" in data:
            lines.append(f"envs: {json.dumps(data['envs'], indent=2)}")
        if "gateway_units" in data:
            lines.append(f"gateway_units: {json.dumps(data['gateway_units'], indent=2)}")
        return "\n".join(lines)

    for key in ("entrypoint", "gateway_adapter", "env_yaml", "agent_card"):
        val = data.get(key)
        if val:
            lines.append(f"\n=== {key} ===")
            lines.append(val if isinstance(val, str) else json.dumps(val, indent=2))
    if envs := data.get("envs"):
        lines.append(f"\n=== envs ===\n{json.dumps(envs, indent=2)}")
    return "\n".join(lines)


def _format_guard(data: dict[str, Any]) -> str:
    if data.get("skipped"):
        return "⚠️  Sensitive-content scan skipped (SKIP_SENSITIVE_SCAN=1)."
    findings = data.get("findings") or []
    notes: list[str] = []
    for esc in data.get("escapes") or []:
        value = f" {esc['kind']}" if esc.get("value") else " (no identifier on the line)"
        notes.append(f"  • {esc['where']}: inline escape{value}: {esc.get('escape') or '(no reason given)'}")
    if notes:
        notes.insert(0, f"ℹ️  {len(notes)} reviewed inline escape(s) (guard allow comments):")
    if data.get("gitleaks") == "not installed":
        notes.append("ℹ️  gitleaks not on PATH: secret-entropy scan skipped (CI runs it).")
    for ident in data.get("identifiers") or []:
        notes.append(f"  ? {ident['count']:5d} {ident['kind']}: {ident['value']}")
    if not findings:
        passed = f"✅ Guard passed ({data.get('mode')} mode, {data.get('scanned_files', 0)} file(s) checked)."
        if "local_markers" in data and not data["local_markers"]:
            passed += (
                "\nℹ️  No local marker terms file configured "
                "(ESMERALDA_GUARD_TERMS_FILE or ~/.config/esmeralda/guard-terms.txt)."
            )
        return "\n".join([passed, *notes])
    lines = [
        f"⛔ Sensitive-content check failed ({len(findings)} finding(s) in {data.get('mode')} mode):"
    ]
    for f in findings:
        snippet = f"  [{f['snippet']}]" if f.get("snippet") else ""
        lines.append(f"  • {f.get('where')}: {f.get('rule')}{snippet}")
    if any("allowlist" in str(f.get("rule")) for f in findings):
        lines.append(
            "  → synthetic or public value? add it to contracts/guard-allowlist.yaml (reviewed); "
            "otherwise replace it with a placeholder."
        )
    return "\n".join(lines + notes)


def _format_catalog_show(
    data: dict[str, Any],
    *,
    fmt: str = "table",
    legend: bool = True,
    color: bool | None = None,
    limit: int | None = None,
    show_all: bool = False,
) -> str:
    from esmeralda.catalog.format import format_show

    return format_show(data, fmt=fmt, legend=legend, color=color, limit=limit, show_all=show_all)


def _format_provenance(prov: dict[str, Any]) -> list[str]:
    from esmeralda.catalog.format import format_provenance

    return format_provenance(prov)


def _format_catalog_inventory(data: dict[str, Any]) -> str:
    rows = data.get("inventory") or []
    lines = [f"📦 Discovered inventory '{data.get('env')}' ({len(rows)} entr{'y' if len(rows) == 1 else 'ies'}; "
             "never compiled, adopt with a deploy.registry pin):"]
    if not rows:
        lines.append("   (none)")
    for r in rows:
        extra = "".join(f" {k}={r[k]}" for k in ("owner_team", "runtime", "endpoint") if r.get(k))
        lines.append(f"🔎 {r['name']} ({r['kind']}) id={r.get('id') or '-'} from {r.get('source')}{extra}")
    return "\n".join(lines)


def _format_catalog_sources(data: dict[str, Any]) -> str:
    lines = [f"🧩 Catalog sources '{data.get('env')}' (merge order):"]
    for s in data.get("sources") or []:
        state = "enabled" if s.get("enabled") else "disabled"
        lines.append(f"• {s['name']} ({s['type']}, {state})")
        if s.get("error"):
            lines.append(f"   ❌ {s['error']}")
        if "paths" in s:
            lines.append(f"   paths: {', '.join(s['paths'])}")
        if s.get("snapshot"):
            status = s.get("snapshot_status")
            detail = {
                "ok": f"{s.get('entries')} entries, sha256 {str(s.get('sha256'))[:12]}",
                "missing": f"missing: run `{s.get('fetch')}`",
                "invalid": "invalid: " + "; ".join(s.get("problems") or []),
            }.get(status, status or "")
            lines.append(f"   snapshot: {s['snapshot']} ({detail}){' [optional]' if s.get('optional') else ''}")
        caps = s.get("capabilities")
        if isinstance(caps, str):
            lines.append(f"   may contribute: {caps}")
        elif caps is not None:
            shown = "; ".join(f"{sec}: {', '.join(paths)}" for sec, paths in caps.items()) or "nothing"
            lines.append(f"   may contribute: {shown}")
    return "\n".join(lines)


def _format_catalog_fetch(data: dict[str, Any]) -> str:
    rows = data.get("sources") or []
    mode = " (dry run, nothing written)" if data.get("dry_run") else ""
    if not rows:
        return f"ℹ️  No enabled snapshot source to fetch for '{data.get('env')}'."
    lines = [f"📥 Catalog fetch '{data.get('env')}'{mode}:"]
    for r in rows:
        verb = r["status"] if r.get("written") or r["status"] == "unchanged" else f"would be {r['status']}"
        lines.append(f"• {r['name']}: {r['snapshot']} {verb} ({r['entries']} entries, sha256 {r['sha256'][:12]})")
        for change in ("added", "removed", "changed"):
            if r.get(change):
                lines.append(f"   {change}: {', '.join(r[change])}")
    return "\n".join(lines)


def _format_catalog_diff(data: dict[str, Any]) -> str:
    findings = data.get("findings") or []
    scope = "live vs snapshot, snapshot vs files" if data.get("live") else "snapshot vs files"
    if not findings:
        return f"✅ No catalog drift for '{data.get('env')}' ({scope})."
    lines = [f"⚠️  {len(findings)} catalog finding(s) for '{data.get('env')}' ({scope}):"]
    for f in findings:
        lines.append(f"• [{f['kind']}] {f['subject']} ({f.get('source') or '-'}): {f['detail']}")
    return "\n".join(lines)


def _catalog_error(args: argparse.Namespace, exc: Exception, code: int) -> int:
    problems = getattr(exc, "problems", None) or [str(exc)]
    if getattr(args, "json", False):
        print(json.dumps({"ok": False, "errors": problems}, indent=2))
    else:
        print(f"❌ Catalog error ({len(problems)}):", file=sys.stderr)
        for p in problems:
            print(f"  • {p}", file=sys.stderr)
    return code


def _catalog_sources_cmd(args: argparse.Namespace, root: Path) -> int:
    """``catalog sources | fetch | diff``: exit 1 on an error, 2 when a live source is unreachable,
    3 when ``diff`` has findings."""
    from esmeralda.catalog import commands

    try:
        if args.catalog_cmd == "sources":
            data = commands.describe_sources(root, args.env)
            print(json.dumps(data, indent=2) if args.json else _format_catalog_sources(data))
            return 0
        if args.catalog_cmd == "fetch":
            data = commands.fetch_sources(root, args.env, args.source, dry_run=args.dry_run)
            print(json.dumps(data, indent=2) if args.json else _format_catalog_fetch(data))
            return 0
        data = commands.diff_catalog(root, args.env, live=args.live)
        print(json.dumps(data, indent=2) if args.json else _format_catalog_diff(data))
        return 3 if data["findings"] else 0
    except commands.SourceUnreachable as exc:
        return _catalog_error(args, exc, 2)
    except commands.CatalogError as exc:
        return _catalog_error(args, exc, 1)


def _print_warnings(resolved: Any) -> None:
    for warning in getattr(resolved, "warnings", None) or []:
        print(f"⚠️  {warning}", file=sys.stderr)
    for warning in getattr(resolved, "gateway_warnings", None) or []:
        print(f"⚠️  {warning}", file=sys.stderr)
    for f in getattr(resolved, "findings", None) or []:  # only present under label_mismatch: warn
        print(f"⚠️  [{f['kind']}] {f['source']}: {f['subject']}: {f['detail']}", file=sys.stderr)


def _catalog(args: argparse.Namespace) -> int:
    from esmeralda import catalog
    from esmeralda.ops import repo
    from esmeralda.ops.repo import OpsError

    try:
        root = _resolve_root(getattr(args, "repo", None))
        if args.catalog_cmd in ("sources", "fetch", "diff"):
            if args.env == "all":
                raise catalog.CatalogError(f"catalog {args.catalog_cmd} needs a single --env")
            return _catalog_sources_cmd(args, root)
        envs = catalog.resolver.environments(root) if args.env == "all" else [args.env]
        if args.catalog_cmd == "resolve":
            if args.check or args.write:
                code = 0
                for env in envs:
                    if args.write:
                        path = catalog.write_resolved(root, env)
                        print(f"✅ Wrote {path.relative_to(root).as_posix()}")
                    else:
                        ok, message = catalog.check_resolved(root, env)
                        print(("✅ " if ok else "❌ ") + message, file=sys.stdout if ok else sys.stderr)
                        code = code or (0 if ok else 1)
                return code
            if len(envs) != 1:
                raise catalog.CatalogError("--env all needs --write or --check")
            resolved = catalog.resolve(root, envs[0])
            _print_warnings(resolved)
            if args.format == "hcl":
                print(catalog.render_hcl(resolved), end="")
            elif args.format == "terraform":
                print(catalog.render_resolved_file(resolved), end="")
            else:
                print(json.dumps(resolved.document, indent=2))
            return 0

        if args.catalog_cmd == "show":
            if len(envs) != 1:
                raise catalog.CatalogError("catalog show needs a single --env")
            resolved = catalog.resolve(root, envs[0])
            _print_warnings(resolved)
            if args.inventory:
                data = {"env": resolved.env, "inventory": catalog.resolver.inventory_rows(resolved)}
                if args.provenance:
                    for row in data["inventory"]:
                        row["provenance"] = catalog.resolver.entry_provenance(resolved, "inventory", row["name"])
                print(json.dumps(data, indent=2) if args.json else _format_catalog_inventory(data))
                return 0
            try:
                ingress = repo.gateways_block(root, envs[0])
            except (OpsError, OSError):
                ingress = {}
            if args.limit is not None and args.limit < 0:
                raise catalog.CatalogError(f"--limit must be non-negative, got {args.limit}")
            if args.issues:
                from esmeralda.catalog.format import format_findings

                found = catalog.findings(
                    resolved,
                    target=args.target,
                    caller=args.caller,
                    ingress=ingress,
                    wide_open_threshold=args.wide_open_threshold,
                )
                filtered = found if args.issues == "all" else [f for f in found if f["kind"] == args.issues]
                if args.json:
                    payload: dict[str, Any] = {
                        "env": resolved.env,
                        "issue": args.issues,
                        "findings": filtered,
                    }
                    if args.target:
                        payload["target"] = args.target
                    if args.caller:
                        payload["caller"] = args.caller
                    print(json.dumps(payload, indent=2))
                else:
                    eff_limit = None if args.show_all else args.limit
                    print(
                        format_findings(
                            filtered,
                            env=resolved.env,
                            issue=args.issues,
                            target=args.target,
                            caller=args.caller,
                            limit=eff_limit,
                            show_all=args.show_all,
                        )
                    )
                return 0
            if not args.json and args.format == "dashboard" and (args.target or args.caller):
                raise catalog.CatalogError(
                    "--format dashboard cannot be combined with --target or --caller; "
                    "use --format table or --format tree"
                )
            data = catalog.show(resolved, target=args.target, caller=args.caller, ingress=ingress,
                                provenance=args.provenance)
            if args.json:
                print(json.dumps(data, indent=2))
            else:
                effective_fmt = args.format
                if effective_fmt is None:
                    effective_fmt = "table" if (args.target or args.caller or args.provenance) else "dashboard"
                if effective_fmt == "dashboard":
                    from esmeralda.catalog.format import format_dashboard

                    found = catalog.findings(
                        resolved,
                        ingress=ingress,
                        wide_open_threshold=args.wide_open_threshold,
                        shown=data,
                    )
                    print(
                        format_dashboard(
                            data,
                            findings_list=found,
                            teams=resolved.teams,
                            targets_raw=resolved.targets,
                            wide_open_threshold=args.wide_open_threshold,
                        )
                    )
                else:
                    eff_limit = None if (args.target or args.caller or args.show_all) else args.limit
                    print(
                        _format_catalog_show(
                            data,
                            fmt=effective_fmt,
                            legend=args.legend,
                            limit=eff_limit,
                            show_all=args.show_all,
                        )
                    )
            return 0
    except (catalog.CatalogError, OpsError, NotImplementedError) as exc:
        return _catalog_error(args, exc, 1 if args.catalog_cmd in ("sources", "fetch", "diff") else 2)
    return 0


def _format_apigee_status(data: dict[str, Any]) -> str:
    state = data.get("state", "unknown").upper()
    icon = {"AWAKE": "🟢", "ASLEEP": "🌙", "NOT_DEPLOYED": "⚪"}.get(state, "❓")
    lines = [
        f"{icon} Apigee ({data['env']}): {state}  ({data['billing_type']} / {data['environment_type']})",
        f"   org:         {data.get('org_id') or '-'}",
        f"   environment: {data.get('apigee_env_id') or '(none — paused)'}",
        f"   capabilities: {data.get('deployed_capabilities', 0)}/{len(data.get('capabilities') or [])} deployed",
    ]
    for cap in data.get("capabilities") or []:
        mark = "✔" if cap.get("deployed") else "·"
        count = cap.get("resources")
        detail = f"({count} resources)" if count is not None else ("(deployed)" if cap.get("deployed") else "(not deployed)")
        lines.append(f"     {mark} {cap['unit']} {detail}")
    if data.get("note"):
        lines.append(f"   {data['note']}")
    return "\n".join(lines)


def _format_apigee_action(data: dict[str, Any]) -> str:
    action = data.get("action", "apigee")
    prefix = "[dry-run] " if data.get("dry_run") else ""
    icon = "✅" if data.get("ok") else "❌"
    lines = [f"{icon} {prefix}apigee {action} ({data['env']}) — {data.get('seconds', 0)}s"]
    for step in data.get("steps") or []:
        st = step.get("status", "")
        mark = {"destroyed": "✔", "asleep": "🌙", "applied": "✔", "dry-run": "·", "skipped": "⏭"}.get(st, "❌")
        extra = ""
        if step.get("seconds") is not None:
            extra = f" ({step['seconds']}s)"
        lines.append(f"  {mark} {step['step']}: {st}{extra}")
        if step.get("reason"):
            lines.append(f"      {step['reason']}")
        if step.get("error"):
            lines.append(f"      {step['error']}")
    if data.get("note") and data.get("ok"):
        lines.append(f"\nℹ️  {data['note']}")
    return "\n".join(lines)


def _apigee(args: argparse.Namespace) -> int:
    from esmeralda.ops import apigee
    from esmeralda.ops.repo import OpsError

    try:
        root = _resolve_root(getattr(args, "repo", None))
        if args.apigee_cmd == "status":
            data = apigee.apigee_status(root, args.env)
            print(json.dumps(data, indent=2) if args.json else _format_apigee_status(data))
            return 0
        if args.apigee_cmd == "sleep":
            data = apigee.sleep(
                root,
                args.env,
                dry_run=args.dry_run,
                allow_prd=args.allow_prd,
                allow_local_state=args.allow_local_state,
                timeout=args.timeout,
            )
            print(json.dumps(data, indent=2) if args.json else _format_apigee_action(data))
            return int(data["exit_code"])
        if args.apigee_cmd == "wake":
            data = apigee.wake(
                root,
                args.env,
                dry_run=args.dry_run,
                allow_local_state=args.allow_local_state,
                timeout=args.timeout,
            )
            print(json.dumps(data, indent=2) if args.json else _format_apigee_action(data))
            return int(data["exit_code"])
        raise OpsError(f"Unknown apigee command: {args.apigee_cmd}")
    except OpsError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


def _ops_dispatch(args: argparse.Namespace) -> int:
    from esmeralda.ops import build, contracts, deploy, guard, infra, logs, release, repo, runtime
    from esmeralda.ops.repo import OpsError

    try:
        root = _resolve_root(getattr(args, "repo", None))
        if args.cmd == "status":
            unit_arg = getattr(args, "unit", None)
            if getattr(args, "output", None):
                if not unit_arg:
                    raise OpsError("--output needs --unit <unit>")
                resolved = infra.resolve_unit(root, args.env, unit_arg)
                value = repo.unit_state(root, args.env, resolved).outputs.get(args.output)
                if value is None:
                    print(f"❌ No output '{args.output}' for {args.env}/{resolved}", file=sys.stderr)
                    return 1
                print(value if isinstance(value, str) else json.dumps(value))
                return 0
            data = infra.status(root, args.env, unit_arg) if unit_arg else repo.status(root, args.env)
            print(json.dumps(data, indent=2) if args.json else _format_status(data))
            return 0

        if args.cmd == "deploy":
            steps = deploy.plan_steps(
                root,
                args.env,
                layers=args.layer,
                units=args.units,
                all_layers=args.all_layers,
                skip_build=args.skip_build,
                skip_verify=args.skip_verify_images,
            )
            options = deploy.Options(
                allow_destroy=args.allow_destroy,
                allow_local_state=args.allow_local_state,
                timeout=args.timeout,
                dry_run=args.dry_run,
                cicd_dir=args.cicd_dir,
                skip_tests=args.skip_tests,
                tag=args.tag,
            )
            data = deploy.deploy(root, args.env, steps, options)
            print(json.dumps(data, indent=2) if args.json else _format_deploy(data))
            return int(data["exit_code"])

        if args.cmd == "destroy":
            data = deploy.destroy(root, args.env, confirm=args.confirm, dry_run=args.dry_run, timeout=args.timeout)
            print(json.dumps(data, indent=2) if args.json else _format_deploy(data))
            return int(data["exit_code"])

        if args.cmd == "build":
            if not args.target and not args.verify:
                raise OpsError(
                    f"Specify what to build ({', '.join(build.TARGETS)} or an image: {', '.join(build.image_names())}) "
                    "or pass --verify"
                )
            code = 0
            if args.target == "package":
                data = build.build_package(root, dry_run=args.dry_run)
                print(json.dumps(data, indent=2) if args.json else _format_build(data))
                code = int(data["exit_code"])
            elif args.target:
                data = build.build_images(
                    root,
                    args.target,
                    tag=args.tag,
                    cicd_dir=args.cicd_dir,
                    skip_tests=args.skip_tests,
                    dry_run=args.dry_run,
                    timeout=args.timeout,
                    jobs=args.jobs,
                )
                print(json.dumps(data, indent=2) if args.json else _format_build(data))
                code = int(data["exit_code"])
            if args.verify and code == 0:
                if args.dry_run:
                    print(f"$ {' '.join(release.verify_images_cmd(args.env))}")
                else:
                    data = release.verify_images(
                        root, args.env, cicd_dir=args.cicd_dir, echo=None if args.json else print
                    )
                    if args.json:
                        print(json.dumps(data, indent=2))
                    code = int(data["exit_code"])
            return code

        if args.cmd == "release":
            if args.release_cmd == "promote":
                data = release.promote(
                    root,
                    version=args.version,
                    source=args.source,
                    verified=args.verified,
                    env=args.env,
                    dry_run=args.dry_run,
                    echo=(lambda line: print(line, file=sys.stderr)) if args.json else print,
                )
                if args.json:
                    print(json.dumps(data, indent=2))
                return int(data["exit_code"])
            data = release.status(root, args.env)
            print(json.dumps(data, indent=2) if args.json else release.format_status(data))
            return 0

        if args.cmd == "lock":
            from esmeralda.ops import lock

            if args.terraform:
                from esmeralda.ops import provider_lock

                if args.packages or args.dry_run:
                    raise OpsError("--terraform takes no packages and no --dry-run")
                if args.check:
                    data = provider_lock.check(root)
                    print(json.dumps(data, indent=2) if args.json else _format_provider_lock_check(data))
                    return 0 if data["status"] == "ok" else 1
                data = provider_lock.lock(root, timeout=args.timeout)
                print(json.dumps(data, indent=2) if args.json else _format_provider_lock(data))
                return int(data["exit_code"])
            if args.check:
                if args.packages:
                    raise OpsError("--check takes no packages")
                data = lock.check(root)
                print(json.dumps(data, indent=2) if args.json else _format_lock_check(data))
                return 0 if data["status"] in ("ok", "skipped") else 1
            data = lock.lock(root, args.packages, cicd_dir=args.cicd_dir, dry_run=args.dry_run, timeout=args.timeout)
            print(json.dumps(data, indent=2) if args.json else _format_lock(data))
            return int(data["exit_code"])

        if args.cmd == "doctor":
            data = repo.doctor(root, args.env)
            print(json.dumps(data, indent=2) if args.json else _format_doctor(data))
            return 0 if data.get("ok") else 1

        if args.cmd == "units":
            data = infra.list_units(root, args.env, layer=args.layer)
            print(json.dumps(data, indent=2) if args.json else _format_units(data))
            return 0

        if args.cmd == "plan":
            if not args.all_units and not args.unit:
                raise OpsError("Specify a <unit> or pass --all")
            target = "--all" if args.all_units else args.unit
            from esmeralda.ops import state

            if warning := state.local_state_warning(root, args.env, None if args.all_units else args.unit):
                print(warning, file=sys.stderr)
            data = infra.plan_unit(root, args.env, target, all_units=args.all_units)
            print(json.dumps(data, indent=2) if args.json else _format_plan(data))
            return 0

        if args.cmd == "apply":
            data = infra.apply_unit(
                root,
                args.env,
                args.unit,
                allow_destroy=args.allow_destroy,
                allow_local_state=args.allow_local_state,
                timeout=args.timeout,
            )
            print(json.dumps(data, indent=2) if args.json else _format_apply(data))
            return int(data.get("exit_code", 2 if data.get("refused") else 0))

        if args.cmd == "verify":
            scenario = getattr(args, "scenario", runtime.DEFAULT_VERIFY_SCENARIO)
            factory_flags_used = (
                getattr(args, "runtime", "auto") != "auto"
                or getattr(args, "team", None) is not None
                or bool(getattr(args, "keep_agent", False))
                or getattr(args, "auth", "auto") != "auto"
                or getattr(args, "hub_url", None) is not None
                or getattr(args, "state_repo", None) is not None
            )
            if scenario != "factory" and factory_flags_used:
                raise OpsError(
                    "--runtime, --team, --keep-agent, --auth, --hub-url and --state-repo require --scenario factory"
                )
            verify_kwargs: dict[str, Any] = {
                "scenario": scenario,
                "probe": args.probe,
                "skip_query": args.skip_query,
                "partner": getattr(args, "partner", False),
                "model_armor": getattr(args, "model_armor", False),
                "skip_catalog": getattr(args, "skip_catalog", False),
                "catalog_strict": getattr(args, "catalog_strict", False),
                "user_token": args.user_token,
                "gcloud_user_token": args.gcloud_user_token,
            }
            if scenario == "factory":
                verify_kwargs.update(
                    runtime=args.runtime,
                    team=args.team,
                    keep_agent=args.keep_agent,
                    auth=args.auth,
                    hub_url=args.hub_url,
                    state_repo=args.state_repo,
                )
            data = asyncio.run(runtime.verify(root, args.env, **verify_kwargs))
            print(json.dumps(data, indent=2) if args.json else _format_verify(data))
            return 0 if data.get("passed") else 1

        if args.cmd == "logs":
            data = logs.agent_logs(
                root,
                args.env,
                args.target,
                minutes=args.minutes,
                severity=args.severity,
                limit=args.limit,
            )
            print(json.dumps(data, indent=2) if args.json else _format_logs(data))
            return 0

        if args.cmd == "contracts":
            data = contracts.describe_contracts(root, section_name=args.section)
            print(json.dumps(data, indent=2) if args.json else _format_contracts(data))
            return 0

        if args.cmd == "guard":
            mode = "all" if args.all else ("diff" if args.diff else "staged")
            data = guard.run_guard(
                root,
                mode=mode,
                diff_range=args.diff,
                message_file=args.message_file,
                require_gitleaks=args.require_gitleaks,
                identifiers_report=args.identifiers_report,
            )
            print(json.dumps(data, indent=2) if args.json else _format_guard(data))
            return 0 if data.get("ok") else 1

        if args.cmd == "state":
            from esmeralda.ops import state

            if args.state_cmd == "status":
                data = state.state_status(root, env=args.env)
                print(json.dumps(data, indent=2) if args.json else state.format_status(data))
                return 0
            data = state.migrate(
                root,
                bucket=args.bucket,
                env=args.env,
                dry_run=args.dry_run,
                yes=args.yes,
                write_env=args.write_env,
                backup_dir=args.backup_dir,
                timeout=args.timeout,
            )
            print(json.dumps(data, indent=2) if args.json else state.format_migrate(data))
            return int(data["exit_code"])

    except OpsError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"❌ {exc}", file=sys.stderr)
        return 2
    return 0


def _factory_reconcile(args: argparse.Namespace, root: Path, ctx: Any) -> int:
    """``factory reconcile``: 0 no discrepancies, 3 discrepancies (errors raise to ``_factory``)."""
    from esmeralda.ops import factory, factory_reconcile
    from esmeralda.ops.repo import OpsError

    day = args.day or factory_reconcile.default_day()
    projects = factory.team_projects(factory.load_factory_projects(root, args.env), args.team)
    if args.usage_file:
        usage = factory_reconcile.load_json(args.usage_file)
    else:
        outputs, _ = factory._outputs(Path(args.state_repo).expanduser() if args.state_repo else root, args.env,
                                      factory.PROJECTS_UNIT)
        governance = str(outputs.get("governance_project_id") or "")
        if not governance:
            raise OpsError(f"no governance_project_id output for {args.env}: deploy layer-1-projects or use --usage-file")
        try:
            usage = factory_reconcile.query_usage(governance, f"esmeralda_telemetry_logs_{args.env}", day)
        except Exception as exc:  # noqa: BLE001 - credentials, HTTP and query errors alike
            raise OpsError(f"usage_events query failed: {exc}") from exc
    if args.hub_file:
        payload = factory_reconcile.load_json(args.hub_file)
        agents = factory_reconcile.agents_from_payload(payload)
        teams = {str(k): str(v) for k, v in (payload.get("project_teams") or {}).items()} if isinstance(payload, dict) else {}
    else:
        with _factory_connect(ctx, args) as client:
            teams = factory_reconcile.hub_project_teams(client, projects)
            agents = factory_reconcile.fetch_hub_agents(client, teams)
    data = factory_reconcile.report(day, usage, agents, teams)
    print(json.dumps(data, indent=2) if args.json else factory_reconcile.format_report(data))
    return 0 if data["ok"] else 3


def _factory_reconcile_scheduled(args: argparse.Namespace) -> int:
    """``factory reconcile --scheduled``: the daily Cloud Run job (no checkout, no state; see the module doc)."""
    from contextlib import contextmanager

    from esmeralda.ops import factory, factory_reconcile, repo

    @contextmanager
    def connect(hub_url: str, environ: dict[str, str]) -> Any:
        with factory.connect(factory.Context(env=args.env, hub_url=hub_url), "sa", environ=dict(environ)) as client:
            yield client

    environ = repo.tool_env()
    code, _ = factory_reconcile.run_scheduled(environ, args.day or factory_reconcile.default_day(), connect=connect)
    return code


def _factory_outcomes(args: argparse.Namespace) -> int:
    """``factory outcomes``: sync GitHub issue outcomes into BigQuery ``factory_issue_outcomes``."""
    from esmeralda.ops import factory, factory_outcomes, repo
    from esmeralda.ops.repo import OpsError

    environ = repo.tool_env()
    if getattr(args, "scheduled", False):
        code, _ = factory_outcomes.run_scheduled(environ, dry_run=args.dry_run)
        return code

    try:
        upstream_repo = factory_outcomes.validate_repo_slug(
            args.github_repo or environ.get("ESMERALDA_UPSTREAM_REPO") or factory_outcomes.DEFAULT_REPO
        )
        fork_repo = factory_outcomes.validate_repo_slug(args.fork_repo) if args.fork_repo else None
        governance = args.governance_project or environ.get(factory_outcomes.GOVERNANCE_PROJECT_VAR, "").strip()
        if not governance:
            try:
                root = _resolve_root(args.state_repo)
                outputs, _ = factory._outputs(root, args.env, factory.PROJECTS_UNIT)
                governance = str(outputs.get("governance_project_id") or "")
            except OpsError:
                governance = ""
        if not governance and not args.dry_run:
            raise OpsError(
                f"no governance_project_id output for {args.env}: deploy layer-1-projects, pass "
                "--governance-project, or use --dry-run"
            )
        dataset = args.dataset or f"esmeralda_telemetry_logs_{args.env}"
        usage_issues: dict[int, dict[str, Any]] = {}
        if governance:
            try:
                usage_issues = factory_outcomes.query_usage_issues(
                    governance, dataset, lookback_days=args.lookback_days
                )
            except Exception as exc:  # noqa: BLE001 - credentials, HTTP and query errors alike
                if not args.dry_run:
                    raise OpsError(f"usage_events query failed: {exc}") from exc
        gh = factory_outcomes.GitHubClient(token=factory_outcomes.github_token(environ))
        outcomes = factory_outcomes.collect_outcomes(
            upstream_repo,
            github=gh,
            fork_repo=fork_repo,
            usage_issues=usage_issues,
            issues=args.issue,
            default_team=args.team,
        )
        write_res = (
            {"written": 0, "skipped": True}
            if args.dry_run
            else factory_outcomes.upsert_outcomes(governance, dataset, outcomes)
        )
        data = {
            "env": args.env,
            "repo": upstream_repo,
            "fork_repo": fork_repo,
            "governance_project": governance or None,
            "dataset": dataset,
            "dry_run": args.dry_run,
            "issues": len(outcomes),
            "resolved": sum(1 for item in outcomes if item.resolved),
            "written": int(write_res.get("written") or 0),
            "outcomes": [item.to_row() for item in outcomes],
        }
        print(json.dumps(data, indent=2) if args.json else factory_outcomes.format_outcomes(data))
        return 0
    except (OpsError, ValueError, RuntimeError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"❌ {exc}", file=sys.stderr)
        return 2


def _factory_connect(ctx: Any, args: argparse.Namespace) -> Any:
    from esmeralda.ops import factory

    kw: dict[str, Any] = {}
    if getattr(args, "iap_audience", None):
        kw["iap_audience"] = args.iap_audience
    if getattr(args, "impersonate_sa", None):
        kw["impersonate_sa"] = args.impersonate_sa
    if getattr(args, "sa", None):
        kw["sa_email"] = args.sa
    return factory.connect(ctx, args.auth, **kw)


def _factory(args: argparse.Namespace) -> int:
    """``factory bootstrap | status | sync | start | reconcile | outcomes | logs | look | conversations | inspect``:
    exit 0 ok, 1 failures (sync, bootstrap) or nothing to look at (look), 2 error, 3 drift / discrepancies
    (status, reconcile)."""
    from esmeralda.ops import factory
    from esmeralda.ops.repo import OpsError
    from esmeralda.ops.scion_hub import HubError

    if args.factory_cmd == "reconcile" and getattr(args, "scheduled", False):
        return _factory_reconcile_scheduled(args)
    if args.factory_cmd == "outcomes":
        return _factory_outcomes(args)
    try:
        root = _resolve_root(getattr(args, "repo", None))
        ctx = factory.load_context(
            root, args.env, state_repo=args.state_repo, hub_url=getattr(args, "hub_url", None),
            vertex_project=getattr(args, "vertex_project", None),
            vertex_base_url=getattr(args, "vertex_base_url", None),
        )
        if args.factory_cmd in ("logs", "look", "keys", "conversations", "inspect"):
            return _factory_debug(args, root, ctx)
        if args.factory_cmd == "start" and args.dry_run:
            data = factory.start(
                root, ctx, None, team=args.team, agent=args.agent, issue=args.issue,
                task=args.task, role=args.role, dry_run=True,
                allow_shell_metachars=args.allow_shell_metachars,
            )
            print(json.dumps(data, indent=2) if args.json else factory.format_start(data))
            return 0
        if args.factory_cmd == "sync" and args.offline:
            data = factory.sync(root, ctx, None, team=args.team, dry_run=args.dry_run,
                                skill_version=args.skill_version)
            print(json.dumps(data, indent=2) if args.json else factory.format_sync(data))
            return 0
        if args.factory_cmd == "reconcile":
            return _factory_reconcile(args, root, ctx)
        with _factory_connect(ctx, args) as client:
            if args.factory_cmd == "bootstrap":
                from esmeralda.ops import factory_bootstrap

                data = factory_bootstrap.bootstrap(
                    root,
                    ctx,
                    client,
                    team=args.team,
                    dry_run=args.dry_run,
                    default_scratchpad=args.default_scratchpad,
                    reconciler_sa=args.reconciler_sa,
                    broker=args.broker,
                    set_default_broker=args.set_default_broker,
                    git_remote=args.git_remote or "",
                    skill_version=args.skill_version,
                )
                print(json.dumps(data, indent=2) if args.json else factory_bootstrap.format_bootstrap(data))
                return 1 if data["failed"] else 0
            if args.factory_cmd == "status":
                data = factory.status(root, ctx, client, team=args.team, skill_version=args.skill_version)
                print(json.dumps(data, indent=2) if args.json else factory.format_status(data))
                return 0 if data["in_sync"] else 3
            if args.factory_cmd == "sync":
                data = factory.sync(root, ctx, client, team=args.team, dry_run=args.dry_run,
                                    skill_version=args.skill_version)
                print(json.dumps(data, indent=2) if args.json else factory.format_sync(data))
                return 1 if data["failed"] else 0
            data = factory.start(
                root, ctx, client, team=args.team, agent=args.agent, issue=args.issue,
                task=args.task, role=args.role, timeout=args.timeout,
                allow_shell_metachars=args.allow_shell_metachars,
            )
            print(json.dumps(data, indent=2) if args.json else factory.format_start(data))
            return 0
    except (OpsError, HubError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"❌ {exc}", file=sys.stderr)
        return 2


def _factory_debug(args: argparse.Namespace, root: Path, ctx: Any) -> int:
    """``factory logs | look | keys | conversations | inspect`` (errors are handled by ``_factory``)."""
    from esmeralda.ops import factory_debug
    from esmeralda.ops.repo import OpsError

    def emit(data: dict, text: str) -> None:
        print(json.dumps(data, indent=2) if args.json else text)

    if args.factory_cmd == "inspect":
        if not args.json:
            print(f"🔎 Copying {args.agent}'s session and workspace from the hub VM (read only, may take a "
                  "minute or two)...", file=sys.stderr)
        data = factory_debug.inspect(root, ctx, args.agent, team=args.team, out=args.out,
                                     with_workspace=not args.no_workspace, last=args.last)
        emit(data, factory_debug.format_inspect(data))
        return 0
    slugs = factory_debug.project_slugs(root, ctx.env, args.team)
    with _factory_connect(ctx, args) as client:
        if args.factory_cmd == "logs":
            data = factory_debug.logs(client, slugs, args.agent, tail=args.tail)
            emit(data, factory_debug.format_logs(data))
            return 0
        if args.factory_cmd == "look":
            data = factory_debug.look(client, slugs, args.agent, lines=args.lines)
            emit(data, factory_debug.format_look(data))
            return 0 if data["output"] else 1
        if args.factory_cmd == "keys":
            preview = factory_debug.preview_key(client, slugs, args.agent, key=args.key, lines=args.lines)
            if not args.confirm:
                out = {k: v for k, v in preview.items() if k != "project_id"}
                emit(out, factory_debug.format_keys(out))
                return 0
            stream = sys.stderr if args.json else sys.stdout
            print(f"🖥️  Terminal of {preview['agent']['slug']} in project {preview['project']}", file=stream)
            print(preview["output"].rstrip() or "(terminal is empty)", file=stream)
            if not sys.stdin.isatty():
                raise OpsError(
                    "`esmeralda factory keys --confirm` requires an interactive terminal (no auto-approval)"
                )
            try:
                answer = input(f"\nSend key '{args.key}' to running agent '{preview['agent']['slug']}'? [y/N]: ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                cancelled = {k: v for k, v in preview.items() if k != "project_id"} | {"cancelled": True}
                if args.json:
                    print(json.dumps(cancelled, indent=2))
                else:
                    print(f"⏹️  Cancelled: nothing sent to '{preview['agent']['slug']}'.")
                return 1
            sent = factory_debug.send_key(client, preview)
            out = {k: v for k, v in sent.items() if k != "project_id"}
            if args.json:
                print(json.dumps(out, indent=2))
            else:
                print(f"✅ Sent key '{args.key}' to '{preview['agent']['slug']}'.")
            return 0
        data = factory_debug.conversations(client, slugs, args.agent, limit=args.limit)
        emit(data, factory_debug.format_conversations(data, full=args.full))
        return 0


def _positive_seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of seconds: {value!r}") from None
    if seconds <= 0:
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return seconds


def _add_common_ops_flags(subparser: argparse.ArgumentParser, *, with_env: bool = True) -> None:
    if with_env:
        subparser.add_argument("--env", default="dev", help="environment under infrastructure/live (default: dev)")
    subparser.add_argument("--repo", help="repository root (default: $ESMERALDA_REPO or git checkout root)")
    subparser.add_argument("--json", action="store_true", help="output machine-readable JSON")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="esmeralda", description="Esmeralda agent runtime & platform operations CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    run = sub.add_parser("run", help="container entrypoint: install the gateway CA, then exec the command")
    run.add_argument("command", nargs=argparse.REMAINDER)

    serve = sub.add_parser("serve", help="serve an agent: ADK API server or A2A server, from agent.yaml")
    serve.add_argument("--agent-dir", default=".", help="agent directory, with agent.yaml (default: .)")
    serve.add_argument("--host", default="0.0.0.0", help="bind address (default: 0.0.0.0)")
    serve.add_argument("--port", type=int, default=None, help="port (default: $PORT or 8080)")
    serve.add_argument("--local", action="store_true", help="apply local_env from agent.yaml (workstation runs)")
    serve.add_argument(
        "--local-mcp",
        action="store_true",
        help="workstation run (implies --local): start the agent's local MCP servers (agent.yaml local_env ports, "
        "127.0.0.1) and stop them when the server stops",
    )
    serve.add_argument("--web", action="store_true", help="ADK dev UI instead of the API server (ADK agents)")
    serve.add_argument("--otel-to-cloud", action="store_true", help="export traces and logs to Google Cloud")

    query = sub.add_parser("query", help="query an ADK or A2A agent (in-process, --url or --engine)")
    query.add_argument("message", help="the user message")
    query.add_argument("--agent-dir", default=".", help="agent directory, with agent.yaml (default: .)")
    target = query.add_mutually_exclusive_group()
    target.add_argument("--url", help="a running server, e.g. http://localhost:8080")
    target.add_argument("--engine", help="projects/P/locations/L/reasoningEngines/ID on Agent Runtime")
    target.add_argument(
        "--local-mcp",
        action="store_true",
        help="in-process run: start the agent's local MCP servers (agent.yaml local_env ports, 127.0.0.1), "
        "query, then stop them",
    )
    query.add_argument("--user", default="esmeralda-cli", help="user id (default: esmeralda-cli)")
    query.add_argument("--session", help="session id (ADK) or context id (A2A) to continue")
    query.add_argument("--caller", help="caller context as project/agent (default: <project>/esmeralda_cli)")
    query.add_argument(
        "--user-token",
        default=os.environ.get("ESMERALDA_USER_TOKEN"),
        help="end-user OAuth token forwarded as temp:user_auth_token / A2A metadata (default: $ESMERALDA_USER_TOKEN)",
    )
    query.add_argument("--timeout", type=float, default=300.0, help="HTTP timeout in seconds (default: 300)")
    query.add_argument("--fail-on-tool-error", action="store_true", help="exit non-zero if a tool call errored")
    query.add_argument("--verbose", "-v", action="store_true", help="print raw events and tracebacks")

    mcp = sub.add_parser("mcp", help="read-only MCP server (stdio) to operate this checkout")
    mcp.add_argument("--repo", help="repository root (default: $ESMERALDA_REPO, else the checkout containing cwd)")

    status = sub.add_parser(
        "status",
        help="show git branch/SHA, active worktrees, local state units, image tags/digests, and deployed outputs",
    )
    status.add_argument("--unit", help="optional unit path for its full (non-sensitive) outputs")
    status.add_argument("--output", metavar="NAME", help="with --unit: print just this output's raw value")
    _add_common_ops_flags(status, with_env=True)

    doctor = sub.add_parser(
        "doctor",
        help="preflight check (make preflight): required tools and versions, billing env var, ADC token, uv.lock, "
        "local state readability, and whether local state should move to the layer 0 GCS bucket",
    )
    _add_common_ops_flags(doctor, with_env=True)

    units = sub.add_parser(
        "units",
        help="list Terragrunt units, layer, dependencies, enabled/excluded status, and local state presence",
    )
    units.add_argument("--layer", type=int, choices=range(0, 6), help="filter by layer number (0..5)")
    _add_common_ops_flags(units, with_env=True)

    plan = sub.add_parser(
        "plan",
        help="run read-only terragrunt plan on a unit (or --all) and print a compact summary",
    )
    plan.add_argument(
        "unit",
        nargs="?",
        help="unit path or short name (e.g. layer-5-workloads/entrypoint or entrypoint)",
    )
    plan.add_argument("--all", action="store_true", dest="all_units", help="plan all enabled units in the environment")
    _add_common_ops_flags(plan, with_env=True)

    apply_p = sub.add_parser(
        "apply",
        help="plan a unit to a planfile, enforce the destroy guard, and apply the saved planfile",
    )
    apply_p.add_argument("unit", help="unit path or short name (e.g. layer-5-workloads/entrypoint or entrypoint)")
    apply_p.add_argument(
        "--allow-destroy",
        action="store_true",
        help="permit plans that destroy or replace resources (otherwise exits 2)",
    )
    apply_p.add_argument(
        "--allow-local-state",
        action="store_true",
        help=_ALLOW_LOCAL_STATE_HELP,
    )
    apply_p.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=900.0,
        help="seconds allowed for the plan and for the apply (default: 900); raise it for long provisioners",
    )
    _add_common_ops_flags(apply_p, with_env=True)

    deploy_p = sub.add_parser(
        "deploy",
        help="apply units, whole layers or the whole env in dependency order (destroy guard per unit, "
        "stops at the first failure)",
    )
    deploy_p.add_argument(
        "units",
        nargs="*",
        help="units (path or short name; shared/layer-0-cicd for layer 0), applied in dependency order",
    )
    deploy_p.add_argument(
        "--layer", type=int, action="append", choices=range(0, 6), metavar="N",
        help="deploy layer N (0..5; repeatable). Layer 5 = every enabled workload unit, iap-egress last, then the "
        "running-image check",
    )
    deploy_p.add_argument(
        "--all", action="store_true", dest="all_layers",
        help="layer 0 -> 1-3 -> 4 -> image builds -> layer 5 (as make deploy-all)",
    )
    deploy_p.add_argument("--allow-destroy", action="store_true", help="permit destroy/replace plans in every unit")
    deploy_p.add_argument("--allow-local-state", action="store_true", help=_ALLOW_LOCAL_STATE_HELP)
    deploy_p.add_argument(
        "--timeout", type=_positive_seconds, default=1800.0,
        help="seconds allowed for each unit's plan and apply (default: 1800)",
    )
    deploy_p.add_argument("--dry-run", action="store_true", help="plan each unit (read-only) and print build commands")
    deploy_p.add_argument("--skip-build", action="store_true", help="with --all: don't build images")
    deploy_p.add_argument(
        "--skip-tests", action="store_true", help="with --all: don't run the tests before agent builds"
    )
    deploy_p.add_argument(
        "--skip-verify-images", action="store_true", help="don't run the running-image check after layer 5"
    )
    deploy_p.add_argument("--tag", help="image tag for the --all builds (default: $BUILD_TAG or dev-latest)")
    deploy_p.add_argument(
        "--cicd-dir", help="layer-0 unit directory (default: this checkout, or the main checkout's for a worktree)"
    )
    _add_common_ops_flags(deploy_p, with_env=True)

    destroy_p = sub.add_parser(
        "destroy", help="destroy an env's layers 5 -> 1, unit by unit (never prd, never the shared layer 0)"
    )
    destroy_p.add_argument("--confirm", metavar="ENV", help="the environment name again, to confirm")
    destroy_p.add_argument("--dry-run", action="store_true", help="list what would be destroyed, in order")
    destroy_p.add_argument(
        "--timeout", type=_positive_seconds, default=1800.0, help="seconds allowed for each unit (default: 1800)"
    )
    _add_common_ops_flags(destroy_p, with_env=True)

    build_p = sub.add_parser(
        "build",
        help="build images with Cloud Build in the shared CI/CD project (agents, services, images, one image), "
        "the esmeralda-platform package, or --verify running images",
    )
    build_p.add_argument(
        "target", nargs="?",
        help="agents | services | images | package | an image (e.g. orders, support-assistant)",
    )
    build_p.add_argument("--tag", help="mutable tag (default: $BUILD_TAG or dev-latest); :dev-<gitsha> is always added")
    build_p.add_argument("--skip-tests", action="store_true", help="don't run the tests before agent builds")
    build_p.add_argument("--dry-run", action="store_true", help="print the commands instead of running them")
    build_p.add_argument(
        "--verify", action="store_true",
        help="check every layer-5 workload runs the expected digest (release/<env>.yaml, else its tag) for --env",
    )
    build_p.add_argument("--jobs", type=int, help="concurrent builds per batch (default: all of the batch)")
    build_p.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=3600.0,
        help="seconds allowed for each build command (default: 3600)",
    )
    build_p.add_argument(
        "--cicd-dir", help="layer-0 unit directory (default: this checkout, or the main checkout's for a worktree)"
    )
    _add_common_ops_flags(build_p, with_env=True)

    lock_p = sub.add_parser(
        "lock",
        help="regenerate uv.lock against public PyPI in Cloud Build (from your working copy), or --check it offline",
    )
    lock_p.add_argument(
        "packages", nargs="*", metavar="PKG", help="also upgrade these packages (NAME or NAME==VERSION)"
    )
    lock_p.add_argument(
        "--check", action="store_true",
        help="offline check only: fail if uv.lock is out of date with the pyproject.toml files (no Cloud Build)",
    )
    lock_p.add_argument("--dry-run", action="store_true", help="print the files, Cloud Build config and commands")
    lock_p.add_argument(
        "--terraform", action="store_true",
        help="regenerate infrastructure/.terraform.lock.hcl from infrastructure/versions.yaml instead of uv.lock "
        "(registry, no state); with --check: offline check that the lock matches the pin",
    )
    lock_p.add_argument(
        "--timeout", type=_positive_seconds, default=1200.0, help="seconds allowed for the Cloud Build (default: 1200)"
    )
    lock_p.add_argument(
        "--cicd-dir", help="layer-0 unit directory (default: this checkout, or the main checkout's for a worktree)"
    )
    _add_common_ops_flags(lock_p, with_env=False)

    release_p = sub.add_parser("release", help="promote a verified dev build by digest, or show the release manifest")
    release_sub = release_p.add_subparsers(dest="release_cmd", required=True)
    rel_status = release_sub.add_parser("status", help="show release/<env>.yaml and the shared repositories")
    rel_status.add_argument("--env", default="prd", help="release environment (default: prd)")
    rel_status.add_argument("--repo", help="repository root (default: $ESMERALDA_REPO or git checkout root)")
    rel_status.add_argument("--json", action="store_true", help="output machine-readable JSON")
    rel_promote = release_sub.add_parser(
        "promote", help="copy every dev-<sha> image by digest to the release repository and write release/<env>.yaml"
    )
    rel_promote.add_argument("--version", required=True, help="release version, vX.Y.Z")
    rel_promote.add_argument("--source", required=True, help="immutable dev build tag, dev-<gitsha>")
    rel_promote.add_argument("--verified", help="date (YYYY-MM-DD) verify passed in dev on that build (default: today)")
    rel_promote.add_argument("--env", default="prd", help="release environment (default: prd)")
    rel_promote.add_argument(
        "--dry-run", action="store_true",
        help="resolve and check every digest and show what would change; copy nothing, write nothing",
    )
    rel_promote.add_argument("--repo", help="repository root (default: $ESMERALDA_REPO or git checkout root)")
    rel_promote.add_argument("--json", action="store_true", help="output machine-readable JSON (progress on stderr)")

    verify = sub.add_parser(
        "verify",
        help="run gateway conformance probes and remote specialist + orchestrator queries (or --partner checks)",
    )
    verify.add_argument(
        "--scenario",
        choices=["store", "factory", "all"],
        default="store",
        help="verification scenario: store (Garimpo, default), factory (Scion agent factory), or all",
    )
    verify.add_argument(
        "--runtime",
        choices=["auto", "vm", "gke"],
        default="auto",
        help="with --scenario factory: target runtime broker & principal check (auto, vm, or gke; default: auto)",
    )
    verify.add_argument(
        "--team",
        help="with --scenario factory: target team name or Scion project slug (default: esmeralda-contributors)",
    )
    verify.add_argument(
        "--keep-agent",
        action="store_true",
        help="with --scenario factory: keep the ephemeral smoke agent after verification for debugging",
    )
    verify.add_argument(
        "--auth",
        choices=["auto", "iap", "tunnel", "token", "sa"],
        default="auto",
        help="with --scenario factory: how to reach the Scion Hub (default: auto)",
    )
    verify.add_argument(
        "--hub-url",
        help="with --scenario factory: Scion Hub URL override (default: output hub_url of "
        "factories/scion-hub-gke when the GKE Hub is enabled, else factories/scion-hub)",
    )
    verify.add_argument(
        "--state-repo",
        help=(
            "with --scenario factory: checkout holding the Terraform state "
            "(default: this one, else the main checkout)"
        ),
    )
    verify.add_argument("--probe", help="filter gateway conformance check to a specific host or probe kind")
    verify.add_argument(
        "--skip-query",
        action="store_true",
        help="run gateway probes only, skipping remote agent queries",
    )
    verify.add_argument(
        "--partner",
        action="store_true",
        help="run Apigee partner front-door conformance probes from the test VM (tests/partner/probe.py)",
    )
    verify.add_argument(
        "--model-armor",
        action="store_true",
        help="run Model Armor checks: injection on model calls, gateway tools/call inspection, long-call regression",
    )
    verify.add_argument(
        "--skip-catalog",
        action="store_true",
        help="skip the catalog-drift step (catalog diff findings and live drift of enabled snapshot sources)",
    )
    verify.add_argument(
        "--catalog-strict",
        action="store_true",
        help="fail verify on any catalog-drift finding (default: policy.verify.catalog_drift, warn)",
    )
    _add_common_ops_flags(verify, with_env=True)
    verify.add_argument(
        "--user-token",
        help="end-user token for verification queries (default: $ESMERALDA_USER_TOKEN; prefer the environment to argv)",
    )
    verify.add_argument(
        "--gcloud-user-token",
        action="store_true",
        help="dev only: obtain a missing user token with gcloud auth print-identity-token (opt-in)",
    )

    logs_p = sub.add_parser(
        "logs",
        help="fetch recent Cloud Logging entries for an agent or MCP service (tracebacks collapsed, deduplicated)",
    )
    logs_p.add_argument("target", help="agent or MCP service name (e.g. support-assistant, orders)")
    logs_p.add_argument("--minutes", type=int, default=30, help="look-back window in minutes (default: 30)")
    logs_p.add_argument("--severity", default="DEFAULT", help="minimum log severity (default: DEFAULT)")
    logs_p.add_argument("--limit", type=int, default=50, help="maximum distinct entries (default: 50)")
    _add_common_ops_flags(logs_p, with_env=True)

    contracts_p = sub.add_parser(
        "contracts",
        help="print architectural contracts (entrypoint, gateway_adapter, agent_card, env_yaml)",
    )
    contracts_p.add_argument(
        "--section",
        default="all",
        choices=["all", "entrypoint", "gateway_adapter", "agent_card", "env_yaml"],
        help="contract section to display (default: all)",
    )
    _add_common_ops_flags(contracts_p, with_env=False)

    guard_p = sub.add_parser(
        "guard",
        help="scan staged changes, a diff range, or all tracked files for secrets and forbidden internal strings",
    )
    guard_mode = guard_p.add_mutually_exclusive_group()
    guard_mode.add_argument("--staged", action="store_true", help="scan staged git changes (default)")
    guard_mode.add_argument("--diff", metavar="RANGE", help="scan a git diff range (e.g. origin/main...HEAD)")
    guard_mode.add_argument("--all", action="store_true", help="scan all tracked files in the repository")
    guard_mode.add_argument("--message-file", help="scan a commit message file")
    guard_p.add_argument(
        "--require-gitleaks", action="store_true", help="fail when gitleaks is not on PATH (CI); default: skip it"
    )
    guard_p.add_argument(
        "--identifiers-report",
        action="store_true",
        help="also list every identifier not on contracts/guard-allowlist.yaml with its count (calibration)",
    )
    _add_common_ops_flags(guard_p, with_env=False)

    state_p = sub.add_parser(
        "state",
        help="inspect the active Terraform state backend (local vs GCS) and safely migrate local states to GCS",
    )
    state_sub = state_p.add_subparsers(dest="state_cmd", required=True)
    st_status = state_sub.add_parser(
        "status",
        help="show the active backend (local vs GCS), ESMERALDA_STATE_BUCKET status, and units with local state",
    )
    st_status.add_argument(
        "--env",
        default="all",
        help="environment to inspect: all (default), shared, dev, or prd",
    )
    _add_common_ops_flags(st_status, with_env=False)

    st_migrate = state_sub.add_parser(
        "migrate",
        help="back up .local_states outside the repo and migrate units to GCS via terragrunt init -migrate-state",
    )
    st_migrate.add_argument(
        "--bucket",
        help="target GCS state bucket (default: $ESMERALDA_STATE_BUCKET, else layer-0-cicd tfstate_bucket_name)",
    )
    st_migrate.add_argument(
        "--env",
        default="all",
        help="environment(s) to migrate: all (default: shared -> dev -> prd), shared, dev, or prd",
    )
    st_migrate.add_argument(
        "--dry-run",
        action="store_true",
        help="print the exact ordered migration plan and commands without making any changes",
    )
    st_migrate.add_argument(
        "--yes",
        action="store_true",
        help="confirm executing the backup and terragrunt init -migrate-state migration",
    )
    st_migrate.add_argument(
        "--write-env",
        action="store_true",
        help="after all units migrate, write ESMERALDA_STATE_BUCKET=<bucket> to ~/.config/esmeralda/env (chmod 600)",
    )
    st_migrate.add_argument(
        "--backup-dir",
        help=(
            "directory outside the repo for the pre-migration backup "
            "(default: ~/.config/esmeralda/state-backups/<UTC>)"
        ),
    )
    st_migrate.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=600.0,
        help="seconds allowed for each unit's terragrunt init command (default: 600)",
    )
    _add_common_ops_flags(st_migrate, with_env=False)

    apigee_p = sub.add_parser(
        "apigee",
        help="pause or resume Apigee PAYG environment billing (status, sleep, wake) while keeping org & instance intact",
    )
    apigee_sub = apigee_p.add_subparsers(dest="apigee_cmd", required=True)
    ap_status = apigee_sub.add_parser(
        "status",
        help="show whether the Apigee environment is awake, asleep, or not deployed",
    )
    _add_common_ops_flags(ap_status, with_env=True)

    ap_sleep = apigee_sub.add_parser(
        "sleep",
        help="pause hourly Apigee PAYG billing: destroy capability proxies and remove only the Apigee environment "
        "(keeps org, runtime instance, KMS, PSC NEG, and API products intact)",
    )
    ap_sleep.add_argument("--dry-run", action="store_true", help="show steps and plan without destroying anything")
    ap_sleep.add_argument(
        "--allow-prd",
        action="store_true",
        help="explicitly permit sleeping prd (refused by default)",
    )
    ap_sleep.add_argument(
        "--allow-local-state",
        action="store_true",
        help="override the local-state guard when the env uses local state despite a GCS bucket",
    )
    ap_sleep.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=900.0,
        help="seconds allowed per Terragrunt command (default: 900)",
    )
    _add_common_ops_flags(ap_sleep, with_env=True)

    ap_wake = apigee_sub.add_parser(
        "wake",
        help="resume Apigee: recreate the Apigee environment and re-apply enabled capability units (~2-4 min)",
    )
    ap_wake.add_argument("--dry-run", action="store_true", help="plan platform and capability units without applying")
    ap_wake.add_argument(
        "--allow-local-state",
        action="store_true",
        help="override the local-state guard when the env uses local state despite a GCS bucket",
    )
    ap_wake.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=900.0,
        help="seconds allowed per Terragrunt command (default: 900)",
    )
    _add_common_ops_flags(ap_wake, with_env=True)

    catalog_p = sub.add_parser(
        "catalog",
        help="resolve, compile and inspect the catalog (catalog/: teams, callers, targets, policy)",
    )
    catalog_sub = catalog_p.add_subparsers(dest="catalog_cmd", required=True)
    resolve_p = catalog_sub.add_parser(
        "resolve",
        help="merge catalog sources + environment overrides, validate, and print or write the result",
    )
    resolve_p.add_argument("--env", default="dev", help="catalog environment, or 'all' with --write/--check")
    resolve_p.add_argument(
        "--format",
        choices=["json", "hcl", "terraform"],
        default="json",
        help="json: full resolved catalog; hcl: the Terraform catalog map as HCL; terraform: the "
        "catalog/.resolved/<env>.json content (default: json)",
    )
    resolve_mode = resolve_p.add_mutually_exclusive_group()
    resolve_mode.add_argument("--write", action="store_true", help="write catalog/.resolved/<env>.json")
    resolve_mode.add_argument("--check", action="store_true", help="exit 1 if catalog/.resolved/<env>.json is stale")
    resolve_p.add_argument("--repo", help="repository root (default: $ESMERALDA_REPO or git checkout root)")
    show_p = catalog_sub.add_parser(
        "show",
        help="who can call each target, through which gateway, and who pays",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "Display an overview dashboard (default when unscoped), or each target in the resolved catalog "
            "with its deploy unit/endpoint, route, registry entry, status badges, and allowed callers "
            "(identity, route, paying team/cost centers). Use --format table|tree (or --target/--caller/"
            "--provenance) for target details."
        ),
        epilog=(
            "Fields and badges:\n"
            "  route / via      Catalog gateway (direct, apigee, agent_gateway) and deployed env.yaml\n"
            "                   entry-point backend (ingress). Prints one value when they match, or\n"
            "                   both highlighted when they differ.\n"
            "  registry         Agent Registry location for non-compiled targets: per-target caller list,\n"
            "                   adopted engine URLs, or layer-4 Google API entry (agents opt in via\n"
            "                   google_apis).\n"
            "  identity         workload (agent) = agent's own Agent Identity; service_account, group,\n"
            "                   apigee_app, federated (OIDC), or spiffe.\n"
            "  policy           unmapped_caller (deny|flag) and declared_mismatch (reject|bill_own_team)\n"
            "                   govern the in-process caller guard.\n"
            "  badges           [enforced] = compiled into IAM/gateway; [declared only] = not enforced;\n"
            "                   [example] / [not compiled] = illustrative only; [adopted from <src>]\n"
            "                   = merged via external source pin."
        ),
    )
    show_p.add_argument("--target", help="only this target")
    show_p.add_argument("--caller", help="only what this caller can call")
    show_p.add_argument(
        "--issues",
        choices=["not-enforced", "unused", "wide-open", "unattributed", "route-mismatch", "example", "all"],
        help="list catalog governance findings of this kind (or 'all')",
    )
    show_p.add_argument(
        "--wide-open-threshold",
        type=int,
        default=50,
        help="caller count above which a target is flagged as wide-open (default: 50)",
    )
    show_p.add_argument("--provenance", action="store_true",
                        help="also show where each entry and external field came from (and the teams with their "
                        "projects)")
    show_p.add_argument("--inventory", action="store_true",
                        help="show the discovered inventory (external entries no catalog file adopts; never compiled)")
    show_p.add_argument(
        "--format",
        choices=["dashboard", "table", "tree"],
        default=None,
        help="human output layout: bounded overview dashboard (default when unscoped), "
        "aligned callers table (default with --target/--caller/--provenance), or compact tree",
    )
    show_p.add_argument(
        "--limit",
        type=int,
        default=20,
        help="maximum rows shown in unscoped table/tree lists and --issues output (default: 20)",
    )
    show_p.add_argument(
        "--all",
        action="store_true",
        dest="show_all",
        help="show all rows in table/tree and --issues output without --limit truncation",
    )
    show_p.add_argument(
        "--legend",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="include the field and badge legend at the end (default: enabled; use --no-legend to omit)",
    )
    _add_common_ops_flags(show_p, with_env=True)
    sources_p = catalog_sub.add_parser(
        "sources", help="list catalog sources: type, enabled, capabilities, snapshot path, sha256 and entry count"
    )
    _add_common_ops_flags(sources_p, with_env=True)
    fetch_p = catalog_sub.add_parser(
        "fetch",
        help="read live catalog sources (network, read-only) into normalized snapshots under catalog/snapshots/",
    )
    fetch_p.add_argument("--source", required=True, help="source name in catalog/sources.yaml, or 'all' (enabled ones)")
    fetch_p.add_argument("--dry-run", action="store_true", help="show what would change, write nothing")
    _add_common_ops_flags(fetch_p, with_env=True)
    diff_p = catalog_sub.add_parser(
        "diff",
        help="drift findings: discovered entries, shadowed or overridden external values, label mismatches, "
        "missing snapshots (exit 3 when there are findings)",
    )
    diff_p.add_argument("--live", action="store_true",
                        help="also compare each live source with its snapshot, and list registry entries Esmeralda "
                        "registers that are missing live (network)")
    _add_common_ops_flags(diff_p, with_env=True)

    factory_p = sub.add_parser(
        "factory",
        help="agent factory Scion hub: zero-touch bootstrap, drift against the catalog (status), declarative sync, "
        "start one run, debugging (logs, look, conversations, inspect), and confirmed prompt unblock (keys)",
    )
    # Literal copies of esmeralda.ops.factory defaults (not imported here: it pulls in httpx); a test pins them.
    factory_defaults = {"base_url": "http://127.0.0.1:8787", "skill_version": "1.5.0"}
    factory_sub = factory_p.add_subparsers(dest="factory_cmd", required=True)
    f_bootstrap = factory_sub.add_parser(
        "bootstrap",
        help="idempotent zero-touch Scion Hub bootstrap from the catalog: project defaults, team projects, GCP SAs, "
        "reconciler project-viewer access, optional runtime broker attachment, catalog sync, and GitHub App checklist",
    )
    f_bootstrap.add_argument("--dry-run", action="store_true", help="show what would change, modify nothing on the hub")
    f_bootstrap.add_argument(
        "--default-scratchpad",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="set hub default_scratchpad (default: auto-disable when integrations.scion.gke.enabled is true)",
    )
    f_bootstrap.add_argument(
        "--reconciler-sa",
        help="reconciler service account email to grant project-viewer (default: factories/scion-reconcile output)",
    )
    f_bootstrap.add_argument(
        "--broker",
        help="online runtime broker name/slug to attach as a provider on every team project (e.g. scion-gke-broker)",
    )
    f_bootstrap.add_argument(
        "--set-default-broker",
        action="store_true",
        help="with --broker: also set the broker as each team project's default runtime broker",
    )
    f_bootstrap.add_argument(
        "--git-remote",
        help="optional git repository HTTPS URL used when creating missing team projects (workspaceMode: per-agent)",
    )
    f_status = factory_sub.add_parser(
        "status", help="hub health, team projects, and drift between the catalog and the hub (exit 3 on drift)"
    )
    f_sync = factory_sub.add_parser(
        "sync",
        help="publish templates, the esmeralda-rules skill, agent -> service account mapping, billed team and "
        "model gateway env vars to every team project (idempotent; never starts agents)",
    )
    f_sync.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    f_sync.add_argument(
        "--offline", action="store_true", help="with --dry-run: print the desired state without contacting the hub"
    )
    f_start = factory_sub.add_parser(
        "start", help="start one factory agent run in a team's project, as that team's service account for it"
    )
    f_start.add_argument("--agent", required=True, help="factory agent (catalog factory_agents), e.g. esmeralda-lead")
    f_start.add_argument("--issue", type=int, help="upstream issue number the run works on")
    f_start.add_argument("--task", help="task text (with --issue: extra instructions)")
    f_start.add_argument("--role", help="agent role (default: full for the lead, else the project default)")
    f_start.add_argument("--dry-run", action="store_true", help="print the run request, start nothing")
    f_start.add_argument(
        "--timeout",
        type=_positive_seconds,
        default=180.0,
        help="HTTP read timeout in seconds for POST /agents (default: 180, covers cold GKE node scale-up)",
    )
    f_start.add_argument(
        "--allow-shell-metachars",
        action="store_true",
        help="human-only override: permit backticks, $(, or ${ in --task text (rejected by default as defense in depth)",
    )
    f_reconcile = factory_sub.add_parser(
        "reconcile",
        help="check a day's recorded run origin (usage records: root/parent run, project, payer, initiator, origin) "
        "against the hub's agents and ancestry (read only; exit 3 on discrepancies)",
    )
    f_reconcile.add_argument("--day", help="UTC day to check, YYYY-MM-DD (default: yesterday)")
    f_reconcile.add_argument(
        "--hub-file", help="hub agents from a file (a GET /api/v1/agents export) instead of the live hub"
    )
    f_reconcile.add_argument(
        "--usage-file", help="usage rows from a file (JSON list of usage_events run rows) instead of BigQuery"
    )
    f_reconcile.add_argument(
        "--scheduled", action="store_true",
        help="the daily job's mode: no checkout or state, inputs from ESMERALDA_* env vars, the hub through IAP as "
        "ESMERALDA_FACTORY_HUB_SA (--auth sa), one structured log line; exit 0 when the check ran, 2 when it failed",
    )
    for f_p in (f_bootstrap, f_status, f_sync, f_start, f_reconcile):
        f_p.add_argument(
            "--team", required=f_p is f_start,
            help="only this team's Scion project (team name or project slug)" if f_p is not f_start
            else "paying team (its Scion project, catalog factory.scion_project)",
        )
        f_p.add_argument(
            "--auth", choices=["auto", "iap", "tunnel", "token", "sa"], default="auto",
            help="how to reach the IAP-protected hub: iap (you, via Proxy-Authorization and a programmatic IAP OAuth "
            "client), tunnel (IAP SSH tunnel + ESMERALDA_SCION_HUB_TOKEN), token (--hub-url + token), sa (IAP as "
            "ESMERALDA_FACTORY_HUB_SA); auto: iap if configured, else tunnel, else sa",
        )
        f_p.add_argument(
            "--iap-audience",
            help="programmatic IAP OAuth Client ID audience for --auth iap (default: ESMERALDA_FACTORY_IAP_CLIENT_ID "
            "or ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID)",
        )
        f_p.add_argument(
            "--impersonate-sa",
            help="service account to impersonate for --auth iap with gcloud print-identity-token "
            "(default: ESMERALDA_FACTORY_IAP_IMPERSONATE_SA)",
        )
        f_p.add_argument(
            "--sa",
            help="service account email for --auth sa (default: ESMERALDA_FACTORY_HUB_SA, else "
            "output factory_admin_sa_email of the active hub unit: factories/scion-hub-gke when the GKE Hub "
            "is enabled, else factories/scion-hub)",
        )
        f_p.add_argument(
            "--hub-url",
            help="hub URL (default: output hub_url of the active hub unit: factories/scion-hub-gke when the "
            "GKE Hub is enabled, else factories/scion-hub)",
        )
        f_p.add_argument(
            "--state-repo", help="checkout holding the Terraform state (default: this one, else the main checkout)"
        )
        f_p.add_argument(
            "--vertex-project", help="GOOGLE_CLOUD_PROJECT for model calls (default: layer-1 cx_agents_project_id)"
        )
        f_p.add_argument(
            "--vertex-base-url", help=f"GOOGLE_VERTEX_BASE_URL (default: {factory_defaults['base_url']})"
        )
        f_p.add_argument("--skill-version", default=factory_defaults["skill_version"],
                         help=f"esmeralda-rules version to publish (default: {factory_defaults['skill_version']})")
        _add_common_ops_flags(f_p, with_env=True)

    f_outcomes = factory_sub.add_parser(
        "outcomes",
        help="sync GitHub issue resolution outcomes (fork PRs, merged upstream PRs, attempts) into BigQuery "
        "factory_issue_outcomes for vw_factory_cost_per_issue",
    )
    f_outcomes.add_argument("--env", default="dev", help="environment under infrastructure/live (default: dev)")
    f_outcomes.add_argument(
        "--repo", dest="github_repo",
        help="upstream GitHub repository owner/name (default: $ESMERALDA_UPSTREAM_REPO or google/esmeralda)",
    )
    f_outcomes.add_argument("--fork-repo", help="optional fork GitHub repository owner/name to scan for draft/fork PRs")
    f_outcomes.add_argument("--team", help="optional default paying team for rows without usage_events history")
    f_outcomes.add_argument(
        "--issue", type=int, action="append", help="specific upstream issue number to sync (repeatable)"
    )
    f_outcomes.add_argument(
        "--lookback-days", type=int, default=90, help="days of usage_events history to scan (default: 90)"
    )
    f_outcomes.add_argument("--governance-project", help="override BigQuery governance project ID")
    f_outcomes.add_argument("--dataset", help="override BigQuery dataset ID (default: esmeralda_telemetry_logs_<env>)")
    f_outcomes.add_argument(
        "--state-repo", help="checkout holding the Terraform state (default: this one, else the main checkout)"
    )
    f_outcomes.add_argument(
        "--dry-run", action="store_true", help="collect outcomes and print them without writing to BigQuery"
    )
    f_outcomes.add_argument(
        "--scheduled", action="store_true",
        help="daily job mode: no checkout or state, inputs from ESMERALDA_* env vars, one structured log line; "
        "exit 0 on success, 2 on failure",
    )
    f_outcomes.add_argument("--json", action="store_true", help="output machine-readable JSON")

    # debugging (read-only): no Scion CLI needed
    f_logs = factory_sub.add_parser("logs", help="an agent's agent.log through the hub (what `scion logs` reads)")
    f_logs.add_argument("--tail", type=int, default=100, help="lines from the end (default: 100; 0: all)")
    f_look = factory_sub.add_parser(
        "look", help="an agent's current terminal (what `scion look` shows); needs a running agent (exit 1 if not)"
    )
    f_look.add_argument("--lines", type=int, default=0, help="also this many lines of scrollback")
    f_keys = factory_sub.add_parser(
        "keys",
        help="show a running agent's terminal and (only with --confirm on a TTY) send one allowlisted keystroke "
        "(e.g. Enter) to answer an interactive confirmation prompt (no auto-approval)",
    )
    f_keys.add_argument(
        "--key",
        choices=("Enter", "Escape", "Up", "Down", "1", "2", "3"),
        default="Enter",
        help="allowlisted tmux key to send after confirmation (default: Enter)",
    )
    f_keys.add_argument(
        "--lines",
        type=int,
        default=40,
        help="scrollback lines to display before confirming (default: 40)",
    )
    f_keys.add_argument(
        "--confirm",
        action="store_true",
        help="prompt interactively on a TTY to send --key after printing the pending terminal screen",
    )
    f_conv = factory_sub.add_parser(
        "conversations",
        help="the project's conversations and messages, your hub notifications, and each agent's initial task "
        "and creator (agents delegate through the task, not chat)",
    )
    f_conv.add_argument("--limit", type=int, default=20, help="messages per conversation (default: 20)")
    f_conv.add_argument("--full", action="store_true", help="do not shorten tasks and messages")
    f_inspect = factory_sub.add_parser(
        "inspect",
        help="post-mortem of a stopped agent over IAP SSH to the hub VM (read only: docker cp + docker logs): "
        "gemini-cli session history and workspace git state, copied outside the repository, plus a summary",
    )
    f_inspect.add_argument(
        "--out", help="directory for the copies (default: ~/.cache/esmeralda/factory-inspect/<agent>/<UTC time>)"
    )
    f_inspect.add_argument("--no-workspace", action="store_true",
                           help="skip the workspace git state (faster: the copy streams the whole workspace)")
    f_inspect.add_argument("--last", type=int, default=15, help="last N tool calls to show (default: 15)")
    for f_p in (f_logs, f_look, f_keys, f_conv, f_inspect):
        f_p.add_argument("agent", nargs="?" if f_p is f_conv else None,
                         help="agent slug, e.g. esmeralda-lead" + (" (default: every agent)" if f_p is f_conv else ""))
        f_p.add_argument("--team", help="team name or Scion project slug (default: every team project in the catalog)")
        if f_p is not f_inspect:
            f_p.add_argument(
                "--auth", choices=["auto", "iap", "tunnel", "token", "sa"], default="auto",
                help="how to reach the hub, as for `factory status` (default: auto)",
            )
            f_p.add_argument(
                "--iap-audience",
                help="programmatic IAP OAuth Client ID audience for --auth iap "
                "(default: ESMERALDA_FACTORY_IAP_CLIENT_ID or ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID)",
            )
            f_p.add_argument(
                "--impersonate-sa",
                help="service account to impersonate for --auth iap with gcloud print-identity-token "
                "(default: ESMERALDA_FACTORY_IAP_IMPERSONATE_SA)",
            )
            f_p.add_argument(
                "--sa",
                help="service account email for --auth sa (default: ESMERALDA_FACTORY_HUB_SA, else "
                "output factory_admin_sa_email of the active hub unit: factories/scion-hub-gke when the GKE Hub "
                "is enabled, else factories/scion-hub)",
            )
            f_p.add_argument(
                "--hub-url",
                help="hub URL (default: output hub_url of the active hub unit: factories/scion-hub-gke when the "
                "GKE Hub is enabled, else factories/scion-hub)",
            )
        f_p.add_argument(
            "--state-repo", help="checkout holding the Terraform state (default: this one, else the main checkout)"
        )
        _add_common_ops_flags(f_p, with_env=True)

    return parser


def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else argv
    try:
        args = _parser().parse_args(args_list)
    except SystemExit as exc:  # argparse exits on usage errors and --help
        return int(exc.code or 0)
    if args.cmd == "run":
        return _run(args.command)
    if args.cmd == "serve":
        return _serve(args)
    if args.cmd == "query":
        return _query(args)
    if args.cmd == "mcp":
        from esmeralda.ops import server

        return server.main(args.repo)
    if args.cmd == "apigee":
        return _apigee(args)
    if args.cmd == "catalog":
        return _catalog(args)
    if args.cmd == "factory":
        return _factory(args)
    return _ops_dispatch(args)


if __name__ == "__main__":
    sys.exit(main())
