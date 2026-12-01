#!/usr/bin/env python3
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
"""Declarative, idempotent sync of Esmeralda's Scion factory config to a Hub.

Syncs project-scoped environment variables, the ``esmeralda-rules`` skill
(``apps/factory/agents/_shared/skills/``), one template per factory agent, and
the agent -> service account mapping:

- The agents come from the catalog: ``catalog/.resolved/<env>.json``
  ``factory_agents`` (declared by each owner team in
  ``catalog/teams/<team>/factory/<agent>.yaml``); each agent's template is its
  ``scion_template`` directory under ``apps/factory/agents/``.
- For every agent, a Hub project gets ``FACTORY_SA_<AGENT>`` (agent name upper
  case, dashes as underscores) = the email of the service account the agent runs
  as in that project: in a team's own Scion project (catalog
  ``factory_projects``, the billing boundary), the team's account for the agent
  (``fa-<team>-<agent>-<env>``, billed to the team); elsewhere the legacy
  per-agent account where one exists. The lead dispatches each child with
  ``--service-account "$FACTORY_SA_<AGENT>"``, so nobody picks service accounts
  by hand. Team projects also get ``ESMERALDA_BILLED_TEAM`` and
  ``ESMERALDA_BILLED_COST_CENTER``.
- Optionally (``--register-agent-sas``, cli mode) every service account of the
  project is registered and verified on it; the project default identity is
  only changed by ``--service-account``.

Supports two transport modes:
- ``cli`` (default): invokes the ``scion`` CLI.
- ``api``: calls the Scion Hub REST API directly using ``SCION_HUB_TOKEN`` from
  the environment (works with narrow-scoped User Access Tokens that grant
  ``skill:*`` and ``template:*``; publishing the agent -> SA env vars also needs
  project update rights).

This script NEVER starts any agents and NEVER hardcodes environment-specific
project IDs, service accounts, or credentials.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SCION_ROOT = SCRIPT_DIR.parent
REPO_ROOT = SCION_ROOT.parent.parent
AGENTS_DIR = REPO_ROOT / "apps" / "factory" / "agents"
SKILL_DIR = AGENTS_DIR / "_shared" / "skills" / "esmeralda-rules"
RESOLVED_DIR = REPO_ROOT / "catalog" / ".resolved"
# Template files that stay in the repository (offline checks), never uploaded to the Hub.
TEMPLATE_EXCLUDED_DIRS = ("tests",)
SA_EMAIL_RE = re.compile(r"^[^@]+@([^.]+)\.iam\.gserviceaccount\.com$")
ENV_KEY_RE = re.compile(r"[^A-Z0-9]")


def load_factory_agents(env: str, resolved_dir: Path = RESOLVED_DIR) -> dict[str, dict[str, Any]]:
    """The factory agents of ``env`` (``catalog/.resolved/<env>.json`` ``factory_agents``).

    Fails when the environment compiles no agent (the catalog's ``policy.factory.enabled`` is off)
    or when an agent's template directory is missing.
    """
    path = resolved_dir / f"{env}.json"
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found: run `esmeralda catalog resolve --env {env} --write`")
    agents = json.loads(path.read_text(encoding="utf-8")).get("factory_agents") or {}
    if not agents:
        raise ValueError(
            f"catalog/.resolved/{env}.json has no factory_agents: the catalog's policy.factory.enabled "
            f"is off for {env} (catalog/environments/{env}.yaml)"
        )
    for name, agent in agents.items():
        tpl = template_dir(agent)
        if not (tpl / "scion-agent.yaml").is_file():
            raise FileNotFoundError(f"factory agent {name}: missing template {tpl / 'scion-agent.yaml'}")
    return agents


def load_factory_projects(env: str, resolved_dir: Path = RESOLVED_DIR) -> dict[str, dict[str, Any]]:
    """The teams' Scion projects of ``env`` (``factory_projects``: slug -> team, default cost centre).

    One Scion project per team is the billing boundary: runs started in it are billed to the team.
    """
    path = resolved_dir / f"{env}.json"
    return json.loads(path.read_text(encoding="utf-8")).get("factory_projects") or {}


def template_dir(agent: dict[str, Any]) -> Path:
    """Repository directory of an agent's Scion template (its catalog ``scion_template``)."""
    return REPO_ROOT / agent["scion_template"]


def agent_env_var(name: str) -> str:
    """Hub project env var holding an agent's service account email: ``FACTORY_SA_<AGENT>``."""
    return "FACTORY_SA_" + ENV_KEY_RE.sub("_", name.upper())


def sa_email(account_id: str, factory_project: str) -> str:
    """Email of a factory service account (layer 3 creates them in the factory project)."""
    return f"{account_id}@{factory_project}.iam.gserviceaccount.com"


def project_service_accounts(
    project: str, projects: dict[str, dict[str, Any]], agents: dict[str, dict[str, Any]]
) -> dict[str, str]:
    """Agent -> service account id the agents of a Scion project run as.

    A team's project (catalog ``factory_projects``): the team's own account for each agent it may pay
    for (``fa-<team>-<agent>-<env>``), so the team pays for the whole run tree. Any other project: the
    legacy per-agent accounts of the first-release agents (billed to their owner teams).
    """
    if project in projects:
        return dict(sorted(projects[project]["agents"].items()))
    return {name: a["legacy_service_account_id"] for name, a in sorted(agents.items())
            if a.get("legacy_service_account_id")}


def agent_sa_mapping(service_accounts: dict[str, str], factory_project: str) -> dict[str, str]:
    """``FACTORY_SA_<AGENT>`` -> service account email, for every agent of the project."""
    return {agent_env_var(name): sa_email(sa, factory_project) for name, sa in sorted(service_accounts.items())}


def infer_gcp_project(sa_email: str) -> str:
    """Extract the GCP project ID from a standard GCP service account email."""
    match = SA_EMAIL_RE.match(sa_email.strip())
    if not match:
        raise ValueError(
            f"Cannot infer GCP project ID from service account {sa_email!r}; "
            "pass --sa-gcp-project explicitly."
        )
    return match.group(1)


def collect_directory_files(directory: Path, exclude_dirs: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Collect regular files under ``directory`` with size, sha256, and mode."""
    files: list[dict[str, Any]] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(directory).as_posix()
        if rel.split("/", 1)[0] in exclude_dirs:
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        mode = "0755" if os.access(path, os.X_OK) else "0644"
        files.append(
            {
                "path": rel,
                "size": len(data),
                "hash": f"sha256:{digest}",
                "mode": mode,
                "data": data,
            }
        )
    return files


def extract_skill_description(skill_md: Path) -> str:
    """Extract the ``description:`` field from SKILL.md YAML frontmatter."""
    text = skill_md.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip().strip('"').strip("'")
    return "Esmeralda factory engineering rules"


# ---------------------------------------------------------------------------
# Scion CLI helpers (--mode cli)
# ---------------------------------------------------------------------------


def run_scion(
    args: list[str],
    *,
    scion_bin: str,
    hub: str | None,
    dry_run: bool,
    capture: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run a scion CLI command with standard non-interactive flags."""
    cmd = [scion_bin, "--non-interactive"]
    if hub:
        cmd.extend(["--hub", hub])
    cmd.extend(args)

    rendered = " ".join(shlex.quote(part) for part in cmd)
    if dry_run:
        print(f"[dry-run] {rendered}")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    print(f"+ {rendered}")
    result = subprocess.run(
        cmd,
        text=True,
        capture_output=capture,
        check=False,
    )
    if check and result.returncode != 0:
        if capture:
            if result.stdout:
                print(result.stdout, end="", file=sys.stderr)
            if result.stderr:
                print(result.stderr, end="", file=sys.stderr)
        raise subprocess.CalledProcessError(
            result.returncode, cmd, output=result.stdout, stderr=result.stderr
        )
    return result


def parse_json_output(raw: str) -> Any:
    """Parse JSON from CLI stdout, returning None on empty/non-JSON output."""
    text = raw.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def sync_env_vars_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    vertex_project: str,
    vertex_location: str,
    vertex_base_url: str,
    extra_ca_certs: str,
    dry_run: bool,
) -> None:
    """Sync the llm-gateway environment variables onto the Scion project."""
    env_pairs: list[tuple[str, str]] = [
        ("GOOGLE_GENAI_USE_VERTEXAI", "true"),
        ("GOOGLE_VERTEX_BASE_URL", vertex_base_url),
        ("GOOGLE_CLOUD_PROJECT", vertex_project),
        ("GOOGLE_CLOUD_LOCATION", vertex_location),
    ]
    if extra_ca_certs:
        env_pairs.append(("NODE_EXTRA_CA_CERTS", extra_ca_certs))

    print("\n==> Syncing project environment variables")
    for key, value in env_pairs:
        run_scion(
            ["hub", "env", "set", f"--project={project}", f"{key}={value}"],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )


def ensure_no_github_token_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    dry_run: bool,
) -> None:
    """Remove project-scoped GITHUB_TOKEN secret if present (never prints values)."""
    print("\n==> Checking project secrets for GITHUB_TOKEN")
    if dry_run:
        run_scion(
            ["hub", "secret", "clear", f"--project={project}", "GITHUB_TOKEN"],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=True,
        )
        return

    listed = run_scion(
        ["hub", "secret", "list", f"--project={project}", "--format", "json"],
        scion_bin=scion_bin,
        hub=hub,
        dry_run=False,
        capture=True,
        check=False,
    )
    has_token = False
    parsed = parse_json_output(listed.stdout)
    if isinstance(parsed, list):
        has_token = any(
            (isinstance(item, dict) and item.get("key") == "GITHUB_TOKEN")
            or item == "GITHUB_TOKEN"
            for item in parsed
        )
    elif isinstance(parsed, dict):
        items = parsed.get("secrets") or parsed.get("items") or []
        has_token = any(
            isinstance(item, dict) and item.get("key") == "GITHUB_TOKEN"
            for item in items
        )
    elif "GITHUB_TOKEN" in listed.stdout:
        has_token = True

    if has_token:
        run_scion(
            ["hub", "secret", "clear", f"--project={project}", "GITHUB_TOKEN"],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=False,
        )
    else:
        print("  GITHUB_TOKEN is not set on project (read-only default OK).")


