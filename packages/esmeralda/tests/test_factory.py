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

"""``esmeralda factory status | sync | start`` against an in-memory fake Scion Hub (no network)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import stat
import urllib.parse
from pathlib import Path

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import envfile, factory, scion_hub
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import HubClient, HubError

PUBLIC = "https://hub.example.test"
FACTORY_PROJECT = "esm-dev-factory-mock"
TOKEN = "scion_pat_" + "x" * 24  # synthetic


@pytest.fixture(autouse=True)
def _no_user_env_file(tmp_path, monkeypatch):
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "no-such-env-file"))


# ------------------------------------------------------------------------------------------
# a tiny repository with a factory catalog
# ------------------------------------------------------------------------------------------

AGENTS = {
    "esmeralda-lead": {"owner_team": "ai-coe", "short": "lead", "scion_template": "apps/factory/agents/esmeralda-lead"},
    "esmeralda-builder": {"owner_team": "platform", "short": "bld",
                          "scion_template": "apps/factory/agents/esmeralda-builder"},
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


@pytest.fixture
def root(tmp_path: Path) -> Path:
    repo_root = tmp_path / "repo"
    (repo_root / "infrastructure" / "live").mkdir(parents=True)
    (repo_root / "infrastructure" / "live" / "root.hcl").write_text("# test checkout\n")
    resolved = repo_root / "catalog" / ".resolved"
    resolved.mkdir(parents=True)
    (resolved / "dev.json").write_text(json.dumps({"factory_agents": AGENTS, "factory_projects": PROJECTS}))
    (resolved / "prd.json").write_text(json.dumps({"factory_agents": {}, "factory_projects": {}}))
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


def _ctx(**kw) -> factory.Context:
    base = dict(env="dev", hub_url=PUBLIC, instance="scion-hub-test", zone="us-central1-c",
                factory_project=FACTORY_PROJECT, vertex_project="esm-dev-cx-agents-mock")
    base.update(kw)
    return factory.Context(**base)


# ------------------------------------------------------------------------------------------
# fake hub
# ------------------------------------------------------------------------------------------


class FakeHub:
    """Enough of the Scion Hub REST API for the factory commands; counts writes."""

    def __init__(self, projects=("garimpo-builders", "cx-factory")):
        self.projects = {slug: f"pid-{slug}" for slug in projects}
        self.env: dict[str, dict[str, str]] = {}
        self.secrets: dict[str, list[str]] = {}
        self.sas: dict[str, list[dict]] = {}
        self.settings: dict[str, dict] = {}
        self.templates: dict[str, dict] = {}
        self.skills: dict[str, dict] = {}
        self.versions: dict[str, list[dict]] = {}
        self.injected: dict[str, list[dict]] = {}
        self.blobs: dict[str, bytes] = {}
        self.agents: list[dict] = []
        self.writes: list[str] = []
        self.requests: list[httpx.Request] = []
        self.refuse_sa_register = False
        self.verify_ok = True
        self._n = 0

    def _id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}-{self._n}"

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901 (a router)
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
            return ok({"user": {"email": "camila.rocha@example.com", "role": "admin"}})
        if path == "/api/v1/projects":
            slug = q.get("slug")
            found = [{"id": pid, "slug": s, "name": s} for s, pid in self.projects.items() if s == slug]
            return ok({"projects": found})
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
            if self.refuse_sa_register:
                return ok({"error": {"message": "gcp_service_account:manage requires an interactive session"}}, 403)
            sa = {"id": self._id("sa"), "email": body["email"], "projectId": body["projectId"], "verified": False}
            self.sas.setdefault(pid, []).append(sa)
            return ok(sa, 201)
        if "/gcp-service-accounts/" in path and path.endswith("/verify"):
            pid, sa_id = path.split("/")[4], path.split("/")[6]
            sa = next(s for s in self.sas[pid] if s["id"] == sa_id)
            sa["verified"] = self.verify_ok
            sa["verificationStatus"] = "verified" if self.verify_ok else "failed"
            return ok(sa)
        if path.endswith("/settings"):
            pid = path.split("/")[4]
            if method == "PUT":
                self.settings.setdefault(pid, {}).update(body)
            return ok(self.settings.get(pid, {}))
        if path == "/api/v1/templates":
            if method == "GET":
                found = [t for t in self.templates.values()
                         if t["projectId"] == q.get("projectId") and t["name"] == q.get("name")]
                return ok({"templates": [{k: v for k, v in t.items() if k != "files"} for t in found]})
            tpl = {"id": self._id("tpl"), "name": body["name"], "projectId": body["projectId"],
                   "scopeId": body["projectId"], "harness": body["harness"]}
            self.templates[tpl["id"]] = tpl
            return ok({"template": tpl}, 201)
        if path.startswith("/api/v1/templates/"):
            parts = path.split("/")
            tpl = self.templates[parts[4]]
            if len(parts) == 5:
                return ok({"template": tpl})
            if parts[5] == "upload":
                return ok({"uploadId": "up-1", "uploadUrls": [
                    # absolute URL under the hub's public URL: the client must rewrite it to its base URL
                    {"path": f["path"], "url": f"{PUBLIC}/blobs/{tpl['id']}/{f['path']}", "method": "PUT"}
                    for f in body["files"]]})
            if parts[5] == "finalize":
                self._check_blobs(tpl["id"], body["manifest"]["files"])
                tpl["files"] = body["manifest"]["files"]
                return ok({"contentHash": "sha256:" + "0" * 64})
        if path == "/api/v1/skills":
            if method == "GET":
                return ok({"skills": [s for s in self.skills.values()
                                      if s["scopeId"] == q.get("scopeId") and s["name"] == q.get("name")]})
            skill = {"id": self._id("skill"), "name": body["name"], "scopeId": body["scopeId"]}
            self.skills[skill["id"]] = skill
            return ok({"skill": skill}, 201)
        if path.startswith("/api/v1/skills/"):
            parts = path.split("/")
            sid = parts[4]
            if parts[5] == "versions" and method == "GET":
                return ok({"items": self.versions.get(sid, [])})
            if parts[5] == "versions":
                return ok({"version": {"version": body["version"]}, "uploadUrls": [
                    {"path": f["path"], "url": f"/blobs/{sid}/{f['path']}", "method": "PUT"} for f in body["files"]]})
            if parts[5] == "finalize":
                self._check_blobs(sid, body["manifest"]["files"])
                self.versions.setdefault(sid, []).append(
                    {"version": body["version"], "status": "published", "files": body["manifest"]["files"]})
                return ok({"contentHash": "sha256:" + "1" * 64})
        if path.endswith("/injected-skills"):
            pid = path.split("/")[4]
            if method == "POST":
                self.injected.setdefault(pid, []).append({"id": self._id("inj"), "skillUri": body["skillUri"]})
            return ok({"entries": self.injected.get(pid, [])})
        if path.endswith("/agents") and method == "POST":
            agent = {"id": self._id("agent"), "name": body["name"], "phase": "provisioning"}
            self.agents.append(body)
            return ok({"agent": agent, "warnings": []}, 201)
        if "/agents/" in path and method == "GET":
            ref = path.rsplit("/", 1)[1]
            name = self.agents[-1]["name"] if self.agents else ref
            return ok({"agent": {"id": ref, "name": name, "phase": "running"}})
        if path.startswith("/blobs/") and method == "PUT":
            self.blobs[path[len("/blobs/"):]] = request.content
            return httpx.Response(200)
        return ok({"error": {"message": f"no route {method} {path}"}}, 404)

    def _check_blobs(self, owner: str, manifest: list[dict]) -> None:
        for f in manifest:
            data = self.blobs[f"{owner}/{f['path']}"]
            assert "sha256:" + hashlib.sha256(data).hexdigest() == f["hash"]


def _client(hub: FakeHub, base: str = PUBLIC) -> HubClient:
    return HubClient(base, scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=hub.transport())


# ------------------------------------------------------------------------------------------
# desired state
# ------------------------------------------------------------------------------------------


def test_desired_state_from_the_catalog(root):
    desired = factory.desired_state(root, _ctx())
    spec = desired.projects["garimpo-builders"]
    assert spec.env["ESMERALDA_BILLED_TEAM"] == "garimpo"
    assert spec.env["ESMERALDA_BILLED_COST_CENTER"] == "cc-garimpo"
    assert spec.env["FACTORY_SA_ESMERALDA_BUILDER"] == f"fa-gp-bld-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    assert spec.env["GOOGLE_CLOUD_PROJECT"] == "esm-dev-cx-agents-mock"
    assert spec.env["GOOGLE_VERTEX_BASE_URL"] == factory.DEFAULT_VERTEX_BASE_URL
    assert spec.lead_account == f"fa-gp-lead-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    # tests/ stays in the repository
    assert [f.path for f in spec.templates["esmeralda-builder"]] == ["scion-agent.yaml", "system-prompt.md"]
    # the cx project only runs agents cx may pay for
    assert set(desired.projects["cx-factory"].templates) == {"esmeralda-lead"}


def test_team_filter_and_errors(root):
    assert set(factory.desired_state(root, _ctx(), team="garimpo").projects) == {"garimpo-builders"}
    assert set(factory.desired_state(root, _ctx(), team="cx-factory").projects) == {"cx-factory"}
    with pytest.raises(OpsError, match="no factory Scion project"):
        factory.desired_state(root, _ctx(), team="nobody")
    with pytest.raises(OpsError, match="policy.factory.enabled"):
        factory.desired_state(root, _ctx(env="prd"))
    with pytest.raises(OpsError, match="factory_project"):
        factory.desired_state(root, _ctx(factory_project=""))


def test_offline_dry_run_never_contacts_the_hub(root):
    data = factory.sync(root, _ctx(), None, dry_run=True)
    assert data["offline"] and data["dry_run"]
    project = next(p for p in data["projects"] if p["project"] == "garimpo-builders")
    assert project["templates"] == {"esmeralda-builder": 2, "esmeralda-lead": 2}
    assert project["settings"]["defaultGCPIdentityMode"] == "assign"
    text = factory.format_sync(data)
    assert "offline dry run" in text and "ESMERALDA_BILLED_TEAM=garimpo" in text
    with pytest.raises(OpsError, match="--dry-run"):
        factory.sync(root, _ctx(), None, dry_run=False)


# ------------------------------------------------------------------------------------------
# status / sync
# ------------------------------------------------------------------------------------------


def test_status_reports_drift_on_an_empty_project(root):
    hub = FakeHub()
    data = factory.status(root, _ctx(), _client(hub), team="garimpo")
    assert not data["in_sync"]
    assert data["hub"]["user"] == "camila.rocha@example.com"
    kinds = {d["kind"] for d in data["projects"][0]["drift"]}
    assert {"env", "sa-register", "settings", "skill", "skill-inject", "template"} <= kinds
    assert hub.writes == [], "status must not write"
    assert "drift item" in factory.format_status(data)


def test_sync_dry_run_changes_nothing(root):
    hub = FakeHub()
    data = factory.sync(root, _ctx(), _client(hub), dry_run=True)
    assert hub.writes == []
    results = {r["result"] for p in data["projects"] for r in p["items"]}
    assert results == {"would fix"}
    assert "No agents were started." in factory.format_sync(data)


def test_sync_converges_and_is_idempotent(root):
    hub = FakeHub()
    first = factory.sync(root, _ctx(), _client(hub))
    assert first["failed"] == 0
    pid = "pid-garimpo-builders"
    assert hub.env[pid]["ESMERALDA_BILLED_TEAM"] == "garimpo"
    assert hub.env[pid]["FACTORY_SA_ESMERALDA_LEAD"].startswith("fa-gp-lead-dev@")
    assert all(sa["verified"] for sa in hub.sas[pid])
    lead_id = next(sa["id"] for sa in hub.sas[pid] if sa["email"].startswith("fa-gp-lead-dev@"))
    assert hub.settings[pid] == {"defaultHarnessConfig": "gemini-cli", "maxAgentRole": "full",
                                 "defaultAgentRole": "baseline", "defaultGCPIdentityMode": "assign",
                                 "defaultGCPIdentityServiceAccountID": lead_id}
    assert {t["name"] for t in hub.templates.values() if t["projectId"] == pid} == set(AGENTS)
    assert hub.injected[pid][0]["skillUri"] == factory.SKILL_URI
    # uploads to the hub's public URL were sent to the client's base URL with the credentials
    blob_puts = [r for r in hub.requests if r.url.path.startswith("/blobs/")]
    assert blob_puts and all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in blob_puts)

    writes = len(hub.writes)
    assert factory.status(root, _ctx(), _client(hub))["in_sync"]
    again = factory.sync(root, _ctx(), _client(hub))
    assert all(not p["items"] for p in again["projects"])
    assert len(hub.writes) == writes, "a second sync must not write"
    assert hub.agents == [], "sync never starts agents"


def test_changed_template_is_reuploaded(root):
    hub = FakeHub()
    factory.sync(root, _ctx(), _client(hub), team="cx")
    (root / "apps/factory/agents/esmeralda-lead/system-prompt.md").write_text("You are the lead, v2.\n")
    drift = factory.status(root, _ctx(), _client(hub), team="cx")["projects"][0]["drift"]
    assert [(d["kind"], d["subject"]) for d in drift] == [("template", "esmeralda-lead")]
    assert "~system-prompt.md" in drift[0]["detail"]
    factory.sync(root, _ctx(), _client(hub), team="cx")
    assert factory.status(root, _ctx(), _client(hub), team="cx")["in_sync"]


def test_changed_skill_without_version_bump_is_flagged(root):
    hub = FakeHub()
    factory.sync(root, _ctx(), _client(hub), team="cx")
    (root / factory.SKILL_DIR / "SKILL.md").write_text("---\ndescription: changed\n---\n")
    drift = factory.status(root, _ctx(), _client(hub), team="cx")["projects"][0]["drift"]
    assert [d["kind"] for d in drift] == ["skill-version-reused"] and drift[0]["manual"]
    assert factory.status(root, _ctx(), _client(hub), team="cx", skill_version="9.9.9")["projects"][0]["drift"][0][
        "kind"] == "skill"


def test_missing_project_is_a_manual_step(root):
    hub = FakeHub(projects=("cx-factory",))
    data = factory.sync(root, _ctx(), _client(hub))
    garimpo = next(p for p in data["projects"] if p["project"] == "garimpo-builders")
    assert [(r["kind"], r["result"]) for r in garimpo["items"]] == [("project-missing", "manual")]
    assert data["failed"] == 0


def test_refused_service_account_registration_explains_the_manual_step(root):
    hub = FakeHub()
    hub.refuse_sa_register = True
    data = factory.sync(root, _ctx(), _client(hub), team="cx")
    failed = [r for r in data["projects"][0]["items"] if r["result"] == "failed"]
    assert failed and "GCP Service Accounts" in failed[0]["error"]
    assert data["failed"] == len(failed)
    # assign mode needs a verified default account, so it waits; the rest of the project synced
    assert hub.settings["pid-cx-factory"] == {"defaultHarnessConfig": "gemini-cli", "maxAgentRole": "full",
                                              "defaultAgentRole": "baseline"}
    assert TOKEN not in json.dumps(data)


def test_github_token_secret_is_reported(root):
    hub = FakeHub()
    hub.secrets["pid-cx-factory"] = ["GITHUB_TOKEN"]
    drift = factory.status(root, _ctx(), _client(hub), team="cx")["projects"][0]["drift"]
    assert any(d["kind"] == "secret-present" and d["manual"] for d in drift)


# ------------------------------------------------------------------------------------------
# start
# ------------------------------------------------------------------------------------------


def test_start_request_uses_the_teams_service_account(root):
    slug, body = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-lead", issue=42)
    assert slug == "garimpo-builders"
    assert body["name"] == "lead-42"
    assert body["gcp_identity"] == {"metadata_mode": "assign",
                                    "service_account_id": f"fa-gp-lead-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"}
    assert body["labels"] == {"esmeralda-team": "garimpo", "esmeralda-agent": "esmeralda-lead",
                              "esmeralda-issue": "42"}
    assert body["agentRole"] == "full" and "#42" in body["task"]
    assert body["acceptAsyncLaunch"] is True
    _, builder = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix", now=0)
    assert "agentRole" not in builder and builder["name"] == "bld-19700101-000000"
    assert builder["acceptAsyncLaunch"] is True
    with pytest.raises(OpsError, match="may not pay"):
        factory.start_request(root, _ctx(), team="cx", agent="esmeralda-builder", task="x")
    with pytest.raises(OpsError, match="unknown factory agent"):
        factory.start_request(root, _ctx(), team="cx", agent="nope", task="x")
    with pytest.raises(OpsError, match="--task"):
        factory.start_request(root, _ctx(), team="cx", agent="esmeralda-lead")


def test_start_request_declares_the_run_origin_as_request_env(root):
    """The in-container proxies send X-Esmeralda-Origin: cli and X-Esmeralda-Issue from this request env."""
    _, lead = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-lead", issue=42)
    assert lead["config"] == {"env": {"ESMERALDA_ORIGIN": "cli", "ESMERALDA_ISSUE": "42"}}
    _, builder = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix")
    assert builder["config"] == {"env": {"ESMERALDA_ORIGIN": "cli"}}


def _with_builder_harnesses(root: Path, harnesses: list[str]) -> None:
    agents = json.loads(json.dumps(AGENTS))
    agents["esmeralda-builder"]["scion_harnesses"] = harnesses
    (root / "catalog/.resolved/dev.json").write_text(json.dumps({"factory_agents": agents, "factory_projects": PROJECTS}))


def test_start_request_runs_the_default_harness_unless_asked(root):
    _with_builder_harnesses(root, ["gemini-cli", "antigravity"])
    _, default = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix")
    assert "harnessConfig" not in default and default["config"] == {"env": {"ESMERALDA_ORIGIN": "cli"}}
    assert "esmeralda-harness" not in default["labels"]
    _, explicit = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix",
                                        harness="gemini-cli")
    assert explicit == {**default, "name": explicit["name"]}


def test_start_request_on_the_antigravity_harness(root):
    _with_builder_harnesses(root, ["gemini-cli", "antigravity"])
    _, body = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix",
                                    harness="antigravity")
    assert body["harnessConfig"] == "antigravity"
    assert body["config"]["harness_config"] == "antigravity"
    assert body["config"]["model"] == factory.HARNESS_DEFAULT_MODELS["antigravity"] == "gemini-4-neon"
    assert body["labels"]["esmeralda-harness"] == "antigravity"
    # same template and the same service account as the gemini-cli runs
    assert body["template"] == "esmeralda-builder"
    assert body["gcp_identity"]["service_account_id"] == f"fa-gp-bld-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"
    _, hydrogen = factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix",
                                        harness="antigravity", model="gemini-4-hydrogen")
    assert hydrogen["config"]["model"] == "gemini-4-hydrogen"
    dry = factory.start(root, _ctx(), None, team="garimpo", agent="esmeralda-builder", task="fix",
                        harness="antigravity", dry_run=True)
    assert "harness antigravity" in factory.format_start(dry) and "model gemini-4-neon" in factory.format_start(dry)


def test_start_request_refuses_a_harness_the_catalog_does_not_allow(root):
    with pytest.raises(OpsError, match="may not run on harness 'antigravity'"):
        factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-builder", task="fix",
                              harness="antigravity")
    _with_builder_harnesses(root, ["gemini-cli", "antigravity"])
    with pytest.raises(OpsError, match="may not run on harness 'antigravity'"):
        factory.start_request(root, _ctx(), team="garimpo", agent="esmeralda-lead", issue=1, harness="antigravity")


def test_sync_creates_templates_with_the_agents_default_harness(root):
    agents = json.loads(json.dumps(AGENTS))
    agents["esmeralda-builder"]["scion_harnesses"] = ["antigravity", "gemini-cli"]
    (root / "catalog/.resolved/dev.json").write_text(json.dumps({"factory_agents": agents, "factory_projects": PROJECTS}))
    hub = FakeHub()
    factory.sync(root, _ctx(), _client(hub), team="garimpo")
    created = [json.loads(r.content) for r in hub.requests if r.method == "POST" and r.url.path.endswith("/templates")]
    assert {c["name"]: c["harness"] for c in created} == {"esmeralda-builder": "antigravity",
                                                         "esmeralda-lead": "gemini-cli"}
    # the project default stays gemini-cli
    assert hub.settings["pid-garimpo-builders"]["defaultHarnessConfig"] == "gemini-cli"


def test_start_dry_run_and_real_start_on_the_fake_hub(root):
    hub = FakeHub()
    dry = factory.start(root, _ctx(), _client(hub), team="cx", agent="esmeralda-lead", issue=7, dry_run=True)
    assert dry["dry_run"] and hub.writes == [] and "Would start" in factory.format_start(dry)
    with pytest.raises(OpsError, match="factory sync"):
        factory.start(root, _ctx(), _client(hub), team="cx", agent="esmeralda-lead", issue=7)
    factory.sync(root, _ctx(), _client(hub), team="cx")
    data = factory.start(
        root, _ctx(), _client(hub), team="cx", agent="esmeralda-lead", issue=7,
        poll_initial=0.0, sleep=lambda _: None,
    )
    assert data["agent"]["url"] == f"{PUBLIC}/agents/{data['agent']['id']}"
    assert data["agent"]["phase"] == "running"
    assert hub.agents[0]["projectId"] == "pid-cx-factory" and hub.agents[0]["template"] == "esmeralda-lead"
    assert hub.agents[0]["acceptAsyncLaunch"] is True
    assert "Started" in factory.format_start(data)
    assert data["recovered_after_timeout"] is False


def test_start_recovers_agent_created_before_read_timeout(root):
    hub = FakeHub()
    factory.sync(root, _ctx(), _client(hub), team="cx")
    client = _client(hub)
    seen_timeouts: list[float | None] = []
    clock = [0.0]

    def advance(dt: float) -> None:
        clock[0] += dt

    def slow_create(pid, body, *, timeout=None):
        seen_timeouts.append(timeout)
        assert body["acceptAsyncLaunch"] is True
        raise scion_hub.HubError("Hub POST /agents: ReadTimeout: The read operation timed out")

    poll_phases = iter(["provisioning", "running"])
    client.create_agent = slow_create  # type: ignore[method-assign]
    client.get_agent = lambda pid, _ref: {"id": "ag-cold-1", "slug": "lead-270", "phase": next(poll_phases, "running")}  # type: ignore[method-assign]
    data = factory.start(
        root, _ctx(), client, team="cx", agent="esmeralda-lead", issue=270,
        poll_initial=1.0, poll_max=2.0, sleep=advance, monotonic=lambda: clock[0],
    )
    assert seen_timeouts == [factory.START_TIMEOUT]
    assert data["recovered_after_timeout"] is True
    assert data["agent"] == {
        "id": "ag-cold-1",
        "name": "lead-270",
        "phase": "running",
        "url": f"{PUBLIC}/agents/ag-cold-1",
    }
    assert any("read timeout" in w for w in data["warnings"])

    # Recover HTTP 504 start_outcome_unknown using error.details.agentId and poll to running.
    looked_up: list[str] = []
    unknown_phases = iter(["starting", "running"])

    def hub_504_unknown(pid, body, *, timeout=None):
        seen_timeouts.append(timeout)
        raise scion_hub.HubError(
            "Hub POST /agents failed (HTTP 504): start outcome unknown",
            status=504,
            code="start_outcome_unknown",
            details={"agentId": "ag-uuid-504", "phase": "starting", "warnings": ["broker slow"]},
        )

    def get_by_ref(pid, ref):
        looked_up.append(ref)
        return {"id": "ag-uuid-504", "name": "lead-270", "phase": next(unknown_phases, "running")}

    client.create_agent = hub_504_unknown  # type: ignore[method-assign]
    client.get_agent = get_by_ref  # type: ignore[method-assign]
    data_504 = factory.start(
        root, _ctx(), client, team="cx", agent="esmeralda-lead", issue=270,
        poll_initial=1.0, poll_max=2.0, sleep=advance, monotonic=lambda: clock[0],
    )
    assert data_504["recovered_after_timeout"] is True
    assert data_504["agent"]["id"] == "ag-uuid-504"
    assert data_504["agent"]["phase"] == "running"
    assert looked_up == ["ag-uuid-504", "ag-uuid-504"]
    assert any("start_outcome_unknown" in w for w in data_504["warnings"])
    assert "broker slow" in data_504["warnings"]

    # Also verify HubClient.request parses error.code and error.details from real HTTP 504 JSON.
    def handler_504(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            504,
            json={
                "error": {
                    "code": "start_outcome_unknown",
                    "message": "dispatch timed out",
                    "details": {"agentId": "ag-wire-504", "phase": "provisioning"},
                }
            },
        )

    wire_client = HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), transport=httpx.MockTransport(handler_504))
    with pytest.raises(scion_hub.HubError) as exc_info:
        wire_client.create_agent("pid-1", {"name": "lead-270"})
    assert exc_info.value.status == 504
    assert exc_info.value.code == "start_outcome_unknown"
    assert exc_info.value.details == {"agentId": "ag-wire-504", "phase": "provisioning"}

    # Generic HTTP 504 without start_outcome_unknown still recovers by slug and reports warning if unsettled.
    clock[0] = 0.0

    def hub_504_generic(pid, body, *, timeout=None):
        seen_timeouts.append(timeout)
        raise scion_hub.HubError("Hub POST /agents failed (HTTP 504): runtime broker did not answer", status=504)

    client.create_agent = hub_504_generic  # type: ignore[method-assign]
    client.get_agent = lambda pid, slug: {"id": "ag-cold-2", "slug": slug, "phase": "provisioning"}  # type: ignore[method-assign]
    data_unsettled = factory.start(
        root, _ctx(), client, team="cx", agent="esmeralda-lead", issue=270,
        timeout=5.0, poll_initial=3.0, poll_max=5.0, sleep=advance, monotonic=lambda: clock[0],
    )
    assert data_unsettled["recovered_after_timeout"] is True
    assert data_unsettled["agent"]["phase"] == "provisioning"
    assert any("HTTP 504" in w for w in data_unsettled["warnings"])
    assert any("still in phase 'provisioning'" in w for w in data_unsettled["warnings"])

    # If the agent was NOT created on the hub, re-raise the original timeout error.
    client.create_agent = slow_create  # type: ignore[method-assign]
    def missing_agent(pid, slug):
        raise scion_hub.HubError("not found", status=404)

    client.get_agent = missing_agent  # type: ignore[method-assign]
    with pytest.raises(scion_hub.HubError, match="ReadTimeout"):
        factory.start(root, _ctx(), client, team="cx", agent="esmeralda-lead", issue=270, timeout=240.0)
    assert seen_timeouts[-1] == 240.0


def test_hub_upload_upgrades_same_host_http_and_rejects_redirects():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v1/redirect":
            return httpx.Response(302, headers={"location": "https://other.example/x"}, text="Redirecting")
        return httpx.Response(200)

    client = HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=httpx.MockTransport(handler))
    # Hub behind an IAP proxy with an HTTP backend hop emits http://<same-host>/...
    http_url = PUBLIC.replace("https://", "http://") + "/api/v1/skills/s1/files/SKILL.md?version=1.3.0"
    client.upload(http_url, "PUT", {"Content-Type": "application/octet-stream"}, b"hello")
    assert len(seen) == 1
    assert str(seen[0].url) == f"{PUBLIC}/api/v1/skills/s1/files/SKILL.md?version=1.3.0"
    assert seen[0].headers.get("authorization") == f"Bearer {TOKEN}"

    # External signed URL keeps its host and never receives hub credentials.
    client.upload("http://storage.example/signed", "PUT", {}, b"data")
    assert str(seen[1].url) == "http://storage.example/signed"
    assert "authorization" not in seen[1].headers

    # 3xx redirect fails loudly instead of silently succeeding before /finalize.
    with pytest.raises(scion_hub.HubError, match="HTTP 302"):
        client.upload(f"{PUBLIC}/api/v1/redirect", "PUT", {}, b"data")


@pytest.mark.parametrize("bad_task", ["Run `make test`", "Check $(date)", "Read ${HOME}"])
def test_start_rejects_shell_metachars_by_default(root, monkeypatch, bad_task):
    with pytest.raises(OpsError, match="shell expansion metacharacter"):
        factory.start_request(root, _ctx(), team="cx", agent="esmeralda-lead", issue=270, task=bad_task)
    # Explicit override permits the task (human-only flag).
    _, body = factory.start_request(
        root, _ctx(), team="cx", agent="esmeralda-lead", issue=270, task=bad_task, allow_shell_metachars=True
    )
    assert bad_task in body["task"]

    # CLI exits 2 on rejected task text and 0 with --allow-shell-metachars --dry-run.
    monkeypatch.setattr(factory, "load_context", lambda *a, **k: _ctx())
    base = ["factory", "start", "--env", "dev", "--repo", str(root), "--team", "cx",
            "--agent", "esmeralda-lead", "--issue", "270", "--dry-run", "--task", bad_task]
    assert cli.main(base) == 2
    assert cli.main([*base, "--allow-shell-metachars"]) == 0


@pytest.mark.parametrize(
    ("task", "kind", "token"),
    [
        ("Write the review to /tmp/review.md", "absolute path", "/tmp/"),
        ("Use the binary in /usr/local/bin for the proxy", "absolute path", "/usr/"),
        ("Run pytest with --frozen and --all-extras", "long CLI flag", "--all-extras"),
        ("Pass --no-sync to uv", "long CLI flag", "--no-sync"),
    ],
)
def test_start_warns_on_absolute_paths_and_long_flags_in_task(root, monkeypatch, capsys, task, kind, token):
    warnings = factory.task_text_warnings(task)
    assert len(warnings) == 1 and kind in warnings[0] and token in warnings[0]
    assert "untrusted" in warnings[0] and "task.md" in warnings[0]
    # A warning, never a rejection: the request is built and the task is delivered unchanged.
    _, body = factory.start_request(root, _ctx(), team="cx", agent="esmeralda-lead", issue=270, task=task)
    assert task in body["task"]
    dry = factory.start(root, _ctx(), None, team="cx", agent="esmeralda-lead", issue=270, task=task, dry_run=True)
    assert dry["warnings"] == warnings
    assert token in factory.format_start(dry)

    monkeypatch.setattr(factory, "load_context", lambda *a, **k: _ctx())
    base = [
        "factory",
        "start",
        "--env",
        "dev",
        "--repo",
        str(root),
        "--team",
        "cx",
        "--agent",
        "esmeralda-lead",
        "--issue",
        "270",
        "--dry-run",
        "--task",
        task,
    ]
    assert cli.main(base) == 0
    assert token in capsys.readouterr().out


def test_start_task_warnings_ignore_plain_prose_urls_and_relative_paths(root):
    for task in (
        "Implement slice 1/2 of the issue, see https://github.com/example/repo/issues/1",
        "Edit packages/esmeralda/src/esmeralda/query.py and its tests -- keep it small",
        "Run make test-file T=packages/esmeralda/tests/test_query.py, then make test and make guard",
        None,
        "",
    ):
        assert factory.task_text_warnings(task) == []
    both = factory.task_text_warnings("Copy /tmp/x.txt then run --verbose")
    assert len(both) == 2


def test_real_start_reports_task_warnings_first(root):
    hub = FakeHub()
    factory.sync(root, _ctx(), _client(hub), team="cx")
    data = factory.start(
        root,
        _ctx(),
        _client(hub),
        team="cx",
        agent="esmeralda-lead",
        issue=7,
        task="Write to /tmp/out/",
        poll_initial=0.0,
        sleep=lambda _: None,
    )
    assert data["warnings"] and "/tmp/" in data["warnings"][0]
    assert hub.agents[0]["task"].endswith("Write to /tmp/out/")


# ------------------------------------------------------------------------------------------
# auth and transport
# ------------------------------------------------------------------------------------------


def test_choose_auth():
    env = {scion_hub.TOKEN_VAR: TOKEN}
    assert factory.choose_auth("auto", env) == "tunnel"
    env |= {scion_hub.OAUTH_CLIENT_ID_VAR: "123.apps.example", scion_hub.OAUTH_CLIENT_SECRET_VAR: "s"}
    assert factory.choose_auth("auto", env) == "iap"
    assert factory.choose_auth("token", {}) == "token"
    with pytest.raises(OpsError) as exc:
        factory.choose_auth("auto", {})
    assert scion_hub.TOKEN_VAR in str(exc.value) and scion_hub.OAUTH_CLIENT_ID_VAR in str(exc.value)


def test_tunnel_connection_uses_the_vm_and_the_token(root):
    hub = FakeHub()
    opened = {}

    @contextlib.contextmanager
    def fake_tunnel(instance, zone, project, env=None):
        opened.update(instance=instance, zone=zone, project=project)
        yield "http://127.0.0.1:18080"

    with factory.connect(_ctx(), "auto", transport=hub.transport(), environ={scion_hub.TOKEN_VAR: TOKEN},
                         tunnel=fake_tunnel) as client:
        assert client.base_url == "http://127.0.0.1:18080"
        client.health()
    assert opened == {"instance": "scion-hub-test", "zone": "us-central1-c", "project": FACTORY_PROJECT}
    assert hub.requests[0].url.host == "127.0.0.1"
    assert hub.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "proxy-authorization" not in hub.requests[0].headers
    with pytest.raises(OpsError, match=scion_hub.TOKEN_VAR):
        with factory.connect(_ctx(), "tunnel", environ={}):
            pass


def test_tunnel_command_forwards_the_hub_port_over_iap_ssh():
    cmd = scion_hub.tunnel_command("scion-hub-test", "us-central1-c", FACTORY_PROJECT, 18080)
    assert cmd[:4] == ["gcloud", "compute", "ssh", "scion-hub-test"]
    assert "--tunnel-through-iap" in cmd and "18080:127.0.0.1:8080" in cmd


def test_iap_auth_sends_proxy_authorization_and_caches_nothing_secret_in_repr(tmp_path):
    cache = tmp_path / "oauth.json"
    cache.write_text(json.dumps({"client_id": "123.apps.example", "refresh_token": "1//refresh"}))
    seen = {}

    def token_endpoint(request: httpx.Request) -> httpx.Response:
        seen.update(dict(urllib.parse.parse_qsl(request.content.decode())))
        return httpx.Response(200, json={"id_token": "eyJ.id.token", "expires_in": 3600})

    auth = scion_hub.IapUserAuth("123.apps.example", "secret", cache_path=cache, interactive=False,
                                 http=httpx.Client(transport=httpx.MockTransport(token_endpoint)))
    assert auth.headers() == {"Proxy-Authorization": "Bearer eyJ.id.token"}
    assert seen["grant_type"] == "refresh_token" and seen["refresh_token"] == "1//refresh"
    assert "secret" not in repr(auth) and "refresh" not in repr(auth) and "eyJ" not in repr(auth)
    # a cache for another client, and no terminal: a clear error, no browser
    other = scion_hub.IapUserAuth("456.apps.example", "s", cache_path=cache, interactive=False)
    with pytest.raises(HubError, match="interactive terminal"):
        other.headers()


def test_iap_auth_stores_the_refresh_token_privately(tmp_path):
    cache = tmp_path / "sub" / "oauth.json"
    auth = scion_hub.IapUserAuth("123.apps.example", "s", cache_path=cache)
    auth._store("1//refresh")
    assert stat.S_IMODE(cache.stat().st_mode) == 0o600


def test_uat_never_shows_in_repr_or_errors():
    assert TOKEN not in repr(scion_hub.UatAuth(TOKEN))
    hub = httpx.MockTransport(lambda r: httpx.Response(401, text="Invalid IAP credentials"))
    client = HubClient(PUBLIC, scion_hub.UatAuth(TOKEN), transport=hub)
    with pytest.raises(HubError) as exc:
        client.me()
    assert exc.value.status == 401 and "IAP" in str(exc.value) and TOKEN not in str(exc.value)


def test_foreign_upload_urls_get_no_credentials():
    seen = []
    transport = httpx.MockTransport(lambda r: (seen.append(r), httpx.Response(200))[1])
    client = HubClient("http://127.0.0.1:18080", scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=transport)
    client.upload("https://storage.example.test/bucket/obj?sig=1", "PUT", {"x-goog-meta": "1"}, b"data")
    client.upload(f"{PUBLIC}/blobs/a", "PUT", None, b"data")
    assert "authorization" not in seen[0].headers and seen[0].url.host == "storage.example.test"
    assert seen[1].url.host == "127.0.0.1" and seen[1].headers["authorization"] == f"Bearer {TOKEN}"


def test_manifest_differences():
    entry = scion_hub.FileEntry
    files = [entry("a", 1, "sha256:aa", "0644", b"a"), entry("b", 1, "sha256:bb", "0644", b"b")]
    same = [{"path": "a", "hash": "sha256:aa"}, {"path": "b", "hash": "sha256:bb"}]
    assert scion_hub.manifest_differences(files, same) == []
    other = [{"path": "a", "hash": "sha256:00"}, {"path": "c", "hash": "x"}]
    assert scion_hub.manifest_differences(files, other) == ["~a", "+b", "-c"]
    assert scion_hub.manifest_differences(files, None)


# ------------------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------------------


def test_cli_defaults_match_the_module():
    args = cli._parser().parse_args(["factory", "sync", "--env", "dev"])
    assert args.skill_version == factory.SKILL_VERSION
    help_text = cli._parser()._subparsers._group_actions[0].choices["factory"].format_help()
    assert "status" in help_text and "sync" in help_text and "start" in help_text
    sync_help = cli._parser().parse_args(["factory", "sync"])
    assert sync_help.auth == "auto"


def test_cli_status_exit_codes_and_json(root, monkeypatch, capsys):
    hub = FakeHub()
    monkeypatch.setattr(factory, "load_context", lambda *a, **k: _ctx())

    @contextlib.contextmanager
    def fake_connect(ctx, auth="auto"):
        yield _client(hub)

    monkeypatch.setattr(factory, "connect", fake_connect)
    assert cli.main(["factory", "status", "--env", "dev", "--repo", str(root), "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["drift"] > 0
    assert cli.main(["factory", "sync", "--env", "dev", "--repo", str(root)]) == 0
    capsys.readouterr()
    assert cli.main(["factory", "status", "--env", "dev", "--repo", str(root)]) == 0
    assert "In sync." in capsys.readouterr().out
    assert cli.main(["factory", "start", "--env", "dev", "--repo", str(root), "--team", "cx",
                     "--agent", "esmeralda-lead", "--issue", "3", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["request"]["name"] == "lead-3"
    assert hub.agents == []
    assert cli.main(["factory", "start", "--env", "dev", "--repo", str(root), "--team", "nobody",
                     "--agent", "esmeralda-lead", "--task", "x"]) == 2
    assert "nobody" in capsys.readouterr().err
