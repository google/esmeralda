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

"""``esmeralda factory status | sync | start``: the agent factory's Scion Hub, from the catalog.

Desired state, per team Scion project of the environment (``catalog/.resolved/<env>.json``
``factory_projects``, declared by each team's ``team.yaml`` ``factory.scion_project``):

* one project-scoped template per factory agent the team may pay for (``factory_agents``; the
  agent's ``scion_template`` directory under ``apps/factory/agents/``, ``tests/`` left out);
* the ``esmeralda-rules`` skill (``apps/factory/agents/_shared/skills/``), published and auto-injected;
* project env vars: the model gateway (``GOOGLE_GENAI_USE_VERTEXAI``, ``GOOGLE_VERTEX_BASE_URL``,
  ``GOOGLE_CLOUD_PROJECT``, ``GOOGLE_CLOUD_LOCATION``, ``NODE_EXTRA_CA_CERTS``), the billed team
  (``ESMERALDA_BILLED_TEAM``, ``ESMERALDA_BILLED_COST_CENTER``) and the agent -> service account map
  (``FACTORY_SA_<AGENT>`` = ``fa-<team>-<agent>-<env>@<factory project>``);
* each of those service accounts registered and verified on the project, the project in ``assign``
  mode with the team's lead account as default, and ``defaultHarnessConfig``.

The hub URL, VM and factory project come from Terraform outputs (``factories/scion-hub-gke`` when
the GKE Hub is enabled, else ``factories/scion-hub``; ``layer-1-projects``), never from the
repository. ``sync`` is idempotent: it changes only what
``status`` reports as drift, and never starts agents; ``start`` starts exactly one run.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from esmeralda.ops import repo, scion_hub
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import FileEntry, HubClient, HubError

AGENTS_DIR = Path("apps/factory/agents")
SKILL_NAME = "esmeralda-rules"
SKILL_DIR = AGENTS_DIR / "_shared" / "skills" / SKILL_NAME
SKILL_URI = f"skill://project/{SKILL_NAME}"
SKILL_VERSION = "1.5.0"
START_TIMEOUT = 180.0
START_POLL_INITIAL = 2.0
START_POLL_MAX = 10.0
LAUNCH_SETTLED_PHASES = frozenset(
    {"running", "error", "failed", "stopped", "completed", "suspended", "deleted"}
)
TEMPLATE_EXCLUDED_DIRS = ("tests",)
HARNESS = "gemini-cli"
# Model a run uses when it is started on a non-default harness (``factory start --harness``) without
# --model: the template's model is the gemini-cli one. The antigravity harness runs in gateway mode
# with the models its image pins (scion-antigravity: AGY_LLM_GATEWAY_MODELS / admin_settings.json).
HARNESS_DEFAULT_MODELS = {"antigravity": "gemini-4-neon"}
LEAD_AGENT = "esmeralda-lead"
HUB_UNIT = "layer-5-workloads/factories/scion-hub"
HUB_GKE_UNIT = "layer-5-workloads/factories/scion-hub-gke"
RECONCILE_UNIT = "layer-5-workloads/factories/scion-reconcile"
PROJECTS_UNIT = "layer-1-projects"
DEFAULT_VERTEX_BASE_URL = "http://127.0.0.1:8787"
DEFAULT_VERTEX_LOCATION = "global"
DEFAULT_EXTRA_CA_CERTS = "/etc/esmeralda/internal-ca.pem"
ENV_KEY_RE = re.compile(r"[^A-Z0-9]")
NAME_RE = re.compile(r"[^a-z0-9-]+")
TASK_SHELL_METACHAR_TOKENS: tuple[str, ...] = ("`", "$(", "${")
# Task hygiene warnings (not rejections): the task reaches the agent as fetched text, so gemini-cli
# treats any absolute path or long flag in it as untrusted and asks for confirmation when the agent
# later reuses it in a shell command, which stalls an unattended run.
TASK_ABS_PATH_RE = re.compile(r"(?<![\w:/.~-])/[A-Za-z_][\w.-]*/")
TASK_LONG_FLAG_RE = re.compile(r"(?<![\w-])--[A-Za-z][\w-]*")

# Drift kinds. "manual" findings need a person in the hub UI; the rest `sync` fixes.
MANUAL_KINDS = {"project-missing", "skill-version-reused", "secret-present"}


# ------------------------------------------------------------------------------------------
# catalog
# ------------------------------------------------------------------------------------------


def _resolved(root: Path, env: str) -> dict[str, Any]:
    import json

    path = root / "catalog" / ".resolved" / f"{env}.json"
    if not path.is_file():
        raise OpsError(f"{path.relative_to(root)} not found: run `esmeralda catalog resolve --env {env} --write`")
    return json.loads(path.read_text(encoding="utf-8"))


def load_factory_agents(root: Path, env: str) -> dict[str, dict[str, Any]]:
    """``factory_agents`` of the environment; fails when the factory is off or a template is missing."""
    agents = _resolved(root, env).get("factory_agents") or {}
    if not agents:
        raise OpsError(
            f"catalog/.resolved/{env}.json has no factory_agents: the catalog's policy.factory.enabled is off "
            f"for {env} (catalog/environments/{env}.yaml)"
        )
    for name, agent in agents.items():
        tpl = template_dir(root, agent)
        if not (tpl / "scion-agent.yaml").is_file():
            raise OpsError(f"factory agent {name}: missing template {tpl.relative_to(root)}/scion-agent.yaml")
    return agents


def load_factory_projects(root: Path, env: str) -> dict[str, dict[str, Any]]:
    """``factory_projects``: team Scion project slug -> team, default cost centre, agent -> SA id."""
    return _resolved(root, env).get("factory_projects") or {}


def template_dir(root: Path, agent: dict[str, Any]) -> Path:
    return root / agent["scion_template"]


def agent_harnesses(agent: dict[str, Any]) -> list[str]:
    """Harness-configs a factory agent may run on (catalog ``runtime.scion.harnesses``), default first."""
    return list(agent.get("scion_harnesses") or [HARNESS])


def agent_env_var(name: str) -> str:
    """Project env var holding an agent's service account email: ``FACTORY_SA_<AGENT>``."""
    return "FACTORY_SA_" + ENV_KEY_RE.sub("_", name.upper())