def sync_service_account_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    sa_email: str,
    sa_gcp_project: str,
    sa_display_name: str,
    dry_run: bool,
    set_default: bool = True,
) -> None:
    """Register the GCP SA on the project, verify it, and (by default) set it as assign-mode default."""
    print(f"\n==> Syncing project GCP service account {sa_email}" + (" (assign mode default)" if set_default else ""))
    existing_id: str | None = None

    if not dry_run:
        listed = run_scion(
            ["project", "service-accounts", "list", "--project", project, "--json"],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=False,
            capture=True,
            check=False,
        )
        parsed = parse_json_output(listed.stdout)
        records: list[dict[str, Any]] = []
        if isinstance(parsed, list):
            records = [r for r in parsed if isinstance(r, dict)]
        elif isinstance(parsed, dict):
            raw_list = (
                parsed.get("serviceAccounts")
                or parsed.get("service_accounts")
                or parsed.get("items")
                or []
            )
            records = [r for r in raw_list if isinstance(r, dict)]

        for rec in records:
            if str(rec.get("email", "")).lower() == sa_email.lower():
                existing_id = str(rec.get("id") or sa_email)
                break

    if existing_id is None:
        run_scion(
            [
                "project",
                "service-accounts",
                "add",
                sa_email,
                "--gcp-project",
                sa_gcp_project,
                "--name",
                sa_display_name,
                "--project",
                project,
            ],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )
        verify_target = sa_email
    else:
        print(f"  Service account {sa_email} already registered (id={existing_id}).")
        verify_target = existing_id

    run_scion(
        [
            "project",
            "service-accounts",
            "verify",
            verify_target,
            "--project",
            project,
        ],
        scion_bin=scion_bin,
        hub=hub,
        dry_run=dry_run,
    )
    if not set_default:
        return
    run_scion(
        [
            "project",
            "identity",
            "default",
            "set",
            sa_email,
            "--project",
            project,
        ],
        scion_bin=scion_bin,
        hub=hub,
        dry_run=dry_run,
    )


