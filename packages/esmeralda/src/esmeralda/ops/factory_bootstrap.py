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

"""``esmeralda factory bootstrap``: idempotent, zero-touch Scion Hub bootstrap from the catalog.

Automates every hub-side setup step that Scion exposes via REST APIs (verified against
``v0.4.0-preview.5``) using an admin identity (typically ``--auth iap``, which authenticates through
Cloud Run IAP as an interactive web session with ``Proxy-Authorization``):

1. **Project defaults**: disables ``default_scratchpad`` when GKE is enabled in ``env.yaml`` (or
   when ``--no-default-scratchpad`` is passed) via ``GET/PUT /api/v1/admin/project-defaults``.
2. **Team projects**: ensures every team project declared in ``catalog/.resolved/<env>.json``
   (``factory_projects``) exists on the hub via ``POST /api/v1/projects``.
3. **GCP Service Accounts**: registers and verifies every compiled ``(team x agent)`` service
   account (``fa-<team>-<agent>-<env>``) on its team project.
4. **Reconciler access**: when ``sa-factory-reconcile-<env>`` is configured (via
   ``factories/scion-reconcile`` output or ``--reconciler-sa``), ensures it holds the built-in
   least-privilege ``project-viewer`` role on every team project. If the account has not been
   auto-provisioned as a hub user yet, prints the one-line ``gcloud run jobs execute`` command.
5. **Runtime broker attachment**: when ``--broker <name>`` is passed and online on the hub,
   attaches it as a provider on every team project (``POST /api/v1/projects/{id}/providers``) and
   optionally sets it as the default runtime broker (``--set-default-broker`` via
   ``PATCH /api/v1/projects/{id}``).
6. **Catalog sync**: invokes :func:`esmeralda.ops.factory.sync` to reconcile env vars,
   ``ESMERALDA_BILLED_TEAM``, ``FACTORY_SA_*``, ``assign`` mode, ``esmeralda-rules``, and templates.
7. **External manual checklist**: inspects ``GET /api/v1/projects/{id}/github`` and reports the
   exact direct URL and one-step external OAuth action for any project missing a linked GitHub App
   installation.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from esmeralda.ops import factory
from esmeralda.ops.scion_hub import HubClient, HubError

RECONCILER_ROLE = "project-viewer"


def _step(name: str, status: str, detail: str, **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"step": name, "status": status, "detail": detail}
    row.update(extra)
    return row


def _reconcile_project_defaults(
    client: HubClient,
    ctx: factory.Context,
    *,
    default_scratchpad: bool | None,
    dry_run: bool,
) -> tuple[dict[str, Any], int]:
    """Step 1: hub-level project defaults (``default_scratchpad``)."""
    target = default_scratchpad if default_scratchpad is not None else (False if ctx.gke_enabled else None)
    if target is None:
        return _step("project_defaults", "skipped", "GKE disabled and --no-default-scratchpad not set"), 0
    try:
        current = client.get_project_defaults()
        have = current.get("default_scratchpad")
        if have is target:
            return _step("project_defaults", "in_sync", f"default_scratchpad={str(target).lower()}"), 0
        if dry_run:
            return _step(
                "project_defaults",
                "would_change",
                f"would set default_scratchpad={str(target).lower()} (currently {have})",
            ), 0
        updated = client.update_project_defaults(default_scratchpad=target)
        final = updated.get("default_scratchpad", target)
        return _step("project_defaults", "changed", f"set default_scratchpad={str(bool(final)).lower()}"), 0
    except HubError as exc:
        return _step("project_defaults", "failed", str(exc)), 1


def _reconcile_projects(
    client: HubClient,
    desired: factory.Desired,
    *,
    git_remote: str,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any] | None], int]:
    """Step 2: ensure every catalog team Scion project exists on the hub."""
    rows: list[dict[str, Any]] = []
    projects: dict[str, dict[str, Any] | None] = {}
    failed = 0
    workspace_mode = "per-agent" if git_remote else ""
    for slug, spec in desired.projects.items():
        try:
            existing = client.find_project(slug)
        except HubError as exc:
            rows.append(_step("project", "failed", str(exc), project=slug, team=spec.team))
            projects[slug] = None
            failed += 1
            continue
        if existing is not None:
            projects[slug] = existing
            rows.append(_step("project", "in_sync", f"exists (id {existing.get('id', '')})",
                              project=slug, team=spec.team, project_id=existing.get("id") or ""))
            continue
        if dry_run:
            projects[slug] = None
            extra = f" (gitRemote={git_remote}, workspaceMode={workspace_mode})" if git_remote else ""
            rows.append(_step("project", "would_create", f"would create project '{slug}'{extra}",
                              project=slug, team=spec.team))
            continue
        try:
            created = client.create_project(
                slug,
                slug=slug,
                git_remote=git_remote,
                workspace_mode=workspace_mode,
                labels={"esmeralda-team": spec.team},
            )
            projects[slug] = created
            rows.append(_step("project", "created", f"created project '{slug}' (id {created.get('id', '')})",
                              project=slug, team=spec.team, project_id=created.get("id") or ""))
        except HubError as exc:
            projects[slug] = None
            rows.append(_step("project", "failed", str(exc), project=slug, team=spec.team))
            failed += 1
    return rows, projects, failed


def _reconcile_service_accounts(
    client: HubClient,
    desired: factory.Desired,
    projects: dict[str, dict[str, Any] | None],
    ctx: factory.Context,
    *,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], int]:
    """Step 3: register and verify every compiled ``(team x agent)`` GCP service account."""
    rows: list[dict[str, Any]] = []
    failed = 0
    for slug, spec in desired.projects.items():
        project = projects.get(slug)
        if project is None:
            if dry_run:
                for agent, email in spec.service_accounts.items():
                    rows.append(_step("service_account", "would_register", f"would register and verify ({agent})",
                                      project=slug, email=email, agent=agent))
            else:
                rows.append(_step("service_account", "skipped", "project missing", project=slug))
            continue
        pid = project["id"]
        try:
            registered = {str(sa.get("email", "")).lower(): sa for sa in client.list_gcp_service_accounts(pid)}
        except HubError as exc:
            rows.append(_step("service_account", "failed", str(exc), project=slug))
            failed += 1
            continue
        for agent, email in spec.service_accounts.items():
            sa = registered.get(email.lower())
            if sa is not None and factory._verified(sa):
                rows.append(_step("service_account", "in_sync", f"registered and verified ({agent})",
                                  project=slug, email=email, agent=agent))
                continue
            if sa is None:
                if dry_run:
                    rows.append(_step("service_account", "would_register", f"would register and verify ({agent})",
                                      project=slug, email=email, agent=agent))
                    continue
                try:
                    done = factory._register(client, pid, email, ctx.factory_project, agent)
                    rows.append(_step("service_account", "registered", done, project=slug, email=email, agent=agent))
                except HubError as exc:
                    rows.append(_step("service_account", "failed", str(exc), project=slug, email=email, agent=agent))
                    failed += 1
                continue
            # Registered, not yet verified
            if dry_run:
                rows.append(_step("service_account", "would_verify", f"would verify ({agent})",
                                  project=slug, email=email, agent=agent))
                continue
            try:
                done = factory._verify(client, pid, sa)
                rows.append(_step("service_account", "verified", done, project=slug, email=email, agent=agent))
            except HubError as exc:
                rows.append(_step("service_account", "failed", str(exc), project=slug, email=email, agent=agent))
                failed += 1
    return rows, failed


def _reconciler_provision_command(ctx: factory.Context) -> str:
    job = ctx.reconcile_job or f"esmeralda-factory-reconcile-{ctx.env}"
    region = ctx.region or "<region>"
    project = ctx.governance_project or "<governance-project-id>"
    return f"gcloud run jobs execute {job} --region {region} --project {project} --wait"


def _reconcile_reconciler_access(
    client: HubClient,
    desired: factory.Desired,
    projects: dict[str, dict[str, Any] | None],
    ctx: factory.Context,
    *,
    reconciler_sa: str,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Step 4: ensure ``sa-factory-reconcile-<env>`` holds least-privilege ``project-viewer``."""
    email = reconciler_sa.strip()
    if not email:
        return [_step("reconciler_access", "skipped", "no reconciler service account configured")], [], 0
    try:
        user = client.find_user_by_email(email)
    except HubError as exc:
        return [_step("reconciler_access", "failed", str(exc), email=email)], [], 1

    if user is None:
        cmd = _reconciler_provision_command(ctx)
        detail = (
            f"hub user {email} has not been auto-provisioned yet; trigger the job once to create the user "
            f"via IAP, then re-run `esmeralda factory bootstrap --env {ctx.env}`"
        )
        manual = [{
            "kind": "reconciler-provision",
            "subject": email,
            "detail": detail,
            "command": cmd,
        }]
        return [_step("reconciler_access", "pending_user", detail, email=email, command=cmd)], manual, 0

    user_id = str(user.get("id") or "")
    try:
        role_id = client.find_role_id(RECONCILER_ROLE, scope_type="project")
    except HubError as exc:
        return [_step("reconciler_access", "failed", str(exc), email=email)], [], 1
    if not role_id:
        return [_step("reconciler_access", "failed", f"role {RECONCILER_ROLE!r} not found on hub", email=email)], [], 1

    rows: list[dict[str, Any]] = []
    failed = 0
    for slug in desired.projects:
        project = projects.get(slug)
        if project is None:
            if dry_run:
                rows.append(_step("reconciler_access", "would_grant",
                                  f"would grant {RECONCILER_ROLE} to {email}", project=slug, email=email))
            else:
                rows.append(_step("reconciler_access", "skipped", "project missing", project=slug, email=email))
            continue
        pid = project["id"]
        try:
            members = client.list_project_members(pid)
            already = any(
                m.get("principalType") == "user"
                and (str(m.get("principalId") or "") == user_id
                     or str(m.get("principalId") or "").lower() == email.lower())
                and (m.get("roleName") == RECONCILER_ROLE or m.get("roleDefinitionId") == role_id)
                for m in members
            )
            if already:
                rows.append(_step("reconciler_access", "in_sync", f"{email} holds {RECONCILER_ROLE}",
                                  project=slug, email=email))
                continue
            if dry_run:
                rows.append(_step("reconciler_access", "would_grant",
                                  f"would grant {RECONCILER_ROLE} to {email}", project=slug, email=email))
                continue
            client.add_project_member(pid, role_definition_id=role_id, principal_type="user", principal_id=user_id)
            rows.append(_step("reconciler_access", "granted", f"granted {RECONCILER_ROLE} to {email}",
                              project=slug, email=email))
        except HubError as exc:
            rows.append(_step("reconciler_access", "failed", str(exc), project=slug, email=email))
            failed += 1
    return rows, [], failed


