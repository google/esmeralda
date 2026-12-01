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

Syncs project-scoped environment variables, GCP service account (in ``assign``
mode), the ``esmeralda-rules`` skill, and the three role templates
(``esmeralda-builder``, ``esmeralda-reviewer``, ``esmeralda-lead``).

Supports two transport modes:
- ``cli`` (default): invokes the ``scion`` CLI.
- ``api``: calls the Scion Hub REST API directly using ``SCION_HUB_TOKEN`` from
  the environment (works with narrow-scoped User Access Tokens that grant
  ``skill:*`` and ``template:*`` without requiring ``project:read``).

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
SKILL_DIR = SCION_ROOT / "skills" / "esmeralda-rules"
TEMPLATES_DIR = SCION_ROOT / "templates"
TEMPLATE_NAMES = (
    "esmeralda-builder",
    "esmeralda-reviewer",
    "esmeralda-lead",
)
SA_EMAIL_RE = re.compile(r"^[^@]+@([^.]+)\.iam\.gserviceaccount\.com$")


def infer_gcp_project(sa_email: str) -> str:
    """Extract the GCP project ID from a standard GCP service account email."""
    match = SA_EMAIL_RE.match(sa_email.strip())
    if not match:
        raise ValueError(
            f"Cannot infer GCP project ID from service account {sa_email!r}; "
            "pass --sa-gcp-project explicitly."
        )
    return match.group(1)


def collect_directory_files(directory: Path) -> list[dict[str, Any]]:
    """Collect regular files under ``directory`` with size, sha256, and mode."""
    files: list[dict[str, Any]] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(directory).as_posix()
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
) -> None:
    """Register the GCP SA on the project, verify it, and set assign mode."""
    print("\n==> Syncing project GCP service account (assign mode)")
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
    dry_run: bool,
) -> None:
    """Sync the three Esmeralda role templates to project scope."""
    print("\n==> Syncing role templates")
    for name in TEMPLATE_NAMES:
        tpl_dir = TEMPLATES_DIR / name
        if not (tpl_dir / "scion-agent.yaml").is_file():
            raise FileNotFoundError(
                f"Missing template config: {tpl_dir / 'scion-agent.yaml'}"
            )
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
) -> None:
    """Sync the three Esmeralda role templates via the Scion Hub REST API."""
    print("\n==> Syncing role templates (Hub API)")
    for name in TEMPLATE_NAMES:
        tpl_dir = TEMPLATES_DIR / name
        if not (tpl_dir / "scion-agent.yaml").is_file():
            raise FileNotFoundError(
                f"Missing template config: {tpl_dir / 'scion-agent.yaml'}"
            )
        files = collect_directory_files(tpl_dir)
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
        default="1.0.0",
        help="SemVer version to publish for esmeralda-rules (default: 1.0.0)",
    )
    parser.add_argument(
        "--remove-github-token",
        action="store_true",
        help="Ensure project-scoped GITHUB_TOKEN secret is not present (cli mode)",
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


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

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
        )
        print("\nSync complete (Hub API mode). No agents were started.")
        return 0

    if not args.vertex_project:
        parser.error(
            "--vertex-project (or ESMERALDA_VERTEX_PROJECT) is required for --mode cli"
        )

    sync_env_vars_cli(
        scion_bin=args.scion_bin,
        hub=args.hub,
        project=args.project,
        vertex_project=args.vertex_project,
        vertex_location=args.vertex_location,
        vertex_base_url=args.vertex_base_url,
        extra_ca_certs=args.extra_ca_certs,
        dry_run=args.dry_run,
    )

    if args.remove_github_token:
        ensure_no_github_token_cli(
            scion_bin=args.scion_bin,
            hub=args.hub,
            project=args.project,
            dry_run=args.dry_run,
        )

    if args.service_account:
        sa_gcp_project = args.sa_gcp_project or infer_gcp_project(args.service_account)
        sync_service_account_cli(
            scion_bin=args.scion_bin,
            hub=args.hub,
            project=args.project,
            sa_email=args.service_account,
            sa_gcp_project=sa_gcp_project,
            sa_display_name=args.sa_display_name,
            dry_run=args.dry_run,
        )

    sync_skill_cli(
        scion_bin=args.scion_bin,
        hub=args.hub,
        project=args.project,
        skill_version=args.skill_version,
        dry_run=args.dry_run,
    )

    sync_templates_cli(
        scion_bin=args.scion_bin,
        hub=args.hub,
        project=args.project,
        dry_run=args.dry_run,
    )

    sync_project_defaults_cli(
        scion_bin=args.scion_bin,
        hub=args.hub,
        project=args.project,
        default_harness_config=args.default_harness_config,
        dry_run=args.dry_run,
    )

    print("\nSync complete. No agents were started.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