def sync_skill_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    skill_version: str,
    dry_run: bool,
) -> None:
    """Publish esmeralda-rules to project scope and auto-inject it on the project."""
    print("\n==> Syncing esmeralda-rules skill")
    if not (SKILL_DIR / "SKILL.md").is_file():
        raise FileNotFoundError(f"Missing skill definition: {SKILL_DIR / 'SKILL.md'}")

    already_published = False
    if not dry_run:
        versions = run_scion(
            [
                "skills",
                "versions",
                "esmeralda-rules",
                "--project",
                project,
                "--format",
                "json",
            ],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=False,
            capture=True,
            check=False,
        )
        if versions.returncode == 0:
            parsed = parse_json_output(versions.stdout)
            entries = (
                parsed
                if isinstance(parsed, list)
                else (parsed.get("versions", []) if isinstance(parsed, dict) else [])
            )
            already_published = any(
                isinstance(v, dict) and v.get("version") == skill_version
                for v in entries
            )

    if already_published:
        print(f"  Skill esmeralda-rules@{skill_version} already published; skipping publish.")
    else:
        run_scion(
            [
                "skills",
                "publish",
                str(SKILL_DIR),
                "--scope",
                "project",
                "--version",
                skill_version,
                "--project",
                project,
            ],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )

    skill_uri = "skill://project/esmeralda-rules"
    already_injected = False
    if not dry_run:
        injected = run_scion(
            ["project", "skills", "list", project],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=False,
            capture=True,
            check=False,
        )
        if injected.returncode == 0 and "esmeralda-rules" in injected.stdout:
            already_injected = True

    if already_injected:
        print(f"  Skill {skill_uri} already auto-injected on project {project}.")
    else:
        run_scion(
            ["project", "skills", "add", project, skill_uri],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )


def sync_templates_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    agents: dict[str, dict[str, Any]],
    dry_run: bool,
) -> None:
    """Sync one template per catalog factory agent to project scope."""
    print("\n==> Syncing factory agent templates")
    for name in sorted(agents):
        tpl_dir = template_dir(agents[name])
        run_scion(
            [
                "templates",
                "sync",
                str(tpl_dir),
                "--scope",
                "project",
                "--name",
                name,
                "--project",
                project,
            ],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )


def sync_agent_sa_env_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    mapping: dict[str, str],
    dry_run: bool,
) -> None:
    """Publish FACTORY_SA_<AGENT> = <agent SA email> on the Scion project (not secrets: SA emails)."""
    print("\n==> Syncing agent -> service account mapping (FACTORY_SA_*)")
    for key, email in mapping.items():
        run_scion(
            ["hub", "env", "set", f"--project={project}", f"{key}={email}"],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )


def sync_project_defaults_cli(
    *,
    scion_bin: str,
    hub: str | None,
    project: str,
    default_harness_config: str,
    dry_run: bool,
) -> None:
    """Set project default harness-config when requested."""
    if not default_harness_config:
        return
    print("\n==> Syncing project default harness-config")
    run_scion(
        [
            "project",
            "settings",
            "set",
            "defaultHarnessConfig",
            default_harness_config,
            "--project",
            project,
        ],
        scion_bin=scion_bin,
        hub=hub,
        dry_run=dry_run,
    )


# ---------------------------------------------------------------------------
# Scion Hub REST API helpers (--mode api)
# ---------------------------------------------------------------------------


class HubAPIClient:
    """Minimal stdlib HTTP client for Scion Hub REST endpoints."""

    def __init__(self, base_url: str, token: str, dry_run: bool = False) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self.dry_run = dry_run

    def request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if self.dry_run and method != "GET":
            print(f"[dry-run] {method} {url}")
            return {}
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Hub API {method} {path} failed with HTTP {exc.code}: {detail}"
            ) from exc

    def upload_file(
        self,
        target_url: str,
        method: str,
        extra_headers: dict[str, str] | None,
        content: bytes,
    ) -> None:
        url = (
            target_url
            if target_url.startswith(("http://", "https://"))
            else f"{self.base_url}{target_url}"
        )
        if self.dry_run:
            print(f"[dry-run] {method} {url} ({len(content)} bytes)")
            return
        headers = dict(extra_headers or {})
        if url.startswith(self.base_url):
            headers.setdefault("Authorization", f"Bearer {self._token}")
        req = urllib.request.Request(url, data=content, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"Hub upload {method} {url} failed with HTTP {exc.code}: {detail}"
            ) from exc


