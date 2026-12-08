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

"""Offline tests for Phase 1b: ``esmeralda factory bootstrap`` and programmatic ``--auth iap``."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import envfile, factory, factory_bootstrap, infra, repo, scion_hub
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import HubClient, HubError

PUBLIC = "https://hub.example.test"
FACTORY_PROJECT = "esm-dev-factory-mock"
GOVERNANCE_PROJECT = "esm-dev-governance-mock"
RECONCILER_SA = f"sa-factory-reconcile-dev@{GOVERNANCE_PROJECT}.iam.gserviceaccount.com"
IAP_CLIENT_ID = "111111111111-syntheticclient.apps.googleusercontent.com"
BROKER_IAP_CLIENT_ID = "222222222222-syntheticbroker.apps.googleusercontent.com"
TOKEN = "scion_pat_" + "z" * 24  # synthetic

AGENTS = {
    "esmeralda-lead": {
        "owner_team": "ai-coe",
        "short": "lead",
        "scion_template": "apps/factory/agents/esmeralda-lead",
    },
    "esmeralda-builder": {
        "owner_team": "platform",
        "short": "bld",
        "scion_template": "apps/factory/agents/esmeralda-builder",
    },
}
PROJECTS = {
    "garimpo-builders": {
        "team": "garimpo",
        "default_cost_center": "cc-garimpo",
        "cost_centers": ["cc-garimpo"],
        "agents": {"esmeralda-builder": "fa-gp-bld-dev", "esmeralda-lead": "fa-gp-lead-dev"},
    },
    "cx-factory": {
        "team": "cx",
        "default_cost_center": "cc-cx",
        "cost_centers": ["cc-cx"],
        "agents": {"esmeralda-lead": "fa-cx-lead-dev"},
    },
}


@pytest.fixture(autouse=True)
def _no_user_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "no-such-env-file"))


def _fake_jwt(exp_offset: int = 3600) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode("ascii")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "admin@example.com", "exp": int(time.time()) + exp_offset}).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    return f"{header}.{payload}.synthetic-sig"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    env_dir = repo_root / "infrastructure" / "live" / "dev"
    env_dir.mkdir(parents=True)
    (repo_root / "infrastructure" / "live" / "root.hcl").write_text("# test checkout\n")
    (env_dir / "env.yaml").write_text(
        'locals {\n'
        '  region = "us-central1"\n'
        '  integrations = {\n'
        '    enabled = ["scion"]\n'
        '    scion = {\n'
        '      runtime = "vm"\n'
        '      hub = { vm = { enabled = true } }\n'
        '      reconcile = { enabled = true }\n'
        '      gke = { enabled = true }\n'
        '    }\n'
        '  }\n'
        '}\n'
    )
    resolved = repo_root / "catalog" / ".resolved"
    resolved.mkdir(parents=True)
    (resolved / "dev.json").write_text(json.dumps({"factory_agents": AGENTS, "factory_projects": PROJECTS}))
    for name in AGENTS:
        tpl = repo_root / "apps/factory/agents" / name
        (tpl / "tests").mkdir(parents=True)
        (tpl / "scion-agent.yaml").write_text(f"harness: gemini-cli\n# {name}\n")
        (tpl / "system-prompt.md").write_text(f"You are {name}.\n")
        (tpl / "tests" / "test_prompt.py").write_text("def test_x():\n    pass\n")
    skill = repo_root / factory.SKILL_DIR
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: esmeralda-rules\ndescription: Rules for the factory.\n---\n# Rules\n")
    return repo_root


def _ctx(**kw: Any) -> factory.Context:
    base: dict[str, Any] = dict(
        env="dev",
        hub_url=PUBLIC,
        instance="scion-hub-test",
        zone="us-central1-c",
        factory_project=FACTORY_PROJECT,
        vertex_project="esm-dev-cx-agents-mock",
        governance_project=GOVERNANCE_PROJECT,
        reconciler_sa=RECONCILER_SA,
        reconcile_job="esmeralda-factory-reconcile-dev",
        region="us-central1",
        gke_enabled=True,
        reconcile_enabled=True,
    )
    base.update(kw)
    return factory.Context(**base)


class BootstrapFakeHub:
    """In-memory fake Scion Hub v0.4.0-preview.5 covering bootstrap, sync, start, and IAP checks."""

    def __init__(
        self,
        *,
        projects: tuple[str, ...] = (),
        default_scratchpad: bool = True,
        users: list[dict[str, Any]] | None = None,
        brokers: list[dict[str, Any]] | None = None,
        github_configured: bool = True,
        github_installations: dict[str, int] | None = None,
        enforce_iap_for_admin: bool = True,
    ) -> None:
        self.projects: dict[str, dict[str, Any]] = {
            slug: {"id": f"pid-{slug}", "slug": slug, "name": slug, "defaultRuntimeBrokerId": ""}
            for slug in projects
        }
        self.default_scratchpad = default_scratchpad
        self.users: list[dict[str, Any]] = list(users) if users is not None else []
        self.roles: list[dict[str, Any]] = [
            {"id": "role-proj-viewer-uuid", "name": "project-viewer", "scopeType": "project", "system": True},
            {"id": "role-proj-member-uuid", "name": "project-member", "scopeType": "project", "system": True},
        ]
        self.members: dict[str, list[dict[str, Any]]] = {}
        self.brokers: list[dict[str, Any]] = list(brokers) if brokers is not None else []
        self.providers: dict[str, list[dict[str, Any]]] = {}
        self.env: dict[str, dict[str, str]] = {}
        self.secrets: dict[str, list[str]] = {}
        self.sas: dict[str, list[dict[str, Any]]] = {}
        self.settings: dict[str, dict[str, Any]] = {}
        self.templates: dict[str, dict[str, Any]] = {}
        self.skills: dict[str, dict[str, Any]] = {}
        self.versions: dict[str, list[dict[str, Any]]] = {}
        self.injected: dict[str, list[dict[str, Any]]] = {}
        self.blobs: dict[str, bytes] = {}
        self.agents: list[dict[str, Any]] = []
        self.github_configured = github_configured
        self.github_installations = dict(github_installations or {})
        self.enforce_iap_for_admin = enforce_iap_for_admin
        self.writes: list[str] = []
        self.requests: list[httpx.Request] = []
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"

    def _project_by_id(self, pid: str) -> dict[str, Any] | None:
        return next((p for p in self.projects.values() if p["id"] == pid), None)

    def _is_iap_session(self, request: httpx.Request) -> bool:
        # Mirrors Scion auth.go: Authorization: Bearer takes precedence as a UAT; Proxy-Authorization
        # is verified and stripped by IAP so Scion sees X-Goog-IAP-JWT-Assertion (ClientTypeWeb).
        return "proxy-authorization" in request.headers and "authorization" not in request.headers

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901
        self.requests.append(request)
        method, path = request.method, request.url.path
        q = dict(urllib.parse.parse_qsl(request.url.query.decode()))
        body = json.loads(request.content) if request.content and path.startswith("/api/") else None
        if method != "GET":
            self.writes.append(f"{method} {path}")
        ok = lambda data, code=200: httpx.Response(code, json=data)  # noqa: E731

        if path == "/health":
            return ok({"status": "ok"})
        if path == "/api/v1/auth/me":
            return ok({"user": {"email": "admin.operator@example.com", "role": "admin"}})

        # Hub project defaults
        if path == "/api/v1/admin/project-defaults":
            if method == "GET":
                return ok({"default_scratchpad": self.default_scratchpad})
            if method in ("PUT", "PATCH", "POST"):
                if "default_scratchpad" in (body or {}):
                    self.default_scratchpad = bool(body["default_scratchpad"])
                return ok({"default_scratchpad": self.default_scratchpad})

        # Admin roles
        if path == "/api/v1/admin/roles" and method == "GET":
            return ok({"items": self.roles, "totalCount": len(self.roles)})

        # Users
        if path == "/api/v1/users" and method == "GET":
            search = (q.get("search") or "").lower()
            matched = [u for u in self.users if not search or search in u["email"].lower()]
            return ok({"users": matched, "totalCount": len(matched)})

        # Runtime brokers
        if path == "/api/v1/runtime-brokers" and method == "GET":
            name_filter = q.get("name") or ""
            status_filter = q.get("status") or ""
            matched = [
                b for b in self.brokers
                if (not name_filter or b.get("name") == name_filter)
                and (not status_filter or b.get("status") == status_filter)
            ]
            return ok({"brokers": matched, "totalCount": len(matched)})

        # Projects collection
        if path == "/api/v1/projects":
            if method == "GET":
                slug = q.get("slug")
                found = [p for p in self.projects.values() if not slug or p["slug"] == slug]
                return ok({"projects": found, "totalCount": len(found)})
            if method == "POST":
                slug = body.get("slug") or body["name"]
                proj = {
                    "id": f"pid-{slug}",
                    "slug": slug,
                    "name": body["name"],
                    "gitRemote": body.get("gitRemote", ""),
                    "labels": body.get("labels") or {},
                    "defaultRuntimeBrokerId": "",
                }
                self.projects[slug] = proj
                return ok(proj, 201)

        # Single project PATCH / subroutes
        if path.startswith("/api/v1/projects/"):
            parts = path.split("/")
            pid = parts[4]
            proj = self._project_by_id(pid)
            if proj is None:
                return ok({"error": {"message": "project not found"}}, 404)
            if len(parts) == 5 and method == "PATCH":
                if "defaultRuntimeBrokerId" in body:
                    broker_id = body["defaultRuntimeBrokerId"]
                    if not any(p["brokerId"] == broker_id for p in self.providers.get(pid, [])):
                        return ok({"error": {"message": "broker must be a provider of this project"}}, 400)
                    proj["defaultRuntimeBrokerId"] = broker_id
                return ok(proj)
            sub = parts[5] if len(parts) > 5 else ""
            if sub == "github" and method == "GET":
                inst_id = self.github_installations.get(proj["slug"])
                return ok({
                    "project_id": pid,
                    "app": {
                        "configured": self.github_configured,
                        "slug": "esmeralda-factory-app",
                        "web_host": "github.com",
                        "installation_url": "https://github.com/apps/esmeralda-factory-app/installations/new",
                    },
                    "association": {
                        "installation_id": inst_id,
                        "account_login": "example-org" if inst_id else "",
                        "authorized": bool(inst_id),
                        "verified": bool(inst_id),
                        "error_code": "" if inst_id else "not_bound",
                    },
                })
            if sub == "members":
                if method == "GET":
                    items = self.members.get(pid, [])
                    return ok({"items": items, "totalCount": len(items)})
                if method == "POST":
                    role = next((r for r in self.roles if r["id"] == body["roleDefinitionId"]), None)
                    if role is None:
                        return ok({"error": {"message": "role definition not found"}}, 400)
                    binding = {
                        "id": self._id("rb"),
                        "roleDefinitionId": role["id"],
                        "roleName": role["name"],
                        "principalType": body["principalType"],
                        "principalId": body["principalId"],
                        "scopeType": "project",
                        "scopeId": pid,
                    }
                    self.members.setdefault(pid, []).append(binding)
                    return ok(binding, 201)
            if sub == "providers":
                if method == "GET":
                    return ok({"providers": self.providers.get(pid, [])})
                if method == "POST":
                    broker = next((b for b in self.brokers if b["id"] == body["brokerId"]), None)
                    if broker is None:
                        return ok({"error": {"message": "brokerId not found"}}, 400)
                    prov = {
                        "projectId": pid,
                        "brokerId": broker["id"],
                        "brokerName": broker["name"],
                        "status": broker["status"],
                    }
                    self.providers.setdefault(pid, []).append(prov)
                    return ok({"provider": prov}, 201)
            if sub == "gcp-service-accounts" and len(parts) == 8 and parts[7] == "verify":
                sa_id = parts[6]
                sa = next(s for s in self.sas[pid] if s["id"] == sa_id)
                sa["verified"] = True
                sa["verificationStatus"] = "verified"
                return ok(sa)
            if sub == "settings":
                if method == "PUT":
                    self.settings.setdefault(pid, {}).update(body)
                return ok(self.settings.get(pid, {}))
            if sub == "injected-skills":
                if method == "POST":
                    self.injected.setdefault(pid, []).append({"id": self._id("inj"), "skillUri": body["skillUri"]})
                return ok({"entries": self.injected.get(pid, [])})
            if sub == "agents" and method == "POST":
                if body.get("agentRole") == "full" and self.enforce_iap_for_admin and not self._is_iap_session(request):
                    return ok(
                        {"error": {"message": "role 'full' requires project.secret_read (not allowed for UAT)"}},
                        403,
                    )
                agent = {"id": self._id("agent"), "name": body["name"], "phase": "provisioning"}
                self.agents.append(body)
                return ok({"agent": agent, "warnings": []}, 201)
            if sub == "agents" and len(parts) == 7 and method == "GET":
                ref = parts[6]
                name = self.agents[-1]["name"] if self.agents else ref
                return ok({"agent": {"id": ref, "name": name, "phase": "running"}})

        # Project-scoped env, secrets, SAs, templates, skills
        if path == "/api/v1/env":
            pid = q["scopeId"]
            return ok({"envVars": [{"key": k, "value": v} for k, v in self.env.get(pid, {}).items()]})
        if path.startswith("/api/v1/env/") and method == "PUT":
            self.env.setdefault(body["scopeId"], {})[path.rsplit("/", 1)[1]] = body["value"]
            return ok({"created": True})
        if path == "/api/v1/secrets":
            return ok({"secrets": [{"key": k} for k in self.secrets.get(q["scopeId"], [])]})
        if path == "/api/v1/gcp-service-accounts":
            pid = q["scopeId"]
            if method == "GET":
                return ok({"items": self.sas.get(pid, [])})
            if self.enforce_iap_for_admin and not self._is_iap_session(request):
                return ok({"error": {"message": "gcp_service_account:manage requires an interactive session"}}, 403)
            sa = {"id": self._id("sa"), "email": body["email"], "projectId": body["projectId"], "verified": False}
            self.sas.setdefault(pid, []).append(sa)
            return ok(sa, 201)
        if path == "/api/v1/templates":
            if method == "GET":
                found = [
                    t for t in self.templates.values()
                    if t["projectId"] == q.get("projectId") and t["name"] == q.get("name")
                ]
                return ok({"templates": [{k: v for k, v in t.items() if k != "files"} for t in found]})
            tpl = {
                "id": self._id("tpl"),
                "name": body["name"],
                "projectId": body["projectId"],
                "scopeId": body["projectId"],
                "harness": body["harness"],
            }
            self.templates[tpl["id"]] = tpl
            return ok({"template": tpl}, 201)
        if path.startswith("/api/v1/templates/"):
            parts = path.split("/")
            tpl = self.templates[parts[4]]
            if len(parts) == 5:
                return ok({"template": tpl})
            if parts[5] == "upload":
                return ok({
                    "uploadId": "up-1",
                    "uploadUrls": [
                        {"path": f["path"], "url": f"{PUBLIC}/blobs/{tpl['id']}/{f['path']}", "method": "PUT"}
                        for f in body["files"]
                    ],
                })
            if parts[5] == "finalize":
                self._check_blobs(tpl["id"], body["manifest"]["files"])
                tpl["files"] = body["manifest"]["files"]
                return ok({"contentHash": "sha256:" + "0" * 64})
        if path == "/api/v1/skills":
            if method == "GET":
                return ok({
                    "skills": [
                        s for s in self.skills.values()
                        if s["scopeId"] == q.get("scopeId") and s["name"] == q.get("name")
                    ]
                })
            skill = {"id": self._id("skill"), "name": body["name"], "scopeId": body["scopeId"]}
            self.skills[skill["id"]] = skill
            return ok({"skill": skill}, 201)
        if path.startswith("/api/v1/skills/"):
            parts = path.split("/")
            sid = parts[4]
            if parts[5] == "versions" and method == "GET":
                return ok({"items": self.versions.get(sid, [])})
            if parts[5] == "versions":
                return ok({
                    "version": {"version": body["version"]},
                    "uploadUrls": [
                        {"path": f["path"], "url": f"/blobs/{sid}/{f['path']}", "method": "PUT"}
                        for f in body["files"]
                    ],
                })
            if parts[5] == "finalize":
                self._check_blobs(sid, body["manifest"]["files"])
                self.versions.setdefault(sid, []).append(
                    {"version": body["version"], "status": "published", "files": body["manifest"]["files"]}
                )
                return ok({"contentHash": "sha256:" + "1" * 64})
        if path.startswith("/blobs/") and method == "PUT":
            self.blobs[path[len("/blobs/"):]] = request.content
            return httpx.Response(200)
        return ok({"error": {"message": f"no route {method} {path}"}}, 404)

    def _check_blobs(self, owner: str, manifest: list[dict[str, Any]]) -> None:
        for f in manifest:
            data = self.blobs[f"{owner}/{f['path']}"]
            assert "sha256:" + hashlib.sha256(data).hexdigest() == f["hash"]


def _iap_client(hub: BootstrapFakeHub, audience: str = IAP_CLIENT_ID) -> HubClient:
    jwt = _fake_jwt()
    runner = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=jwt + "\n", stderr="")  # noqa: E731
    auth = scion_hub.IapGcloudAuth(audience, runner=runner)
    return HubClient(PUBLIC, auth, public_url=PUBLIC, transport=hub.transport())


# ------------------------------------------------------------------------------------------
# --auth iap and Proxy-Authorization
# ------------------------------------------------------------------------------------------


def test_iap_gcloud_auth_sends_proxy_authorization_only():
    jwt = _fake_jwt()
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=jwt + "\n", stderr="")

    auth = scion_hub.IapGcloudAuth(IAP_CLIENT_ID, runner=fake_run)
    headers = auth.headers()
    assert headers == {"Proxy-Authorization": f"Bearer {jwt}"}
    assert "Authorization" not in headers
    assert seen_cmds == [["gcloud", "auth", "print-identity-token", f"--audiences={IAP_CLIENT_ID}"]]
    # Second call uses cached token
    assert auth.headers() == headers
    assert len(seen_cmds) == 1
    # Never leaks token in repr
    assert jwt not in repr(auth)


def test_iap_gcloud_auth_impersonate_service_account():
    jwt = _fake_jwt()
    seen_cmds: list[list[str]] = []
    admin_sa = f"sa-factory-admin-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"

    def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=jwt + "\n", stderr="")

    auth = scion_hub.IapGcloudAuth(IAP_CLIENT_ID, impersonate_service_account=admin_sa, runner=fake_run)
    headers = auth.headers()
    assert headers == {"Proxy-Authorization": f"Bearer {jwt}"}
    assert "Authorization" not in headers
    assert seen_cmds == [[
        "gcloud", "auth", "print-identity-token",
        f"--audiences={IAP_CLIENT_ID}",
        f"--impersonate-service-account={admin_sa}",
    ]]


def test_iap_gcloud_auth_error_handling():
    failing = lambda cmd: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="ERROR: not logged in")  # noqa: E731
    auth = scion_hub.IapGcloudAuth(IAP_CLIENT_ID, runner=failing)
    with pytest.raises(HubError, match="gcloud auth login"):
        auth.headers()

    user_acct = lambda cmd: subprocess.CompletedProcess(  # noqa: E731
        cmd,
        1,
        stdout="",
        stderr="ERROR: (gcloud.auth.print-identity-token) Invalid account type for `--audiences`. "
        "Requires valid service account.",
    )
    auth_user = scion_hub.IapGcloudAuth(IAP_CLIENT_ID, runner=user_acct)
    with pytest.raises(HubError) as exc:
        auth_user.headers()
    msg = str(exc.value)
    assert scion_hub.OAUTH_CLIENT_ID_VAR in msg and scion_hub.OAUTH_CLIENT_SECRET_VAR in msg
    assert "--auth sa" in msg and "--impersonate-sa" in msg and scion_hub.IAP_IMPERSONATE_SA_VAR in msg


def test_connect_iap_reads_impersonate_sa_from_env_and_flag(root: Path):
    hub = BootstrapFakeHub(projects=("cx-factory",))
    jwt = _fake_jwt()
    seen_cmds: list[list[str]] = []
    admin_sa = f"sa-factory-admin-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"

    def fake_run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=jwt + "\n", stderr="")

    with factory.connect(
        _ctx(),
        "iap",
        transport=hub.transport(),
        environ={
            scion_hub.IAP_CLIENT_ID_VAR: IAP_CLIENT_ID,
            scion_hub.IAP_IMPERSONATE_SA_VAR: admin_sa,
        },
        gcloud_runner=fake_run,
    ) as client:
        client.me()
    assert seen_cmds[-1] == [
        "gcloud", "auth", "print-identity-token",
        f"--audiences={IAP_CLIENT_ID}",
        f"--impersonate-service-account={admin_sa}",
    ]
    assert hub.requests[-1].headers.get("proxy-authorization") == f"Bearer {jwt}"
    assert "authorization" not in hub.requests[-1].headers


def test_auth_sa_auto_resolves_factory_admin_sa_and_runs_headless_end_to_end(root: Path):
    """``--auth sa`` resolves ``factory_admin_sa_email`` from Terraform outputs with zero OAuth client,
    zero browser, and zero Scion token, sending ``Proxy-Authorization: Bearer <signedJwt>`` (never
    ``Authorization``) and supporting bootstrap, status, sync, and ``start --role full``."""
    admin_sa = f"scion-hub-test-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    hub = BootstrapFakeHub(
        projects=(),
        default_scratchpad=True,
        users=[{"id": "uid-reconciler", "email": RECONCILER_SA, "role": "user"}],
        brokers=[{"id": "brk-gke-1", "name": "scion-gke-broker", "slug": "scion-gke-broker", "status": "online"}],
        github_installations={"cx-factory": 1001},
        enforce_iap_for_admin=True,
    )
    signed_jwt = _fake_jwt()
    sign_calls: list[httpx.Request] = []

    def fake_sign_jwt(request: httpx.Request) -> httpx.Response:
        sign_calls.append(request)
        payload = json.loads(json.loads(request.content)["payload"])
        assert payload["iss"] == admin_sa and payload["sub"] == admin_sa
        assert payload["aud"] == f"{PUBLIC}/*"
        return httpx.Response(200, json={"signedJwt": signed_jwt})

    class FakeCreds:
        valid = True
        token = "synthetic-adc-access-token"
        quota_project_id = FACTORY_PROJECT

    ctx = _ctx(factory_admin_sa=admin_sa)
    # Auto mode falls back to sa when no token / OAuth client is configured
    assert factory.choose_auth("auto", {}, default_sa=admin_sa) == "sa"
    # Explicit --sa flag selects sa in auto mode even when a Scion token is set
    assert factory.choose_auth("auto", {scion_hub.TOKEN_VAR: TOKEN}, sa_email=admin_sa) == "sa"

    sa_http = httpx.Client(transport=httpx.MockTransport(fake_sign_jwt))
    with factory.connect(
        ctx,
        "sa",
        transport=hub.transport(),
        environ={},  # no ESMERALDA_FACTORY_HUB_SA: auto-resolved from ctx.factory_admin_sa!
        sa_credentials=FakeCreds(),
        sa_http=sa_http,
    ) as client:
        boot = factory_bootstrap.bootstrap(
            root, ctx, client, team="cx", broker="scion-gke-broker", set_default_broker=True
        )
        assert boot["ok"] and boot["failed"] == 0
        st = factory.status(root, ctx, client, team="cx")
        assert st["in_sync"]
        sy = factory.sync(root, ctx, client, team="cx")
        assert sy["failed"] == 0
        started = factory.start(root, ctx, client, team="cx", agent="esmeralda-lead", issue=270, role="full")
        assert started["agent"]["name"] == "lead-270"

    # signJwt called once (cached) with workstation ADC quota-project header
    assert len(sign_calls) == 1
    assert sign_calls[0].headers.get("x-goog-user-project") == FACTORY_PROJECT
    assert admin_sa in str(sign_calls[0].url)
    # Every Hub request carried Proxy-Authorization only (never Authorization)
    assert hub.requests
    assert all(r.headers.get("proxy-authorization") == f"Bearer {signed_jwt}" for r in hub.requests)
    assert all("authorization" not in r.headers for r in hub.requests)
    assert hub.agents[0]["agentRole"] == "full"


def test_auth_sa_precedence_and_missing_error():
    admin_sa = f"scion-hub-test-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    override_sa = f"override-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    env_sa = f"env-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    with pytest.raises(OpsError, match="factory_admin_sa_email"):
        with factory.connect(_ctx(factory_admin_sa=""), "sa", environ={}):
            pass
    # --sa overrides ESMERALDA_FACTORY_HUB_SA which overrides ctx.factory_admin_sa
    with factory.connect(
        _ctx(factory_admin_sa=admin_sa), "sa", sa_email=override_sa, environ={scion_hub.SA_VAR: env_sa}
    ) as client:
        assert client._auth.service_account == override_sa
    with factory.connect(
        _ctx(factory_admin_sa=admin_sa), "sa", environ={scion_hub.SA_VAR: env_sa}
    ) as client:
        assert client._auth.service_account == env_sa
    with factory.connect(_ctx(factory_admin_sa=admin_sa), "sa", environ={}) as client:
        assert client._auth.service_account == admin_sa


def test_resolve_iap_audience_and_choose_auth_backwards_compat():
    assert scion_hub.resolve_iap_audience(
        {scion_hub.IAP_CLIENT_ID_VAR: "a", scion_hub.BROKER_IAP_CLIENT_ID_VAR: "b"}, "explicit"
    ) == "explicit"
    assert scion_hub.resolve_iap_audience(
        {scion_hub.IAP_CLIENT_ID_VAR: "a", scion_hub.BROKER_IAP_CLIENT_ID_VAR: "b"}
    ) == "a"
    assert scion_hub.resolve_iap_audience({scion_hub.BROKER_IAP_CLIENT_ID_VAR: "b"}) == "b"

    # Existing users with BOTH a Scion token and BROKER_IAP_CLIENT_ID stay on tunnel in auto mode
    env = {scion_hub.TOKEN_VAR: TOKEN, scion_hub.BROKER_IAP_CLIENT_ID_VAR: BROKER_IAP_CLIENT_ID}
    assert factory.choose_auth("auto", env) == "tunnel"
    # Explicit ESMERALDA_FACTORY_IAP_CLIENT_ID or --iap-audience picks iap in auto mode
    assert factory.choose_auth("auto", env, iap_audience=IAP_CLIENT_ID) == "iap"
    assert factory.choose_auth("auto", {**env, scion_hub.IAP_CLIENT_ID_VAR: IAP_CLIENT_ID}) == "iap"
    # Broker IAP client works as fallback when no token is configured
    assert factory.choose_auth("auto", {scion_hub.BROKER_IAP_CLIENT_ID_VAR: BROKER_IAP_CLIENT_ID}) == "iap"
    # Explicit --auth iap without any client id raises clear error
    with pytest.raises(OpsError, match=scion_hub.IAP_CLIENT_ID_VAR):
        with factory.connect(_ctx(), "iap", environ={}):
            pass


def test_connect_iap_uses_proxy_authorization_and_supports_start_role_full(root: Path):
    """End-to-end: `factory start --auth iap --role full` sends Proxy-Authorization (never Authorization),
    eliminating the UAT `project.secret_read` blocker for starting esmeralda-lead."""
    hub = BootstrapFakeHub(projects=("cx-factory",), enforce_iap_for_admin=True)
    jwt = _fake_jwt()
    runner = lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout=jwt + "\n", stderr="")  # noqa: E731

    # Sync first via IAP admin session
    with factory.connect(
        _ctx(),
        "iap",
        iap_audience=IAP_CLIENT_ID,
        transport=hub.transport(),
        environ={},
        gcloud_runner=runner,
    ) as client:
        sync_res = factory.sync(root, _ctx(), client, team="cx")
        assert sync_res["failed"] == 0
        started = factory.start(root, _ctx(), client, team="cx", agent="esmeralda-lead", issue=42, role="full")

    assert started["agent"]["name"] == "lead-42"
    assert hub.agents[0]["agentRole"] == "full"
    # Every request sent Proxy-Authorization and NEVER Authorization
    assert hub.requests
    assert all(r.headers.get("proxy-authorization") == f"Bearer {jwt}" for r in hub.requests)
    assert all("authorization" not in r.headers for r in hub.requests)

    # Confirm a Scion UAT fails on role=full (proving the fake mirrors preview.5 behavior)
    uat_client = HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=hub.transport())
    with pytest.raises(HubError, match="project.secret_read"):
        factory.start(root, _ctx(), uat_client, team="cx", agent="esmeralda-lead", issue=43, role="full")


# ------------------------------------------------------------------------------------------
# full bootstrap, idempotency, dry-run
# ------------------------------------------------------------------------------------------


def test_bootstrap_empty_hub_converges_and_second_run_is_noop(root: Path):
    hub = BootstrapFakeHub(
        projects=(),
        default_scratchpad=True,
        users=[{"id": "uid-reconciler", "email": RECONCILER_SA, "role": "user"}],
        brokers=[{"id": "brk-gke-1", "name": "scion-gke-broker", "slug": "scion-gke-broker", "status": "online"}],
        github_installations={"garimpo-builders": 9001},
    )
    client = _iap_client(hub)

    first = factory_bootstrap.bootstrap(
        root,
        _ctx(),
        client,
        broker="scion-gke-broker",
        set_default_broker=True,
    )
    assert first["ok"] and first["failed"] == 0
    assert hub.default_scratchpad is False
    assert set(hub.projects) == {"garimpo-builders", "cx-factory"}
    # All SAs registered and verified
    for slug in ("garimpo-builders", "cx-factory"):
        pid = f"pid-{slug}"
        assert hub.sas[pid] and all(sa["verified"] for sa in hub.sas[pid])
        # Reconciler granted least-privilege project-viewer
        assert any(
            m["principalId"] == "uid-reconciler" and m["roleName"] == "project-viewer"
            for m in hub.members[pid]
        )
        # Broker attached and set as default
        assert any(p["brokerId"] == "brk-gke-1" for p in hub.providers[pid])
        assert hub.projects[slug]["defaultRuntimeBrokerId"] == "brk-gke-1"
        # Catalog sync populated env, skill, templates, settings
        assert hub.env[pid]["ESMERALDA_BILLED_TEAM"] == PROJECTS[slug]["team"]
        assert hub.settings[pid]["defaultGCPIdentityMode"] == "assign"
        assert hub.injected[pid][0]["skillUri"] == factory.SKILL_URI

    # GitHub App: garimpo-builders linked, cx-factory reported as manual step
    assert len(first["manual_steps"]) == 1
    assert first["manual_steps"][0]["kind"] == "github-app-bind"
    assert first["manual_steps"][0]["project"] == "cx-factory"
    assert f"{PUBLIC}/projects/pid-cx-factory" in first["manual_steps"][0]["url"]

    # factory status reports 0 drift!
    assert factory.status(root, _ctx(), client)["in_sync"]

    # Second run is 100% idempotent (ZERO writes!)
    writes_after_first = len(hub.writes)
    second = factory_bootstrap.bootstrap(
        root,
        _ctx(),
        client,
        broker="scion-gke-broker",
        set_default_broker=True,
    )
    assert second["ok"] and second["failed"] == 0
    assert len(hub.writes) == writes_after_first, f"re-run wrote: {hub.writes[writes_after_first:]}"
    non_gh_statuses = {s["status"] for s in second["steps"] if s["step"] != "github_app"}
    assert non_gh_statuses == {"in_sync"}


def test_bootstrap_dry_run_writes_nothing_on_empty_hub(root: Path):
    hub = BootstrapFakeHub(
        projects=(),
        default_scratchpad=True,
        users=[{"id": "uid-reconciler", "email": RECONCILER_SA, "role": "user"}],
        brokers=[{"id": "brk-gke-1", "name": "scion-gke-broker", "slug": "scion-gke-broker", "status": "online"}],
    )
    res = factory_bootstrap.bootstrap(
        root,
        _ctx(),
        _iap_client(hub),
        broker="scion-gke-broker",
        set_default_broker=True,
        dry_run=True,
    )
    assert res["ok"] and res["dry_run"]
    assert hub.writes == []
    statuses = {(s["step"], s["status"]) for s in res["steps"]}
    assert ("project_defaults", "would_change") in statuses
    assert ("project", "would_create") in statuses
    assert ("service_account", "would_register") in statuses
    assert ("reconciler_access", "would_grant") in statuses
    assert ("runtime_broker", "would_attach") in statuses
    # Sync preview does not show misleading `[manual] project-missing`
    assert all(p.get("pending_project_create") for p in res["sync"]["projects"])
    text = factory_bootstrap.format_bootstrap(res)
    assert "dry run" in text.lower() and "would sync after creation" in text


def test_bootstrap_reconciler_not_provisioned_prints_gcloud_hint(root: Path):
    hub = BootstrapFakeHub(projects=("cx-factory",), users=[])
    res = factory_bootstrap.bootstrap(root, _ctx(), _iap_client(hub), team="cx")
    assert res["ok"] and res["failed"] == 0
    rec_step = next(s for s in res["steps"] if s["step"] == "reconciler_access")
    assert rec_step["status"] == "pending_user"
    expected_cmd = (
        f"gcloud run jobs execute esmeralda-factory-reconcile-dev --region us-central1 "
        f"--project {GOVERNANCE_PROJECT} --wait"
    )
    assert rec_step["command"] == expected_cmd
    assert any(m["kind"] == "reconciler-provision" and m["command"] == expected_cmd for m in res["manual_steps"])
    text = factory_bootstrap.format_bootstrap(res)
    assert expected_cmd in text


def test_bootstrap_broker_offline_or_missing_waits_gracefully(root: Path):
    hub = BootstrapFakeHub(
        projects=("cx-factory",),
        brokers=[{"id": "brk-gke-1", "name": "scion-gke-broker", "slug": "scion-gke-broker", "status": "offline"}],
    )
    res_offline = factory_bootstrap.bootstrap(
        root, _ctx(), _iap_client(hub), team="cx", broker="scion-gke-broker", set_default_broker=True
    )
    assert res_offline["ok"]
    brk_step = next(s for s in res_offline["steps"] if s["step"] == "runtime_broker")
    assert brk_step["status"] == "waiting" and "offline" in brk_step["detail"]
    assert hub.providers == {}

    res_missing = factory_bootstrap.bootstrap(root, _ctx(), _iap_client(hub), team="cx", broker="no-such-broker")
    assert res_missing["ok"]
    brk_missing = next(s for s in res_missing["steps"] if s["step"] == "runtime_broker")
    assert brk_missing["status"] == "waiting" and "not registered" in brk_missing["detail"]


def test_bootstrap_github_app_unconfigured_reports_admin_url(root: Path):
    hub = BootstrapFakeHub(projects=("cx-factory",), github_configured=False)
    res = factory_bootstrap.bootstrap(root, _ctx(), _iap_client(hub), team="cx")
    assert res["ok"]
    gh_manual = next(m for m in res["manual_steps"] if m["kind"] == "github-app-configure")
    assert gh_manual["url"] == f"{PUBLIC}/admin/server-config"
    assert gh_manual["project_url"] == f"{PUBLIC}/projects/pid-cx-factory"


def test_bootstrap_all_github_linked_reports_no_manual_steps(root: Path):
    hub = BootstrapFakeHub(
        projects=("cx-factory",),
        users=[{"id": "uid-reconciler", "email": RECONCILER_SA, "role": "user"}],
        github_installations={"cx-factory": 4242},
    )
    res = factory_bootstrap.bootstrap(root, _ctx(), _iap_client(hub), team="cx")
    assert res["ok"] and res["manual_steps"] == []
    assert "No remaining manual steps." in factory_bootstrap.format_bootstrap(res)


def test_integrations_block_parses_gke_and_reconcile(root: Path):
    integ = repo.integrations_block(root, "dev")
    assert integ["scion_gke"] is True
    assert integ["scion_reconcile"] is True
    assert integ["scion_hub_vm"] is True
    assert integ["scion_hub_gke"] is False


def test_load_context_selects_hub_gke_whenever_enabled(tmp_path: Path):
    """hub.gke.enabled (with gke.enabled) selects factories/scion-hub-gke outputs, also during dual-run."""
    env_dir = tmp_path / "infrastructure/live/dev"
    env_dir.mkdir(parents=True)
    for unit, outputs in (
        (
            factory.HUB_UNIT,
            {
                "hub_url": {"value": "https://vm-hub.example.run.app"},
                "factory_admin_sa_email": {"value": f"scion-hub-iac-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"},
                "instance_name": {"value": "scion-hub-iac"},
                "zone": {"value": "us-central1-c"},
            },
        ),
        (
            factory.HUB_GKE_UNIT,
            {
                "hub_url": {"value": "https://gke-hub.example.run.app"},
                "factory_admin_sa_email": {"value": f"scion-hub-gke-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"},
            },
        ),
        (
            factory.PROJECTS_UNIT,
            {
                "factory_project_id": {"value": FACTORY_PROJECT},
                "cx_agents_project_id": {"value": "esm-dev-cx-agents-mock"},
            },
        ),
    ):
        st = tmp_path / "infrastructure/live/.local_states/dev" / unit / "terraform.tfstate"
        st.parent.mkdir(parents=True, exist_ok=True)
        st.write_text(json.dumps({"outputs": outputs, "resources": []}))

    def _write_env(*, vm_on: bool, gke_hub_on: bool, gke_cluster_on: bool = True) -> None:
        (env_dir / "env.yaml").write_text(
            "locals {\n"
            '  region = "us-central1"\n'
            "  integrations = {\n"
            '    enabled = ["scion"]\n'
            "    scion = {\n"
            '      runtime = "vm"\n'
            "      hub = {\n"
            f"        vm  = {{ enabled = {str(vm_on).lower()} }}\n"
            f"        gke = {{ enabled = {str(gke_hub_on).lower()} }}\n"
            "      }\n"
            f"      gke = {{ enabled = {str(gke_cluster_on).lower()} }}\n"
            "    }\n"
            "  }\n"
            "}\n"
        )

    # Default (VM only) stays on factories/scion-hub.
    _write_env(vm_on=True, gke_hub_on=False)
    ctx_vm = factory.load_context(tmp_path, "dev")
    assert ctx_vm.hub_unit == factory.HUB_UNIT
    assert ctx_vm.hub_url == "https://vm-hub.example.run.app"
    assert ctx_vm.factory_admin_sa.startswith("scion-hub-iac-admin@")
    assert ctx_vm.gke_enabled is True
    assert infra.unit_enabled(tmp_path, "dev", factory.HUB_GKE_UNIT) is False

    # Dual-run (both enabled, VM kept as a stopped fallback) prefers the GKE Hub, like the broker's
    # hub_endpoint in factories/scion-gke-k8s: no --hub-url / ESMERALDA_FACTORY_HUB_SA override needed.
    _write_env(vm_on=True, gke_hub_on=True)
    ctx_coexist = factory.load_context(tmp_path, "dev")
    assert ctx_coexist.hub_unit == factory.HUB_GKE_UNIT
    assert ctx_coexist.hub_url == "https://gke-hub.example.run.app"
    assert ctx_coexist.factory_admin_sa == f"scion-hub-gke-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    assert infra.unit_enabled(tmp_path, "dev", factory.HUB_GKE_UNIT) is True
    assert infra.unit_enabled(tmp_path, "dev", factory.HUB_UNIT) is True

    # Cutover complete (hub.gke=true, hub.vm=false) selects factories/scion-hub-gke.
    _write_env(vm_on=False, gke_hub_on=True)
    ctx_gke = factory.load_context(tmp_path, "dev")
    assert ctx_gke.hub_unit == factory.HUB_GKE_UNIT
    assert ctx_gke.hub_url == "https://gke-hub.example.run.app"
    assert ctx_gke.factory_admin_sa == f"scion-hub-gke-admin@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    assert ctx_gke.gke_enabled is True
    assert infra.unit_enabled(tmp_path, "dev", factory.HUB_UNIT) is False

    # hub.gke.enabled without the cluster (gke.enabled = false): the GKE Hub unit is excluded, so the
    # CLI stays on the VM (matching terragrunt.hcl exclude block).
    _write_env(vm_on=True, gke_hub_on=True, gke_cluster_on=False)
    assert infra.unit_enabled(tmp_path, "dev", factory.HUB_GKE_UNIT) is False
    assert factory.load_context(tmp_path, "dev").hub_unit == factory.HUB_UNIT


# ------------------------------------------------------------------------------------------
# CLI wiring
# ------------------------------------------------------------------------------------------


def test_cli_bootstrap_and_iap_audience_wiring(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
):
    hub = BootstrapFakeHub(
        projects=(),
        users=[{"id": "uid-reconciler", "email": RECONCILER_SA, "role": "user"}],
        brokers=[{"id": "brk-gke-1", "name": "scion-gke-broker", "slug": "scion-gke-broker", "status": "online"}],
        github_installations={"cx-factory": 777},
    )
    monkeypatch.setattr(factory, "load_context", lambda *a, **k: _ctx())
    seen_connect: list[tuple[str, str | None, str | None]] = []

    @contextlib.contextmanager
    def fake_connect(
        ctx: factory.Context,
        auth: str = "auto",
        *,
        iap_audience: str | None = None,
        impersonate_sa: str | None = None,
    ):
        seen_connect.append((auth, iap_audience, impersonate_sa))
        yield _iap_client(hub, audience=iap_audience or IAP_CLIENT_ID)

    monkeypatch.setattr(factory, "connect", fake_connect)

    # Dry-run JSON
    admin_sa = f"sa-factory-admin-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    rc = cli.main([
        "factory", "bootstrap", "--env", "dev", "--repo", str(root),
        "--team", "cx", "--auth", "iap", "--iap-audience", IAP_CLIENT_ID,
        "--impersonate-sa", admin_sa,
        "--broker", "scion-gke-broker", "--set-default-broker", "--dry-run", "--json",
    ])
    assert rc == 0
    assert seen_connect[-1] == ("iap", IAP_CLIENT_ID, admin_sa)
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True and dry_out["ok"] is True
    assert hub.writes == []

    # Live run
    rc = cli.main([
        "factory", "bootstrap", "--env", "dev", "--repo", str(root),
        "--team", "cx", "--auth", "iap", "--iap-audience", IAP_CLIENT_ID,
        "--broker", "scion-gke-broker", "--set-default-broker", "--no-default-scratchpad",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Bootstrap complete." in out
    assert hub.default_scratchpad is False
    assert "cx-factory" in hub.projects

    # Failure returns exit 1 (e.g. non-IAP UAT refused on SA registration)
    hub2 = BootstrapFakeHub(projects=("cx-factory",), enforce_iap_for_admin=True)

    @contextlib.contextmanager
    def fake_connect_uat(ctx: factory.Context, auth: str = "auto", *, iap_audience: str | None = None):
        yield HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=hub2.transport())

    monkeypatch.setattr(factory, "connect", fake_connect_uat)
    rc_fail = cli.main([
        "factory", "bootstrap", "--env", "dev", "--repo", str(root),
        "--team", "cx", "--auth", "token", "--json",
    ])
    assert rc_fail == 1
    fail_out = json.loads(capsys.readouterr().out)
    assert fail_out["failed"] > 0 and fail_out["ok"] is False