def sa_email(account_id: str, factory_project: str) -> str:
    return f"{account_id}@{factory_project}.iam.gserviceaccount.com"


def agent_sa_mapping(service_accounts: dict[str, str], factory_project: str) -> dict[str, str]:
    """``FACTORY_SA_<AGENT>`` -> service account email, for every agent of a team project."""
    return {agent_env_var(n): sa_email(sa, factory_project) for n, sa in sorted(service_accounts.items())}


def billing_env(project: str, projects: dict[str, dict[str, Any]]) -> dict[str, str]:
    """``ESMERALDA_BILLED_TEAM`` / ``ESMERALDA_BILLED_COST_CENTER`` of a team project ({} if none)."""
    entry = projects.get(project)
    if not entry:
        return {}
    return {"ESMERALDA_BILLED_TEAM": entry["team"], "ESMERALDA_BILLED_COST_CENTER": entry["default_cost_center"]}


def skill_description(root: Path) -> str:
    for line in (root / SKILL_DIR / "SKILL.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("description:"):
            return line.split(":", 1)[1].strip().strip("\"'")
    return "Esmeralda factory engineering rules"


# ------------------------------------------------------------------------------------------
# environment context (Terraform outputs)
# ------------------------------------------------------------------------------------------


@dataclass
class Context:
    """Where the hub is and what the project env vars point at (all from outputs or flags)."""

    env: str
    hub_url: str = ""
    instance: str = ""
    zone: str = ""
    factory_project: str = ""
    vertex_project: str = ""
    governance_project: str = ""
    factory_admin_sa: str = ""
    reconciler_sa: str = ""
    reconcile_job: str = ""
    region: str = ""
    gke_enabled: bool = False
    reconcile_enabled: bool = False
    vertex_location: str = DEFAULT_VERTEX_LOCATION
    vertex_base_url: str = DEFAULT_VERTEX_BASE_URL
    extra_ca_certs: str = DEFAULT_EXTRA_CA_CERTS
    state_repo: str = ""
    hub_unit: str = HUB_UNIT

    def require(self, *names: str) -> None:
        missing = [n for n in names if not getattr(self, n)]
        if missing:
            raise OpsError(
                f"missing {', '.join(missing)} for {self.env}: deploy {self.hub_unit} and {PROJECTS_UNIT} (their outputs "
                "are read from the local state, or from the main checkout's for a worktree), or point --state-repo "
                "at the checkout that holds the state"
            )


def _select_hub_unit(integ: dict[str, Any]) -> str:
    """``factories/scion-hub-gke`` whenever the GKE Hub is enabled (``gke.enabled`` and
    ``hub.gke.enabled``, its unit's exclude condition), also while ``hub.vm.enabled`` keeps the VM as a
    stopped fallback: the broker's ``hub_endpoint`` (``factories/scion-gke-k8s``) and the reconcile job
    (``factories/scion-reconcile``) follow the same rule. Otherwise the hub VM (``factories/scion-hub``)."""
    if bool(integ.get("scion_gke")) and bool(integ.get("scion_hub_gke")):
        return HUB_GKE_UNIT
    return HUB_UNIT


def _outputs(root: Path, env: str, unit: str) -> tuple[dict[str, Any], Path]:
    """A unit's outputs from ``root``, else from the main checkout when ``root`` is a worktree."""
    state = repo.unit_state(root, env, unit)
    if state.outputs:
        return state.outputs, root
    from esmeralda.ops.build import main_checkout

    main = main_checkout(root)
    if main and main != root and (main / repo.LIVE).is_dir():
        other = repo.unit_state(main, env, unit)
        if other.outputs:
            return other.outputs, main
    return {}, root


def load_context(root: Path, env: str, *, state_repo: str | None = None, **overrides: Any) -> Context:
    """Context from the active hub unit (``factories/scion-hub`` or ``factories/scion-hub-gke``),
    ``factories/scion-reconcile`` and ``layer-1-projects`` outputs plus ``env.yaml``, then flag overrides."""
    source = Path(state_repo).expanduser().resolve() if state_repo else root
    integ: dict[str, Any] = {}
    gke_enabled = False
    reconcile_enabled = False
    region = ""
    try:
        integ = repo.integrations_block(root, env)
        gke_enabled = bool(integ.get("scion_gke"))
        reconcile_enabled = bool(integ.get("scion_reconcile"))
        region = repo._hcl_string(repo.env_locals(root, env), "region")
    except (OpsError, OSError):
        pass
    hub_unit = _select_hub_unit(integ)
    hub, used = _outputs(source, env, hub_unit)
    projects, _ = _outputs(source, env, PROJECTS_UNIT)
    reconcile, _ = _outputs(source, env, RECONCILE_UNIT)
    governance_project = str(projects.get("governance_project_id") or "")
    factory_admin_sa = str(hub.get("factory_admin_sa_email") or hub.get("bootstrap_admin_sa_email") or "")
    reconciler_sa = str(reconcile.get("service_account_email") or "")
    if not reconciler_sa and reconcile_enabled and governance_project:
        reconciler_sa = f"sa-factory-reconcile-{env}@{governance_project}.iam.gserviceaccount.com"
    reconcile_job = str(reconcile.get("job_name") or (f"esmeralda-factory-reconcile-{env}" if reconciler_sa else ""))
    ctx = Context(
        env=env,
        hub_url=str(hub.get("hub_url") or ""),
        instance=str(hub.get("instance_name") or ""),
        zone=str(hub.get("zone") or ""),
        factory_project=str(projects.get("factory_project_id") or ""),
        # The llm-gateway allows agent projects as model projects; the hub VM uses the CX one.
        vertex_project=str(projects.get("cx_agents_project_id") or ""),
        governance_project=governance_project,
        factory_admin_sa=factory_admin_sa,
        reconciler_sa=reconciler_sa,
        reconcile_job=reconcile_job,
        region=region,
        gke_enabled=gke_enabled,
        reconcile_enabled=reconcile_enabled,
        state_repo=str(used) if used != root else "",
        hub_unit=hub_unit,
    )
    for key, value in overrides.items():
        if value not in (None, ""):
            setattr(ctx, key, value)
    return ctx


# ------------------------------------------------------------------------------------------
# desired state
# ------------------------------------------------------------------------------------------


@dataclass
class ProjectSpec:
    slug: str
    team: str
    service_accounts: dict[str, str]  # agent -> SA email
    env: dict[str, str]
    templates: dict[str, list[FileEntry]] = field(default_factory=dict)

    @property
    def lead_account(self) -> str:
        return self.service_accounts.get(LEAD_AGENT, "")


@dataclass
class Desired:
    env: str
    projects: dict[str, ProjectSpec]
    skill_files: list[FileEntry]
    skill_version: str
    skill_description: str
    harness: str = HARNESS
    # Template name -> harness the template is created with (the agent's default harness).
    template_harnesses: dict[str, str] = field(default_factory=dict)

    def settings(self) -> dict[str, str]:
        """Project settings besides the default identity: the lead may dispatch children (max role
        ``full``) while agents started without a role get ``baseline`` (cannot start agents)."""
        return {"defaultHarnessConfig": self.harness, "maxAgentRole": "full", "defaultAgentRole": "baseline"}


def team_projects(projects: dict[str, dict[str, Any]], team: str | None) -> dict[str, dict[str, Any]]:
    if not projects:
        raise OpsError("the catalog declares no team Scion project (team.yaml factory.scion_project)")
    if not team:
        return projects
    chosen = {slug: p for slug, p in projects.items() if p.get("team") == team or slug == team}
    if not chosen:
        known = ", ".join(sorted({p.get("team", "") for p in projects.values()})) or "(none)"
        raise OpsError(f"team {team!r} has no factory Scion project in the catalog (teams with one: {known})")
    return chosen


def desired_state(root: Path, ctx: Context, *, team: str | None = None,
                  skill_version: str = SKILL_VERSION) -> Desired:
    agents = load_factory_agents(root, ctx.env)
    chosen = team_projects(load_factory_projects(root, ctx.env), team)
    ctx.require("factory_project", "vertex_project")
    templates = {name: scion_hub.collect_files(template_dir(root, a), TEMPLATE_EXCLUDED_DIRS)
                 for name, a in sorted(agents.items())}
    specs: dict[str, ProjectSpec] = {}
    for slug, entry in sorted(chosen.items()):
        accounts = {a: sa_email(sa, ctx.factory_project) for a, sa in sorted(entry["agents"].items())}
        env_vars = {
            "GOOGLE_GENAI_USE_VERTEXAI": "true",
            "GOOGLE_VERTEX_BASE_URL": ctx.vertex_base_url,
            "GOOGLE_CLOUD_PROJECT": ctx.vertex_project,
            "GOOGLE_CLOUD_LOCATION": ctx.vertex_location,
            **({"NODE_EXTRA_CA_CERTS": ctx.extra_ca_certs} if ctx.extra_ca_certs else {}),
            **billing_env(slug, chosen),
            **agent_sa_mapping(entry["agents"], ctx.factory_project),
        }
        specs[slug] = ProjectSpec(slug, entry["team"], accounts, env_vars,
                                  {a: templates[a] for a in accounts if a in templates})
    skill_dir = root / SKILL_DIR
    if not (skill_dir / "SKILL.md").is_file():
        raise OpsError(f"missing skill {SKILL_DIR}/SKILL.md")
    return Desired(ctx.env, specs, scion_hub.collect_files(skill_dir), skill_version, skill_description(root),
                   template_harnesses={name: agent_harnesses(a)[0] for name, a in sorted(agents.items())})


# ------------------------------------------------------------------------------------------
# drift
# ------------------------------------------------------------------------------------------


@dataclass
class Item:
    """One drift finding on a project; ``apply`` fixes it (None: manual or informational)."""

    project: str
    kind: str
    subject: str
    detail: str
    apply: Callable[[], str] | None = field(default=None, repr=False)

    def as_dict(self) -> dict[str, Any]:
        return {"project": self.project, "kind": self.kind, "subject": self.subject, "detail": self.detail,
                "manual": self.kind in MANUAL_KINDS}


def _verified(sa: dict[str, Any]) -> bool:
    return bool(sa.get("verified")) or str(sa.get("verificationStatus") or "").lower() == "verified"


def plan_project(client: HubClient, desired: Desired, spec: ProjectSpec, ctx: Context) -> list[Item]:
    """What differs between the hub and ``spec`` (reads only); each fixable item carries its write."""
    slug = spec.slug
    project = client.find_project(slug)
    if project is None:
        return [Item(slug, "project-missing", slug,
                     f"create project '{slug}' in the hub UI (team {spec.team}), then run sync again")]
    pid = project["id"]
    items: list[Item] = []

    # env vars (plain values: service account emails, team names, gateway settings; no secrets)
    current_env = client.list_env(pid)
    for key, value in spec.env.items():
        have = current_env.get(key, {}).get("value")
        if have != value:
            what = "missing" if key not in current_env else "outdated"
            items.append(Item(slug, "env", key, f"{what}: set to {value}",
                              lambda k=key, v=value: (client.set_env(pid, k, v), f"set {k}")[1]))

    if "GITHUB_TOKEN" in _safe(lambda: client.list_secrets(pid), []):
        items.append(Item(slug, "secret-present", "GITHUB_TOKEN",
                          "a project-wide GITHUB_TOKEN secret is stored: agents should only get the GitHub App "
                          "installation token; remove it in the hub UI unless intended"))

    # service accounts: registered + verified, then assign mode with the lead's account as default
    registered = {str(sa.get("email", "")).lower(): sa for sa in client.list_service_accounts(pid)}
    for agent, email in spec.service_accounts.items():
        sa = registered.get(email.lower())
        if sa is None:
            items.append(Item(slug, "sa-register", email, f"register and verify ({agent})",
                              lambda e=email, a=agent: _register(client, pid, e, ctx.factory_project, a)))
        elif not _verified(sa):
            items.append(Item(slug, "sa-verify", email, f"registered, not verified ({agent})",
                              lambda s=sa: _verify(client, pid, s)))

    settings = client.get_settings(pid)
    lead = registered.get(spec.lead_account.lower()) if spec.lead_account else None
    wanted: dict[str, Any] = {k: v for k, v in desired.settings().items() if settings.get(k) != v}
    if spec.lead_account and (settings.get("defaultGCPIdentityMode") != "assign" or (
            lead is not None and settings.get("defaultGCPIdentityServiceAccountID") != lead.get("id"))):
        wanted["defaultGCPIdentityMode"] = "assign"
    if wanted:
        items.append(Item(slug, "settings", ", ".join(sorted(wanted)),
                          "; ".join(f"{k}={v}" for k, v in sorted(wanted.items())) +
                          (" (default service account: the lead's)" if "defaultGCPIdentityMode" in wanted else ""),
                          lambda w=wanted: _put_settings(client, pid, spec, w)))

    items.extend(_plan_skill(client, desired, slug, pid))
    items.extend(_plan_templates(client, desired, spec, pid))
    return items


def _plan_skill(client: HubClient, desired: Desired, slug: str, pid: str) -> list[Item]:
    items: list[Item] = []
    version = desired.skill_version
    skill = client.find_skill(pid, SKILL_NAME)
    publish = lambda: _publish_skill(client, desired, pid)  # noqa: E731
    if skill is None:
        items.append(Item(slug, "skill", f"{SKILL_NAME}@{version}", "missing: create and publish", publish))
    else:
        versions = client.skill_versions(skill["id"])
        same = next((v for v in versions if v.get("version") == version), None)
        if same is None:
            items.append(Item(slug, "skill", f"{SKILL_NAME}@{version}", "version not published", publish))
        elif same.get("status") not in (None, "", "published"):
            items.append(Item(slug, "skill", f"{SKILL_NAME}@{version}", f"version is {same.get('status')}", publish))
        elif "files" in same and scion_hub.manifest_differences(desired.skill_files, same.get("files")):
            items.append(Item(slug, "skill-version-reused", f"{SKILL_NAME}@{version}",
                              "the published version has other content: bump --skill-version (versions are "
                              "immutable)"))
    if not any(SKILL_NAME in str(e.get("skillUri", "")) for e in client.injected_skills(pid)):
        items.append(Item(slug, "skill-inject", SKILL_URI, "not auto-injected on the project",
                          lambda: (client.inject_skill(pid, SKILL_URI), f"injected {SKILL_URI}")[1]))
    return items


def _plan_templates(client: HubClient, desired: Desired, spec: ProjectSpec, pid: str) -> list[Item]:
    items: list[Item] = []
    for name, files in spec.templates.items():
        tpl = client.find_template(pid, name)
        if tpl is None:
            items.append(Item(spec.slug, "template", name, f"missing: create and upload {len(files)} files",
                              lambda n=name, f=files: _sync_template(client, desired, pid, n, f, None)))
            continue
        diffs = scion_hub.manifest_differences(files, tpl.get("files"))
        if diffs:
            items.append(Item(spec.slug, "template", name, "outdated: " + ", ".join(diffs[:6]) +
                              (" …" if len(diffs) > 6 else ""),
                              lambda n=name, f=files, t=tpl: _sync_template(client, desired, pid, n, f, t)))
    return items


def _safe(fn: Callable[[], Any], default: Any) -> Any:
    try:
        return fn()
    except HubError:
        return default


# -- writes ----------------------------------------------------------------------------------


def _register(client: HubClient, pid: str, email: str, gcp_project: str, agent: str) -> str:
    try:
        sa = client.register_service_account(pid, email, gcp_project, f"Esmeralda factory agent {agent}")
    except HubError as exc:
        if exc.status == 403:
            raise HubError(
                f"registering {email} was refused (HTTP 403): a Scion token cannot manage GCP service accounts; "
                "add it in Project Settings -> GCP Service Accounts, or sync with --auth iap as a hub admin",
                status=403,
            ) from exc
        raise
    _verify(client, pid, sa)
    return f"registered and verified {email}"


def _verify(client: HubClient, pid: str, sa: dict[str, Any]) -> str:
    result = client.verify_service_account(pid, sa.get("id") or sa.get("email"))
    if isinstance(result, dict) and result and not _verified(result):
        raise HubError(f"{sa.get('email')} did not verify ({result.get('verificationStatus') or 'unverified'}): "
                       "the hub's service account needs serviceAccountTokenCreator on it (layer 3)")
    return f"verified {sa.get('email')}"


def _put_settings(client: HubClient, pid: str, spec: ProjectSpec, wanted: dict[str, Any]) -> str:
    body = dict(wanted)
    if body.get("defaultGCPIdentityMode") == "assign":
        lead = next((sa for sa in client.list_service_accounts(pid)
                     if str(sa.get("email", "")).lower() == spec.lead_account.lower()), None)
        if lead is None or not _verified(lead):
            body.pop("defaultGCPIdentityMode")
            if not body:
                return f"assign mode skipped: {spec.lead_account} is not registered and verified yet"
        else:
            body["defaultGCPIdentityServiceAccountID"] = lead["id"]
    client.put_settings(pid, body)
    return "settings " + ", ".join(f"{k}={v}" for k, v in sorted(body.items()))


def _publish_skill(client: HubClient, desired: Desired, pid: str) -> str:
    skill = client.find_skill(pid, SKILL_NAME) or client.create_skill(pid, SKILL_NAME, desired.skill_description)
    client.publish_skill(skill["id"], desired.skill_version, desired.skill_files)
    return f"published {SKILL_NAME}@{desired.skill_version}"


def _sync_template(client: HubClient, desired: Desired, pid: str, name: str, files: list[FileEntry],
                   tpl: dict[str, Any] | None) -> str:
    tpl = tpl or client.create_template(pid, name, desired.template_harnesses.get(name, desired.harness))
    client.upload_template(tpl["id"], files)
    return f"uploaded template {name} ({len(files)} files)"


# ------------------------------------------------------------------------------------------
# connection
# ------------------------------------------------------------------------------------------


def choose_auth(
    mode: str,
    environ: dict[str, str],
    *,
    iap_audience: str | None = None,
    sa_email: str | None = None,
    default_sa: str = "",
) -> str:
    """``auto``: ``iap`` when an explicit IAP audience, desktop OAuth client, or ``ESMERALDA_FACTORY_IAP_CLIENT_ID``
    is configured; ``sa`` when ``--sa`` is passed; else ``tunnel`` when a Scion token is; else ``iap`` when the
    broker IAP client is; else ``sa`` when ``ESMERALDA_FACTORY_HUB_SA`` or ``factory_admin_sa_email`` is present."""
    if mode != "auto":
        return mode
    if (iap_audience or "").strip():
        return "iap"
    if (sa_email or "").strip():
        return "sa"
    if environ.get(scion_hub.OAUTH_CLIENT_ID_VAR) and environ.get(scion_hub.OAUTH_CLIENT_SECRET_VAR):
        return "iap"
    if environ.get(scion_hub.IAP_CLIENT_ID_VAR):
        return "iap"
    if environ.get(scion_hub.TOKEN_VAR):
        return "tunnel"
    if environ.get(scion_hub.BROKER_IAP_CLIENT_ID_VAR):
        return "iap"
    if environ.get(scion_hub.SA_VAR) or default_sa.strip():
        return "sa"
    raise OpsError(
        "no way to reach the factory hub: use --auth sa (headless signJwt via the hub's "
        "factory_admin_sa_email output or ESMERALDA_FACTORY_HUB_SA), or set "
        f"{scion_hub.OAUTH_CLIENT_ID_VAR} + {scion_hub.OAUTH_CLIENT_SECRET_VAR} (IAP Desktop OAuth), "
        f"{scion_hub.IAP_CLIENT_ID_VAR} (with --impersonate-sa), or {scion_hub.TOKEN_VAR} "
        "(a Scion User Access Token over an IAP SSH tunnel) in ~/.config/esmeralda/env"
    )


@contextmanager
def connect(
    ctx: Context,
    auth: str = "auto",
    *,
    iap_audience: str | None = None,
    impersonate_sa: str | None = None,
    sa_email: str | None = None,
    transport: Any = None,
    environ: dict[str, str] | None = None,
    tunnel: Callable[..., Any] | None = None,
    gcloud_runner: Callable[..., Any] | None = None,
    sa_credentials: Any = None,
    sa_http: Any = None,
) -> Iterator[HubClient]:
    """A ``HubClient`` for the chosen ``--auth`` (``transport`` / ``tunnel`` / ``gcloud_runner`` /
    ``sa_credentials`` / ``sa_http`` are test seams)."""
    environ = repo.tool_env() if environ is None else environ
    mode = choose_auth(auth, environ, iap_audience=iap_audience, sa_email=sa_email, default_sa=ctx.factory_admin_sa)
    if mode in ("tunnel", "token"):
        token = environ.get(scion_hub.TOKEN_VAR, "")
        if not token:
            raise OpsError(f"--auth {mode} needs {scion_hub.TOKEN_VAR} (a Scion User Access Token) in the env file")
        credentials: Any = scion_hub.UatAuth(token)
    elif mode == "iap":
        oauth_id = environ.get(scion_hub.OAUTH_CLIENT_ID_VAR, "").strip()
        oauth_secret = environ.get(scion_hub.OAUTH_CLIENT_SECRET_VAR, "").strip()
        explicit_aud = (iap_audience or "").strip()
        impersonate = (impersonate_sa or environ.get(scion_hub.IAP_IMPERSONATE_SA_VAR) or "").strip()
        if explicit_aud:
            if oauth_id == explicit_aud and oauth_secret and not impersonate:
                credentials = scion_hub.IapUserAuth(oauth_id, oauth_secret)
            else:
                credentials = scion_hub.IapGcloudAuth(
                    explicit_aud, impersonate_service_account=impersonate, env=environ, runner=gcloud_runner
                )
        elif oauth_id and oauth_secret and not impersonate:
            credentials = scion_hub.IapUserAuth(oauth_id, oauth_secret)
        else:
            audience = scion_hub.resolve_iap_audience(environ)
            if not audience:
                raise OpsError(
                    f"--auth iap needs --iap-audience, {scion_hub.IAP_CLIENT_ID_VAR}, "
                    f"{scion_hub.BROKER_IAP_CLIENT_ID_VAR}, or "
                    f"{scion_hub.OAUTH_CLIENT_ID_VAR} + {scion_hub.OAUTH_CLIENT_SECRET_VAR}"
                )
            credentials = scion_hub.IapGcloudAuth(
                audience, impersonate_service_account=impersonate, env=environ, runner=gcloud_runner
            )
    elif mode == "sa":
        account = (sa_email or environ.get(scion_hub.SA_VAR) or ctx.factory_admin_sa or "").strip()
        if not account:
            raise OpsError(
                f"--auth sa needs --sa, {scion_hub.SA_VAR}, or the {ctx.hub_unit} output "
                f"factory_admin_sa_email (deploy {ctx.hub_unit} or pass --state-repo)"
            )
        ctx.require("hub_url")
        credentials = scion_hub.ServiceAccountIapAuth(
            account,
            scion_hub.iap_jwt_audience(ctx.hub_url),
            credentials=sa_credentials,
            http=sa_http,
        )
    else:
        raise OpsError(f"unknown --auth {mode!r} (one of {', '.join(scion_hub.AUTH_MODES)})")

    if mode == "tunnel":
        ctx.require("instance", "zone", "factory_project")
        opener = tunnel or scion_hub.iap_ssh_tunnel
        with opener(ctx.instance, ctx.zone, ctx.factory_project, env=environ) as base:
            client = HubClient(base, credentials, public_url=ctx.hub_url, transport=transport)
            try:
                yield client
            finally:
                client.close()
        return
    ctx.require("hub_url")
    client = HubClient(ctx.hub_url, credentials, public_url=ctx.hub_url, transport=transport)
    try:
        yield client
    finally:
        client.close()


# ------------------------------------------------------------------------------------------
# commands
# ------------------------------------------------------------------------------------------


def _hub_info(client: HubClient) -> dict[str, Any]:
    health = client.health()
    me = _safe(client.me, {})
    return {"health": health.get("status") or "ok", "user": me.get("email") or "", "role": me.get("role") or ""}


def status(root: Path, ctx: Context, client: HubClient, *, team: str | None = None,
           skill_version: str = SKILL_VERSION) -> dict[str, Any]:
    desired = desired_state(root, ctx, team=team, skill_version=skill_version)
    info = _hub_info(client)
    projects = []
    for spec in desired.projects.values():
        items = plan_project(client, desired, spec, ctx)
        projects.append({"project": spec.slug, "team": spec.team, "agents": sorted(spec.service_accounts),
                         "drift": [i.as_dict() for i in items]})
    drift = sum(len(p["drift"]) for p in projects)
    return {"env": ctx.env, "hub": {"url": ctx.hub_url, **info}, "projects": projects, "drift": drift,
            "in_sync": drift == 0}


def sync(root: Path, ctx: Context, client: HubClient | None, *, team: str | None = None, dry_run: bool = False,
         skill_version: str = SKILL_VERSION) -> dict[str, Any]:
    """Fix every fixable drift item (``dry_run``: list them). ``client=None``: offline, desired state only."""
    desired = desired_state(root, ctx, team=team, skill_version=skill_version)
    if client is None:
        if not dry_run:
            raise OpsError("--offline only works with --dry-run")
        return {"env": ctx.env, "offline": True, "dry_run": True, "projects": [offline_plan(desired, s)
                                                                             for s in desired.projects.values()]}
    info = _hub_info(client)
    results, failed = [], 0
    for spec in desired.projects.values():
        rows = []
        for item in plan_project(client, desired, spec, ctx):
            row = item.as_dict()
            if item.apply is None:
                row["result"] = "manual"
            elif dry_run:
                row["result"] = "would fix"
            else:
                try:
                    row["result"] = "fixed"
                    row["done"] = item.apply()
                except HubError as exc:
                    row["result"], row["error"] = "failed", str(exc)
                    failed += 1
            rows.append(row)
        results.append({"project": spec.slug, "team": spec.team, "items": rows})
    return {"env": ctx.env, "hub": {"url": ctx.hub_url, **info}, "dry_run": dry_run, "projects": results,
            "failed": failed}


def offline_plan(desired: Desired, spec: ProjectSpec) -> dict[str, Any]:
    """The desired state of one project, without the hub (``sync --dry-run --offline``)."""
    return {
        "project": spec.slug,
        "team": spec.team,
        "env": spec.env,
        "service_accounts": spec.service_accounts,
        "default_service_account": spec.lead_account,
        "settings": {**desired.settings(), "defaultGCPIdentityMode": "assign"},
        "skill": {"name": SKILL_NAME, "version": desired.skill_version, "files": len(desired.skill_files),
                  "inject": SKILL_URI},
        "templates": {n: len(f) for n, f in spec.templates.items()},
    }


def run_name(agent: dict[str, Any], name: str, issue: int | None, now: float | None = None) -> str:
    short = agent.get("short") or name
    suffix = str(issue) if issue else time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
    return NAME_RE.sub("-", f"{short}-{suffix}".lower()).strip("-")


def validate_task_text(task: str | None, *, allow_shell_metachars: bool = False) -> None:
    """Defense in depth: reject shell expansion metacharacters in task text by default."""
    if not task or allow_shell_metachars:
        return
    found = [tok for tok in TASK_SHELL_METACHAR_TOKENS if tok in task]
    if found:
        listed = ", ".join(repr(tok) for tok in found)
        raise OpsError(
            f"--task contains shell expansion metacharacter(s) ({listed}); rewrite in plain prose or quotes, "
            "or pass --allow-shell-metachars explicitly (human operators only)"
        )


def task_text_warnings(task: str | None) -> list[str]:
    """Hygiene warnings for ``--task`` text: absolute paths and long CLI flags (never a rejection).

    The run receives its task as fetched text (``task.md``), so gemini-cli treats every absolute path
    and ``--flag`` in it as untrusted: when the agent later reuses one in a shell command, gemini-cli
    asks for confirmation even in yolo mode and the run waits for input.
    """
    if not task:
        return []
    warnings: list[str] = []
    paths = sorted(set(TASK_ABS_PATH_RE.findall(task)))
    if paths:
        warnings.append(
            f"--task contains absolute path(s) ({', '.join(paths)}): the agent receives the task as untrusted "
            "text (task.md), so gemini-cli asks for confirmation when it reuses them in a shell command; "
            "describe the location in words or let the agent choose its own paths"
        )
    flags = sorted(set(TASK_LONG_FLAG_RE.findall(task)))
    if flags:
        warnings.append(
            f"--task contains long CLI flag(s) ({', '.join(flags)}): the agent receives the task as untrusted "
            "text (task.md), so gemini-cli asks for confirmation when it reuses them in a shell command; "
            "name flagless Makefile targets (make test-file T=<path>, make test, make guard) instead"
        )
    return warnings


def start_request(root: Path, ctx: Context, *, team: str, agent: str, issue: int | None = None,
                  task: str | None = None, role: str | None = None, now: float | None = None,
                  allow_shell_metachars: bool = False, harness: str | None = None,
                  model: str | None = None) -> tuple[str, dict]:
    """``(project slug, CreateAgentRequest body without projectId)`` for one run.

    ``harness`` picks one of the agent's catalog harnesses (``runtime.scion.harnesses``) for this run;
    a non-default harness also sets the run's model (``model``, else ``HARNESS_DEFAULT_MODELS``).
    """
    agents = load_factory_agents(root, ctx.env)
    if agent not in agents:
        raise OpsError(f"unknown factory agent {agent!r} (catalog: {', '.join(sorted(agents))})")
    allowed = agent_harnesses(agents[agent])
    chosen_harness = harness or allowed[0]
    if chosen_harness not in allowed:
        raise OpsError(f"factory agent {agent} may not run on harness {chosen_harness!r} "
                       f"(catalog runtime.scion.harnesses: {', '.join(allowed)})")
    (slug, entry), *rest = sorted(team_projects(load_factory_projects(root, ctx.env), team).items())
    if rest:
        raise OpsError(f"team {team!r} has several Scion projects; pass the project slug as --team")
    if agent not in entry["agents"]:
        raise OpsError(f"team {entry['team']!r} may not pay for {agent} (catalog allowed_payers)")
    if not (task or issue):
        raise OpsError("pass --task and/or --issue")
    validate_task_text(task, allow_shell_metachars=allow_shell_metachars)
    ctx.require("factory_project")
    text = task or ""
    if issue:
        text = f"Work on issue #{issue} of the upstream repository." + (f"\n\n{text}" if text else "")
    labels = {"esmeralda-team": entry["team"], "esmeralda-agent": agent}
    # Run origin of the agent's model and tool calls (the in-container proxies read it): started from
    # this CLI, for this issue. Request env, so it outranks project and template env.
    run_env = {"ESMERALDA_ORIGIN": "cli"}
    if issue:
        labels["esmeralda-issue"] = str(issue)
        run_env["ESMERALDA_ISSUE"] = str(issue)
    body: dict[str, Any] = {
        "name": run_name(agents[agent], agent, issue, now),
        "template": agent,
        "task": text,
        "acceptAsyncLaunch": True,
        "labels": labels,
        "config": {"env": run_env},
        "gcp_identity": {"metadata_mode": "assign",
                         "service_account_id": sa_email(entry["agents"][agent], ctx.factory_project)},
    }
    run_model = model or (HARNESS_DEFAULT_MODELS.get(chosen_harness) if chosen_harness != allowed[0] else None)
    if chosen_harness != allowed[0]:
        labels["esmeralda-harness"] = chosen_harness
        body["harnessConfig"] = chosen_harness
        body["config"]["harness_config"] = chosen_harness
    if run_model:
        body["config"]["model"] = run_model
    chosen_role = role or ("full" if agent == LEAD_AGENT else "")
    if chosen_role:
        body["agentRole"] = chosen_role
    return slug, body


def create_agent_with_recovery(
    client: HubClient,
    project_id: str,
    body: dict[str, Any],
    *,
    timeout: float = START_TIMEOUT,
) -> tuple[dict[str, Any], list[str], list[str], bool]:
    """POST ``/agents`` and recover the created agent on ``504 start_outcome_unknown`` or read timeout."""
    try:
        response = client.create_agent(project_id, {**body, "projectId": project_id}, timeout=timeout)
        created = response.get("agent") if isinstance(response.get("agent"), dict) else response
        warnings = list(response.get("warnings") or [])
        missing_env = sorted(((response.get("envGather") or {}).get("required") or []))
        return created, warnings, missing_env, False
    except HubError as exc:
        # Scion answers HTTP 504 with error.code == "start_outcome_unknown" and
        # error.details.agentId when the agent record was kept after an unknown start outcome.
        # Fall back to slug lookup on generic 504 or client ReadTimeout during cold node scale-up.
        is_unknown_outcome = exc.status == 504 and exc.code == "start_outcome_unknown"
        is_timeout = (exc.status == 0 and "Timeout" in str(exc)) or exc.status == 504
        if not is_timeout:
            raise
        agent_id = str(exc.details.get("agentId") or "").strip() if is_unknown_outcome else ""
        ref = agent_id or str(body["name"])
        try:
            created = client.get_agent(project_id, ref)
        except HubError:
            if agent_id:
                created = {
                    "id": agent_id,
                    "name": str(body["name"]),
                    "slug": str(body["name"]),
                    "phase": str(exc.details.get("phase") or "provisioning"),
                }
            else:
                raise exc from None
        if is_unknown_outcome:
            reason = "HTTP 504 (start_outcome_unknown)"
        elif exc.status == 504:
            reason = "HTTP 504"
        else:
            reason = f"read timeout after {timeout:g}s"
        warnings = [
            f"POST /agents returned {reason} during broker/node startup; "
            f"recovered created agent '{ref}' from the hub."
        ]
        raw_warnings = exc.details.get("warnings") if is_unknown_outcome else None
        if isinstance(raw_warnings, list):
            warnings.extend(str(w) for w in raw_warnings if w)
        return created, warnings, [], True


def wait_for_launch(
    client: HubClient,
    project_id: str,
    agent_ref: str,
    initial: dict[str, Any],
    *,
    timeout: float = START_TIMEOUT,
    poll_initial: float = START_POLL_INITIAL,
    poll_max: float = START_POLL_MAX,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, Any], bool]:
    """Poll an asynchronously created agent until ``phase`` reaches running/error/stopped or timeout."""
    latest = dict(initial)
    phase = str(latest.get("phase") or "").strip().lower()
    if phase in LAUNCH_SETTLED_PHASES:
        return latest, True
    deadline = monotonic() + max(0.0, timeout)
    delay = max(0.0, poll_initial)
    while True:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return latest, False
        if delay > 0:
            sleep(min(delay, remaining))
        latest = client.get_agent(project_id, agent_ref)
        phase = str(latest.get("phase") or "").strip().lower()
        if phase in LAUNCH_SETTLED_PHASES:
            return latest, True
        delay = min(max(delay * 1.5, 0.1), max(poll_max, 0.1)) if delay > 0 else 0.0