def sync_skill_api(
    client: HubAPIClient,
    *,
    project_id: str,
    skill_version: str,
) -> None:
    """Publish esmeralda-rules via the Scion Hub REST API."""
    print("\n==> Syncing esmeralda-rules skill (Hub API)")
    skill_md = SKILL_DIR / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"Missing skill definition: {skill_md}")

    files = collect_directory_files(SKILL_DIR)
    by_path = {f["path"]: f for f in files}
    description = extract_skill_description(skill_md)

    query = urllib.parse.urlencode(
        {"scope": "project", "scopeId": project_id, "name": "esmeralda-rules"}
    )
    listed = client.request_json("GET", f"/api/v1/skills?{query}")
    existing = next(
        (
            s
            for s in (listed.get("skills") or [])
            if s.get("name") == "esmeralda-rules" and s.get("scopeId") == project_id
        ),
        None,
    )

    if existing is None:
        created = client.request_json(
            "POST",
            "/api/v1/skills",
            {
                "name": "esmeralda-rules",
                "description": description,
                "scope": "project",
                "scopeId": project_id,
            },
        )
        skill_id = (created.get("skill") or {}).get("id") or created.get("id")
        print(f"  Created skill esmeralda-rules (id={skill_id}).")
    else:
        skill_id = existing["id"]
        print(f"  Found existing skill esmeralda-rules (id={skill_id}).")

    if client.dry_run:
        return

    versions = client.request_json("GET", f"/api/v1/skills/{skill_id}/versions")
    items = versions.get("items") or versions.get("versions") or []
    published = any(
        v.get("version") == skill_version and v.get("status") == "published"
        for v in items
    )
    if published:
        print(
            f"  Skill esmeralda-rules@{skill_version} already published; skipping."
        )
        return

    pub = client.request_json(
        "POST",
        f"/api/v1/skills/{skill_id}/versions",
        {
            "version": skill_version,
            "files": [{"path": f["path"], "size": f["size"]} for f in files],
        },
    )
    for info in pub.get("uploadUrls") or []:
        entry = by_path[info["path"]]
        client.upload_file(
            info["url"],
            info.get("method") or "PUT",
            info.get("headers"),
            entry["data"],
        )

    finalized = client.request_json(
        "POST",
        f"/api/v1/skills/{skill_id}/finalize",
        {
            "version": skill_version,
            "manifest": {
                "files": [
                    {
                        "path": f["path"],
                        "size": f["size"],
                        "hash": f["hash"],
                        "mode": f["mode"],
                    }
                    for f in files
                ]
            },
        },
    )
    print(
        f"  Published esmeralda-rules@{skill_version} "
        f"(hash={finalized.get('contentHash', 'ok')})."
    )


def sync_templates_api(
    client: HubAPIClient,
    *,
    project_id: str,
    harness: str,
    agents: dict[str, dict[str, Any]],
) -> None:
    """Sync one template per catalog factory agent via the Scion Hub REST API."""
    print("\n==> Syncing factory agent templates (Hub API)")
    for name in sorted(agents):
        tpl_dir = template_dir(agents[name])
        files = collect_directory_files(tpl_dir, TEMPLATE_EXCLUDED_DIRS)
        by_path = {f["path"]: f for f in files}

        query = urllib.parse.urlencode(
            {"scope": "project", "projectId": project_id, "name": name}
        )
        listed = client.request_json("GET", f"/api/v1/templates?{query}")
        existing = next(
            (
                t
                for t in (listed.get("templates") or [])
                if t.get("name") == name and t.get("scopeId") == project_id
            ),
            None,
        )

        if existing is None:
            created = client.request_json(
                "POST",
                "/api/v1/templates",
                {
                    "name": name,
                    "harness": harness,
                    "scope": "project",
                    "projectId": project_id,
                },
            )
            tpl_id = (created.get("template") or {}).get("id") or created.get("id")
            print(f"  Created template {name} (id={tpl_id}).")
        else:
            tpl_id = existing["id"]
            print(f"  Found existing template {name} (id={tpl_id}).")

        if client.dry_run:
            continue

        upload = client.request_json(
            "POST",
            f"/api/v1/templates/{tpl_id}/upload",
            {"files": [{"path": f["path"], "size": f["size"]} for f in files]},
        )
        upload_id = upload.get("uploadId") or ""
        for info in upload.get("uploadUrls") or []:
            entry = by_path[info["path"]]
            client.upload_file(
                info["url"],
                info.get("method") or "PUT",
                info.get("headers"),
                entry["data"],
            )

        finalized = client.request_json(
            "POST",
            f"/api/v1/templates/{tpl_id}/finalize",
            {
                "manifest": {
                    "files": [
                        {
                            "path": f["path"],
                            "size": f["size"],
                            "hash": f["hash"],
                            "mode": f["mode"],
                        }
                        for f in files
                    ]
                },
                "uploadId": upload_id,
            },
        )
        print(
            f"  Synced template {name} "
            f"(files={len(files)}, hash={finalized.get('contentHash', 'ok')})."
        )