def _find_broker(client: HubClient, broker_name: str) -> dict[str, Any] | None:
    target = broker_name.strip()
    brokers = client.list_runtime_brokers(name=target)
    for b in brokers:
        if target in (b.get("name"), b.get("slug"), b.get("id")):
            return b
    # Fall back to unfiltered listing in case the hub's ?name= filter matches display name only.
    for b in client.list_runtime_brokers():
        if target in (b.get("name"), b.get("slug"), b.get("id")):
            return b
    return None


def _reconcile_runtime_broker(
    client: HubClient,
    desired: factory.Desired,
    projects: dict[str, dict[str, Any] | None],
    *,
    broker_name: str,
    set_default_broker: bool,
    dry_run: bool,
) -> tuple[list[dict[str, Any]], int]:
    """Step 5: attach an online runtime broker as provider (and optionally set as default)."""
    name = broker_name.strip()
    if not name:
        return [_step("runtime_broker", "skipped", "no --broker specified")], 0
    try:
        broker = _find_broker(client, name)
    except HubError as exc:
        return [_step("runtime_broker", "failed", str(exc), broker=name)], 1

    if broker is None:
        return [_step("runtime_broker", "waiting", f"runtime broker '{name}' is not registered on the hub yet",
                      broker=name)], 0
    status = str(broker.get("status") or "").lower()
    if status != "online":
        return [_step("runtime_broker", "waiting",
                      f"runtime broker '{name}' is {status or 'unknown'} (must be online before attaching)",
                      broker=name, broker_id=broker.get("id") or "")], 0

    broker_id = str(broker["id"])
    rows: list[dict[str, Any]] = []
    failed = 0
    for slug in desired.projects:
        project = projects.get(slug)
        if project is None:
            if dry_run:
                detail = f"would attach broker '{name}'"
                if set_default_broker:
                    detail += " and set as default"
                rows.append(_step("runtime_broker", "would_attach", detail,
                                  project=slug, broker=name, broker_id=broker_id))
            else:
                rows.append(_step("runtime_broker", "skipped", "project missing", project=slug, broker=name))
            continue
        pid = project["id"]
        try:
            providers = client.list_project_providers(pid)
            attached = any(p.get("brokerId") == broker_id for p in providers)
            if attached:
                rows.append(_step("runtime_broker", "in_sync", f"broker '{name}' already attached",
                                  project=slug, broker=name, broker_id=broker_id))
            elif dry_run:
                rows.append(_step("runtime_broker", "would_attach", f"would attach broker '{name}' as provider",
                                  project=slug, broker=name, broker_id=broker_id))
            else:
                client.add_project_provider(pid, broker_id)
                rows.append(_step("runtime_broker", "attached", f"attached broker '{name}' as provider",
                                  project=slug, broker=name, broker_id=broker_id))

            if set_default_broker:
                current_default = str(project.get("defaultRuntimeBrokerId") or "")
                if current_default == broker_id:
                    rows.append(_step("default_broker", "in_sync", f"default broker is '{name}'",
                                      project=slug, broker=name, broker_id=broker_id))
                elif dry_run:
                    rows.append(_step("default_broker", "would_change", f"would set default broker to '{name}'",
                                      project=slug, broker=name, broker_id=broker_id))
                else:
                    client.set_project_default_broker(pid, broker_id)
                    rows.append(_step("default_broker", "changed", f"set default broker to '{name}'",
                                      project=slug, broker=name, broker_id=broker_id))
        except HubError as exc:
            rows.append(_step("runtime_broker", "failed", str(exc), project=slug, broker=name))
            failed += 1
    return rows, failed