def start(
    root: Path,
    ctx: Context,
    client: HubClient | None,
    *,
    team: str,
    agent: str,
    issue: int | None = None,
    task: str | None = None,
    role: str | None = None,
    dry_run: bool = False,
    timeout: float = START_TIMEOUT,
    allow_shell_metachars: bool = False,
    harness: str | None = None,
    model: str | None = None,
    poll_initial: float = START_POLL_INITIAL,
    poll_max: float = START_POLL_MAX,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    slug, body = start_request(
        root, ctx, team=team, agent=agent, issue=issue, task=task, role=role,
        allow_shell_metachars=allow_shell_metachars, harness=harness, model=model,
    )
    task_warnings = task_text_warnings(task)
    if dry_run or client is None:
        return {"env": ctx.env, "project": slug, "dry_run": True, "request": body, "warnings": task_warnings}
    project = client.find_project(slug)
    if project is None:
        raise OpsError(f"project '{slug}' does not exist on the hub: create it, then `esmeralda factory sync`")
    if client.find_template(project["id"], agent) is None:
        raise OpsError(f"template {agent} is not on project '{slug}': run `esmeralda factory sync --env {ctx.env}`")
    started = monotonic()
    created, warnings, missing_env, recovered_after_timeout = create_agent_with_recovery(
        client, project["id"], body, timeout=timeout,
    )
    warnings = [*task_warnings, *warnings]
    agent_id = str(created.get("id") or "")
    agent_ref = agent_id or str(created.get("slug") or created.get("name") or body["name"])
    remaining = max(0.0, timeout - (monotonic() - started))
    created, settled = wait_for_launch(
        client,
        project["id"],
        agent_ref,
        created,
        timeout=remaining,
        poll_initial=poll_initial,
        poll_max=poll_max,
        sleep=sleep,
        monotonic=monotonic,
    )
    if not settled:
        phase = str(created.get("phase") or "unknown")
        warnings.append(
            f"Agent '{agent_ref}' is still in phase '{phase}' after waiting {timeout:g}s for async launch."
        )
    agent_id = str(created.get("id") or agent_id)
    return {
        "env": ctx.env, "project": slug, "dry_run": False,
        "recovered_after_timeout": recovered_after_timeout,
        "agent": {"id": agent_id, "name": created.get("name") or created.get("slug") or body["name"],
                  "phase": created.get("phase") or "",
                  "url": f"{ctx.hub_url.rstrip('/')}/agents/{agent_id}" if agent_id and ctx.hub_url else ""},
        "warnings": warnings,
        "missing_env": missing_env,
    }


# ------------------------------------------------------------------------------------------
# formatting
# ------------------------------------------------------------------------------------------


def _hub_line(data: dict[str, Any]) -> str:
    hub = data.get("hub") or {}
    who = f" as {hub['user']} ({hub.get('role') or 'user'})" if hub.get("user") else ""
    return f"Hub {hub.get('url') or '(tunnel)'}: {hub.get('health')}{who}"


def format_status(data: dict[str, Any]) -> str:
    lines = [f"🏭 Factory hub ({data['env']})", _hub_line(data)]
    for p in data["projects"]:
        mark = "✅" if not p["drift"] else "⚠️ "
        lines.append(f"{mark} project {p['project']} (team {p['team']}, {len(p['agents'])} agents): "
                     f"{len(p['drift'])} drift item(s)")
        for d in p["drift"]:
            tag = " [manual]" if d["manual"] else ""
            lines.append(f"   • [{d['kind']}]{tag} {d['subject']}: {d['detail']}")
    lines.append("In sync." if data["in_sync"] else "Run `esmeralda factory sync` to fix the non-manual items.")
    return "\n".join(lines)


def format_sync(data: dict[str, Any]) -> str:
    if data.get("offline"):
        lines = [f"📝 Desired factory hub state ({data['env']}, offline dry run: the hub was not contacted)"]
        for p in data["projects"]:
            lines.append(f"• project {p['project']} (team {p['team']})")
            lines.append("   env: " + ", ".join(f"{k}={v}" for k, v in p["env"].items()))
            lines.append(f"   service accounts (registered + verified): {len(p['service_accounts'])}; "
                         f"default (assign mode): {p['default_service_account'] or '-'}")
            lines.append("   settings: " + ", ".join(f"{k}={v}" for k, v in p["settings"].items()))
            lines.append(f"   skill: {p['skill']['name']}@{p['skill']['version']} ({p['skill']['files']} files), "
                         f"auto-injected")
            lines.append("   templates: " + ", ".join(f"{n} ({c} files)" for n, c in p["templates"].items()))
        return "\n".join(lines)
    mode = " (dry run, nothing changed)" if data["dry_run"] else ""
    lines = [f"🔄 Factory hub sync ({data['env']}){mode}", _hub_line(data)]
    for p in data["projects"]:
        if not p["items"]:
            lines.append(f"✅ project {p['project']} (team {p['team']}): in sync")
            continue
        lines.append(f"• project {p['project']} (team {p['team']}):")
        for r in p["items"]:
            extra = f" → {r['done']}" if r.get("done") else (f" → {r['error']}" if r.get("error") else "")
            lines.append(f"   [{r['result']}] {r['kind']} {r['subject']}: {r['detail']}{extra}")
    lines.append("No agents were started.")
    return "\n".join(lines)


def format_start(data: dict[str, Any]) -> str:
    if data["dry_run"]:
        req = data["request"]
        sa = req["gcp_identity"]["service_account_id"]
        extra = ""
        if req.get("harnessConfig"):
            extra += f", harness {req['harnessConfig']}"
        if (req.get("config") or {}).get("model"):
            extra += f", model {req['config']['model']}"
        lines = [
            f"🧪 Would start {req['template']} as '{req['name']}' in project {data['project']} "
            f"(service account {sa}{', role ' + req['agentRole'] if req.get('agentRole') else ''}{extra})",
            f"   task: {req['task']}",
        ]
        lines += [f"   ⚠️  {w}" for w in data.get("warnings") or []]
        return "\n".join(lines)
    agent = data["agent"]
    phase = agent["phase"] or "pending"
    lines = [f"🚀 Started {agent['name']} in project {data['project']} (id {agent['id']}, {phase})"]
    if agent["url"]:
        lines.append(f"   {agent['url']}")
    for w in data["warnings"]:
        lines.append(f"   ⚠️  {w}")
    if data["missing_env"]:
        lines.append("   ⚠️  missing env keys: " + ", ".join(data["missing_env"]))
    return "\n".join(lines)