def sync_agent_sa_env_api(
    client: HubAPIClient,
    *,
    project_id: str,
    mapping: dict[str, str],
) -> None:
    """Publish FACTORY_SA_<AGENT> = <agent SA email> on the project via the Hub REST API."""
    print("\n==> Syncing agent -> service account mapping (FACTORY_SA_*, Hub API)")
    for key, email in mapping.items():
        client.request_json(
            "PUT",
            f"/api/v1/projects/{urllib.parse.quote(project_id)}/env/{key}",
            {"value": email},
        )
        print(f"  {key}={email}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Declaratively sync Esmeralda's Scion factory skills, templates, "
            "env vars, and GCP service account to a Scion Hub (never starts agents)."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("cli", "api"),
        default="cli",
        help=(
            "Sync transport: 'cli' (default, uses scion CLI) or 'api' "
            "(calls Hub REST API directly with SCION_HUB_TOKEN; requires --project-id)"
        ),
    )
    parser.add_argument(
        "--hub",
        default=os.environ.get("SCION_HUB_ENDPOINT"),
        help="Scion Hub URL or nickname (default: $SCION_HUB_ENDPOINT)",
    )
    parser.add_argument(
        "--project",
        default=os.environ.get("ESMERALDA_SCION_PROJECT", "esmeralda"),
        help="Target Scion project slug (default: esmeralda)",
    )
    parser.add_argument(
        "--project-id",
        default=os.environ.get("ESMERALDA_SCION_PROJECT_ID"),
        help="Target Scion project UUID (required for --mode api)",
    )
    parser.add_argument(
        "--vertex-project",
        default=os.environ.get("ESMERALDA_VERTEX_PROJECT"),
        help="GCP project ID for GOOGLE_CLOUD_PROJECT (or $ESMERALDA_VERTEX_PROJECT)",
    )
    parser.add_argument(
        "--vertex-location",
        default=os.environ.get("ESMERALDA_VERTEX_LOCATION", "global"),
        help="Vertex AI location for GOOGLE_CLOUD_LOCATION (default: global)",
    )
    parser.add_argument(
        "--vertex-base-url",
        default=os.environ.get("ESMERALDA_VERTEX_BASE_URL", "http://127.0.0.1:8787"),
        help="Gateway base URL for GOOGLE_VERTEX_BASE_URL (default: http://127.0.0.1:8787)",
    )
    parser.add_argument(
        "--extra-ca-certs",
        default=os.environ.get(
            "ESMERALDA_EXTRA_CA_CERTS", "/etc/esmeralda/internal-ca.pem"
        ),
        help="Path for NODE_EXTRA_CA_CERTS; pass empty string to skip",
    )
    parser.add_argument(
        "--service-account",
        default=os.environ.get("ESMERALDA_FACTORY_SA_EMAIL"),
        help="GCP service account email to register in assign mode (optional, cli mode)",
    )
    parser.add_argument(
        "--sa-gcp-project",
        default=os.environ.get("ESMERALDA_FACTORY_SA_PROJECT"),
        help="GCP project owning --service-account (auto-inferred from email if omitted)",
    )
    parser.add_argument(
        "--sa-display-name",
        default="Esmeralda Factory Agent",
        help="Display name for the registered service account",
    )
    parser.add_argument(
        "--default-harness-config",
        default="gemini-cli",
        help="Project default harness-config name (default: gemini-cli; empty to skip)",
    )
    parser.add_argument(
        "--skill-version",
        default="1.1.0",
        help="SemVer version to publish for esmeralda-rules (default: 1.1.0)",
    )
    parser.add_argument(
        "--remove-github-token",
        action="store_true",
        help="Ensure project-scoped GITHUB_TOKEN secret is not present (cli mode)",
    )
    parser.add_argument(
        "--env",
        default=os.environ.get("ESMERALDA_ENV", "dev"),
        help="Environment whose catalog factory agents are synced (catalog/.resolved/<env>.json; default: dev)",
    )
    parser.add_argument(
        "--factory-project",
        default=os.environ.get("ESMERALDA_FACTORY_PROJECT"),
        help=(
            "GCP project ID of the factory (layer-1 output factory_project_id), where layer 3 created the "
            "agent service accounts; inferred from --service-account when omitted. Without it the "
            "FACTORY_SA_* mapping is skipped"
        ),
    )
    parser.add_argument(
        "--register-agent-sas",
        action="store_true",
        help="Register and verify every agent service account on the Hub project (cli mode; default SA unchanged)",
    )
    parser.add_argument(
        "--team-project",
        action="append",
        default=[],
        metavar="SLUG",
        help=(
            "Scion project of a team (catalog factory_projects) to sync instead of --project; repeatable. "
            "Each also gets ESMERALDA_BILLED_TEAM and ESMERALDA_BILLED_COST_CENTER (cli mode)"
        ),
    )
    parser.add_argument(
        "--all-team-projects",
        action="store_true",
        help="Sync every team Scion project in the catalog's factory_projects (cli mode)",
    )
    parser.add_argument(
        "--scion-bin",
        default="scion",
        help="Path to the scion CLI binary (default: scion)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print actions without modifying the Hub",
    )
    return parser