def _reconcile_catalog_sync(
    root: Path,
    ctx: factory.Context,
    client: HubClient,
    desired: factory.Desired,
    projects: dict[str, dict[str, Any] | None],
    *,
    team: str | None,
    dry_run: bool,
    skill_version: str,
) -> tuple[dict[str, Any], int]:
    """Step 6: invoke ``factory.sync`` for existing projects (preview offline plan for dry-run new ones)."""
    existing_slugs = {slug for slug, p in projects.items() if p is not None}
    if not existing_slugs and dry_run:
        return {
            "env": ctx.env,
            "dry_run": True,
            "projects": [
                {"project": spec.slug, "team": spec.team, "pending_project_create": True,
                 "items": [], "desired": factory.offline_plan(desired, spec)}
                for spec in desired.projects.values()
            ],
            "failed": 0,
        }, 0

    sync_result = factory.sync(root, ctx, client, team=team, dry_run=dry_run, skill_version=skill_version)
    if dry_run:
        # Replace misleading `[manual] project-missing` entries for projects Step 2 would create.
        for proj_row in sync_result.get("projects") or []:
            slug = proj_row.get("project")
            if slug not in existing_slugs and slug in desired.projects:
                proj_row["pending_project_create"] = True
                proj_row["items"] = []
                proj_row["desired"] = factory.offline_plan(desired, desired.projects[slug])
    return sync_result, int(sync_result.get("failed") or 0)


def _check_github_app(
    client: HubClient,
    desired: factory.Desired,
    projects: dict[str, dict[str, Any] | None],
    ctx: factory.Context,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Step 7: read-only check of GitHub App installation binding per project."""
    rows: list[dict[str, Any]] = []
    manual: list[dict[str, Any]] = []
    hub_base = ctx.hub_url.rstrip("/")
    for slug in desired.projects:
        project = projects.get(slug)
        if project is None:
            url = f"{hub_base}/projects" if hub_base else ""
            detail = f"after project '{slug}' is created, bind its GitHub App installation in the Hub UI"
            rows.append(_step("github_app", "unlinked", detail, project=slug, url=url))
            manual.append({"kind": "github-app-bind", "project": slug, "url": url, "detail": detail})
            continue
        pid = project["id"]
        project_url = f"{hub_base}/projects/{pid}" if hub_base else f"/projects/{pid}"
        gh = factory._safe(lambda p=pid: client.get_project_github(p), {})
        app = gh.get("app") if isinstance(gh.get("app"), dict) else {}
        assoc = gh.get("association") if isinstance(gh.get("association"), dict) else {}
        inst_id = assoc.get("installation_id")
        authorized = bool(assoc.get("authorized"))
        if inst_id and (authorized or not assoc.get("error_code")):
            acct = assoc.get("account_login") or ""
            suffix = f" ({acct})" if acct else ""
            rows.append(_step("github_app", "linked", f"installation {inst_id}{suffix}",
                              project=slug, installation_id=inst_id, account_login=acct))
            continue
        if app and not app.get("configured", True):
            admin_url = f"{hub_base}/admin/server-config" if hub_base else "/admin/server-config"
            detail = (
                f"GitHub App is not configured on the hub yet; configure App ID + PEM at {admin_url}, "
                f"then bind an installation at {project_url}"
            )
            rows.append(_step("github_app", "unlinked", detail, project=slug, url=admin_url))
            manual.append({"kind": "github-app-configure", "project": slug, "url": admin_url,
                           "project_url": project_url, "detail": detail})
        else:
            install_url = str(app.get("installation_url") or "")
            detail = (
                f"bind the GitHub App installation on project '{slug}' via {project_url} "
                "(GitHub -> Bind installation)"
            )
            entry: dict[str, Any] = {"kind": "github-app-bind", "project": slug, "url": project_url, "detail": detail}
            if install_url:
                entry["installation_url"] = install_url
            rows.append(_step("github_app", "unlinked", detail, project=slug, url=project_url,
                              installation_url=install_url))
            manual.append(entry)
    return rows, manual


def bootstrap(
    root: Path,
    ctx: factory.Context,
    client: HubClient,
    *,
    team: str | None = None,
    dry_run: bool = False,
    default_scratchpad: bool | None = None,
    reconciler_sa: str | None = None,
    broker: str | None = None,
    set_default_broker: bool = False,
    git_remote: str = "",
    skill_version: str = factory.SKILL_VERSION,
) -> dict[str, Any]:
    """Run all 7 idempotent bootstrap steps against the Scion Hub."""
    desired = factory.desired_state(root, ctx, team=team, skill_version=skill_version)
    info = factory._hub_info(client)
    steps: list[dict[str, Any]] = []
    manual_steps: list[dict[str, Any]] = []
    failed = 0

    # 1. Hub-level project defaults
    s1, f1 = _reconcile_project_defaults(client, ctx, default_scratchpad=default_scratchpad, dry_run=dry_run)
    steps.append(s1)
    failed += f1

    # 2. Team projects
    s2, projects, f2 = _reconcile_projects(client, desired, git_remote=git_remote, dry_run=dry_run)
    steps.extend(s2)
    failed += f2

    # 3. GCP Service Accounts (register + verify)
    s3, f3 = _reconcile_service_accounts(client, desired, projects, ctx, dry_run=dry_run)
    steps.extend(s3)
    failed += f3

    # 4. Reconciler access (sa-factory-reconcile-<env> -> project-viewer)
    chosen_reconciler = (reconciler_sa if reconciler_sa is not None else ctx.reconciler_sa) or ""
    s4, m4, f4 = _reconcile_reconciler_access(
        client, desired, projects, ctx, reconciler_sa=chosen_reconciler, dry_run=dry_run
    )
    steps.extend(s4)
    manual_steps.extend(m4)
    failed += f4

    # 5. Runtime broker attachment (optional --broker / --set-default-broker)
    s5, f5 = _reconcile_runtime_broker(
        client, desired, projects, broker_name=broker or "", set_default_broker=set_default_broker, dry_run=dry_run
    )
    steps.extend(s5)
    failed += f5

    # 6. Catalog sync (templates, skills, env vars, billing, assign mode)
    sync_result, f6 = _reconcile_catalog_sync(
        root, ctx, client, desired, projects, team=team, dry_run=dry_run, skill_version=skill_version
    )
    failed += f6

    # 7. External manual checklist (GitHub App installation)
    s7, m7 = _check_github_app(client, desired, projects, ctx)
    steps.extend(s7)
    manual_steps.extend(m7)

    return {
        "env": ctx.env,
        "hub": {"url": ctx.hub_url, **info},
        "dry_run": dry_run,
        "steps": steps,
        "sync": sync_result,
        "manual_steps": manual_steps,
        "failed": failed,
        "ok": failed == 0,
    }


_ICONS = {
    "in_sync": "✅",
    "linked": "✅",
    "changed": "🔧",
    "created": "🔧",
    "registered": "🔧",
    "verified": "🔧",
    "granted": "🔧",
    "attached": "🔧",
    "would_change": "📝",
    "would_create": "📝",
    "would_register": "📝",
    "would_verify": "📝",
    "would_grant": "📝",
    "would_attach": "📝",
    "skipped": "⏭️ ",
    "waiting": "⏳",
    "pending_user": "⚠️ ",
    "unlinked": "⚠️ ",
    "failed": "❌",
}


def format_bootstrap(data: dict[str, Any]) -> str:
    mode = " (dry run, nothing changed)" if data.get("dry_run") else ""
    lines = [f"🚀 Factory hub bootstrap ({data['env']}){mode}", factory._hub_line(data)]
    for row in data.get("steps") or []:
        icon = _ICONS.get(row.get("status", ""), "•")
        scope = f" [{row['project']}]" if row.get("project") else ""
        subject = row.get("email") or row.get("broker") or ""
        subj_txt = f" {subject}" if subject else ""
        lines.append(f"  {icon} {row['step']}{scope}{subj_txt} ({row['status']}): {row['detail']}")

    sync_data = data.get("sync") or {}
    lines.append("Catalog sync:")
    for proj in sync_data.get("projects") or []:
        if proj.get("pending_project_create"):
            des = proj.get("desired") or {}
            lines.append(
                f"  📝 project {proj['project']}: would sync after creation "
                f"({len(des.get('env') or {})} env vars, {len(des.get('templates') or {})} templates, "
                f"skill {factory.SKILL_NAME})"
            )
            continue
        items = proj.get("items") or []
        if not items:
            lines.append(f"  ✅ project {proj['project']}: in sync")
            continue
        lines.append(f"  • project {proj['project']}:")
        for r in items:
            extra = f" → {r['done']}" if r.get("done") else (f" → {r['error']}" if r.get("error") else "")
            lines.append(f"     [{r['result']}] {r['kind']} {r['subject']}: {r['detail']}{extra}")

    manual = data.get("manual_steps") or []
    if manual:
        lines.append("Remaining external/manual action(s):")
        for m in manual:
            lines.append(f"  • [{m['kind']}] {m['detail']}")
            if m.get("command"):
                lines.append(f"      $ {m['command']}")
            if m.get("installation_url"):
                lines.append(f"      GitHub App install URL: {m['installation_url']}")
    else:
        lines.append("✅ No remaining manual steps.")

    if data.get("failed"):
        lines.append(f"❌ Bootstrap completed with {data['failed']} failure(s).")
    elif data.get("dry_run"):
        lines.append("Dry run complete; nothing was modified on the hub.")
    else:
        lines.append("✅ Bootstrap complete.")
    return "\n".join(lines)