def billing_env(project: str, projects: dict[str, dict[str, Any]]) -> dict[str, str]:
    """``ESMERALDA_BILLED_TEAM`` / ``ESMERALDA_BILLED_COST_CENTER`` of a team's Scion project ({} if none)."""
    entry = projects.get(project)
    if not entry:
        return {}
    return {"ESMERALDA_BILLED_TEAM": entry["team"], "ESMERALDA_BILLED_COST_CENTER": entry["default_cost_center"]}


def target_projects(args: argparse.Namespace, projects: dict[str, dict[str, Any]]) -> list[str]:
    """The Scion projects to sync: --team-project / --all-team-projects (catalog), else --project."""
    if args.all_team_projects:
        if not projects:
            raise ValueError(f"catalog/.resolved/{args.env}.json declares no team Scion project (factory_projects)")
        return sorted(projects)
    for slug in args.team_project:
        if slug not in projects:
            known = ", ".join(sorted(projects)) or "(none)"
            raise ValueError(f"--team-project {slug}: not a team Scion project in the catalog (known: {known})")
    return list(dict.fromkeys(args.team_project)) or [args.project]


def set_env_cli(*, scion_bin: str, hub: str | None, project: str, values: dict[str, str], title: str,
                dry_run: bool) -> None:
    """Set plain (non-secret) project env vars."""
    if not values:
        return
    print(f"\n==> Syncing {title}")
    for key, value in values.items():
        run_scion(
            ["hub", "env", "set", f"--project={project}", f"{key}={value}"],
            scion_bin=scion_bin,
            hub=hub,
            dry_run=dry_run,
        )


def sync_project_cli(
    args: argparse.Namespace,
    *,
    project: str,
    agents: dict[str, dict[str, Any]],
    service_accounts: dict[str, str],
    billing: dict[str, str],
    factory_project: str,
) -> None:
    """Everything the cli mode syncs on one Scion project (never starts agents)."""
    mapping = agent_sa_mapping(service_accounts, factory_project) if factory_project else {}
    payer = f" (billed team {billing['ESMERALDA_BILLED_TEAM']})" if billing else ""
    print(f"\n######## Scion project {project}{payer}")
    sync_env_vars_cli(
        scion_bin=args.scion_bin,
        hub=args.hub,
        project=project,
        vertex_project=args.vertex_project,
        vertex_location=args.vertex_location,
        vertex_base_url=args.vertex_base_url,
        extra_ca_certs=args.extra_ca_certs,
        dry_run=args.dry_run,
    )
    set_env_cli(scion_bin=args.scion_bin, hub=args.hub, project=project, values=billing,
                title="billed team (ESMERALDA_BILLED_TEAM, ESMERALDA_BILLED_COST_CENTER)", dry_run=args.dry_run)

    if args.remove_github_token:
        ensure_no_github_token_cli(scion_bin=args.scion_bin, hub=args.hub, project=project, dry_run=args.dry_run)

    if args.service_account:
        sync_service_account_cli(
            scion_bin=args.scion_bin,
            hub=args.hub,
            project=project,
            sa_email=args.service_account,
            sa_gcp_project=args.sa_gcp_project or infer_gcp_project(args.service_account),
            sa_display_name=args.sa_display_name,
            dry_run=args.dry_run,
        )

    if args.register_agent_sas:
        for name, account_id in service_accounts.items():
            sync_service_account_cli(
                scion_bin=args.scion_bin,
                hub=args.hub,
                project=project,
                sa_email=sa_email(account_id, factory_project),
                sa_gcp_project=factory_project,
                sa_display_name=f"Esmeralda factory agent {name}",
                dry_run=args.dry_run,
                set_default=False,
            )

    set_env_cli(scion_bin=args.scion_bin, hub=args.hub, project=project, values=mapping,
                title="agent -> service account mapping (FACTORY_SA_*)", dry_run=args.dry_run)
    sync_skill_cli(scion_bin=args.scion_bin, hub=args.hub, project=project, skill_version=args.skill_version,
                   dry_run=args.dry_run)
    sync_templates_cli(scion_bin=args.scion_bin, hub=args.hub, project=project, agents=agents, dry_run=args.dry_run)
    sync_project_defaults_cli(
        scion_bin=args.scion_bin,
        hub=args.hub,
        project=project,
        default_harness_config=args.default_harness_config,
        dry_run=args.dry_run,
    )


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        agents = load_factory_agents(args.env)
        projects = load_factory_projects(args.env)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    factory_project = args.factory_project or (
        infer_gcp_project(args.service_account) if args.service_account else ""
    )
    print(f"Factory agents ({args.env}): {', '.join(sorted(agents))}")
    if not factory_project:
        print("  No --factory-project: the FACTORY_SA_* mapping is not published (agents fall back to the default SA).")

    if args.mode == "api":
        if not args.hub:
            parser.error("--hub (or SCION_HUB_ENDPOINT) is required for --mode api")
        if not args.project_id:
            parser.error(
                "--project-id (or ESMERALDA_SCION_PROJECT_ID) is required for --mode api"
            )
        token = os.environ.get("SCION_HUB_TOKEN", "")
        if not token and not args.dry_run:
            parser.error("SCION_HUB_TOKEN environment variable is required for --mode api")
        client = HubAPIClient(args.hub, token, dry_run=args.dry_run)
        sync_skill_api(
            client,
            project_id=args.project_id,
            skill_version=args.skill_version,
        )
        sync_templates_api(
            client,
            project_id=args.project_id,
            harness=args.default_harness_config or "gemini-cli",
            agents=agents,
        )
        # --project names the slug of the project --project-id points at: a team project gets its billing vars.
        accounts = project_service_accounts(args.project, projects, agents)
        mapping = agent_sa_mapping(accounts, factory_project) if factory_project else {}
        env_values = {**mapping, **billing_env(args.project, projects)}
        if env_values:
            sync_agent_sa_env_api(client, project_id=args.project_id, mapping=env_values)
        print("\nSync complete (Hub API mode). No agents were started.")
        return 0

    if not args.vertex_project:
        parser.error(
            "--vertex-project (or ESMERALDA_VERTEX_PROJECT) is required for --mode cli"
        )
    if args.register_agent_sas and not factory_project:
        parser.error("--register-agent-sas needs --factory-project (or --service-account to infer it)")
    try:
        targets = target_projects(args, projects)
    except ValueError as exc:
        parser.error(str(exc))

    for project in targets:
        sync_project_cli(
            args,
            project=project,
            agents=agents,
            service_accounts=project_service_accounts(project, projects, agents),
            billing=billing_env(project, projects),
            factory_project=factory_project,
        )

    print(f"\nSync complete ({len(targets)} project(s)). No agents were started.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
