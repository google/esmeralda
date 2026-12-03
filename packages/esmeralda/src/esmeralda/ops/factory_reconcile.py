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

"""``esmeralda factory reconcile``: check the run origin the gateways recorded against the Scion hub.

The gateways record each agent factory call's run origin (usage record ``run`` / ``billing``: root
run, parent run, Scion project, origin, initiator) as the agent declared it. Only the payer is
verified at the gateway (the service account's catalog team); the run tree is not. Once a day this
compares the day's usage records with the hub's own records of the same runs (agents per team
project, with their creator, labels and immutable ``ancestry``) and lists every disagreement:

==========================  ======================================================================
check                       hub truth
==========================  ======================================================================
root_unknown                the declared root run is no agent of the hub (in any team project)
root_not_a_root             the declared root run is itself a child (its ancestry has a parent)
parent_unknown              the declared parent run is no agent of the hub
parent_outside_tree         the parent's root (``ancestry[1]``, or itself) is not the declared root
project_mismatch            the declared Scion project is not the root agent's project
payer_mismatch              the paying team is not the catalog team of the root agent's project
initiator_mismatch          the declared initiator is not the root agent's creator
origin_trigger_unlabelled   origin ``trigger:*`` but the root agent has no ``trigger`` label
origin_api_not_a_service    origin ``api`` but the root agent's creator is not a service account
==========================  ======================================================================

Inputs: the usage records from BigQuery (``usage_events`` in the governance project), the hub
agents through the same hub access as ``factory status`` (``--auth``), or both from files
(``--usage-file``, ``--hub-file``) for an offline run. Read only: nothing is written to the hub or to
BigQuery.

Scheduled run (``--scheduled``, the daily Cloud Run job of the layer-5 unit
``factories/scion-reconcile``): no checkout and no Terraform state. Everything comes from the job's
environment (:func:`scheduled_config`), the hub is reached as the job's own service account through
IAP (``--auth sa``), and the outcome is one structured log line that Cloud Logging turns into a log
entry: ``WARNING`` with :data:`MARKER_DISCREPANCIES` when there are discrepancies, ``ERROR`` with
:data:`MARKER_FAILED` when the check could not run (exit 2), ``INFO`` with :data:`MARKER_OK` otherwise.
The unit's log-match alert policies watch those markers.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

# The run fields the gateways record, as usage_events columns.
USAGE_COLUMNS = (
    "billing_team",
    "billing_status",
    "run_origin",
    "run_initiated_by",
    "run_root",
    "run_id",
    "run_parent",
    "run_agent",
    "run_scion_project",
)

USAGE_SQL = """
SELECT
  billing_team, billing_status, run_origin, run_initiated_by, run_root, run_id, run_parent, run_agent,
  run_scion_project, COUNT(*) AS records, SUM(COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)) AS tokens
FROM `{project}.{dataset}.usage_events`
WHERE timestamp >= TIMESTAMP(@day) AND timestamp < TIMESTAMP_ADD(TIMESTAMP(@day), INTERVAL 1 DAY)
  AND (run_root IS NOT NULL OR run_id IS NOT NULL)
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9
"""


@dataclass(frozen=True)
class HubAgent:
    """The fields of a hub agent the checks use (``GET /api/v1/agents``)."""

    id: str
    slug: str = ""
    project_id: str = ""
    creator: str = ""
    labels: Mapping[str, str] = field(default_factory=dict)
    ancestry: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, raw: Mapping[str, Any]) -> HubAgent:
        applied = raw.get("appliedConfig") or {}
        return cls(
            id=str(raw.get("id") or ""),
            slug=str(raw.get("slug") or raw.get("name") or ""),
            project_id=str(raw.get("projectId") or raw.get("project_id") or ""),
            creator=str(applied.get("creatorName") or raw.get("creatorName") or ""),
            labels={str(k): str(v) for k, v in (raw.get("labels") or {}).items()},
            ancestry=tuple(str(a) for a in (raw.get("ancestry") or [])),
        )

    @property
    def root(self) -> str:
        """The root agent of this agent's tree: ``ancestry[1]`` (``ancestry[0]`` is the root user)."""
        return self.ancestry[1] if len(self.ancestry) >= 2 else self.id

    @property
    def is_root(self) -> bool:
        return len(self.ancestry) < 2


@dataclass(frozen=True)
class Discrepancy:
    check: str
    root_run: str
    run: str
    declared: str
    hub: str
    records: int = 0


def _rows(raw: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [{key: (row.get(key) or "") for key in (*USAGE_COLUMNS, "records", "tokens")} for row in raw]


def reconcile(
    usage: Iterable[Mapping[str, Any]],
    agents: Iterable[HubAgent],
    project_teams: Mapping[str, str],
) -> list[Discrepancy]:
    """Every disagreement between the usage records' run origin and the hub (see the module doc).

    ``project_teams`` maps a hub project id to the catalog team it bills (catalog ``factory_projects``,
    resolved to ids on the hub). Rows without a root run can't be placed in a tree and are skipped
    (the gateway already flags them as ``run_missing``).
    """
    index = {agent.id: agent for agent in agents}
    found: list[Discrepancy] = []

    for row in _rows(usage):
        root_id, run_id, records = row["run_root"], row["run_id"] or row["run_root"], int(row["records"] or 0)

        def add(check: str, declared: str, hub: str) -> None:
            found.append(Discrepancy(check, root_id, run_id, declared, hub, records))  # noqa: B023

        if not root_id:
            continue
        root = index.get(root_id)
        if root is None:
            add("root_unknown", root_id, "")
            continue
        if not root.is_root:
            add("root_not_a_root", root_id, root.root)

        parent_id = row["run_parent"]
        if parent_id:
            parent = index.get(parent_id)
            if parent is None:
                add("parent_unknown", parent_id, "")
            elif parent.root != root.root:
                add("parent_outside_tree", parent_id, parent.root)

        if row["run_scion_project"] and row["run_scion_project"] != root.project_id:
            add("project_mismatch", row["run_scion_project"], root.project_id)
        team = project_teams.get(root.project_id, "")
        if row["billing_team"] and team and row["billing_team"] != team:
            add("payer_mismatch", row["billing_team"], team)
        if row["run_initiated_by"] and root.creator and row["run_initiated_by"] != root.creator:
            add("initiator_mismatch", row["run_initiated_by"], root.creator)

        origin = row["run_origin"]
        if origin.startswith("trigger") and "trigger" not in root.labels:
            add("origin_trigger_unlabelled", origin, ",".join(sorted(root.labels)))
        if origin == "api" and not root.creator.lower().endswith(".gserviceaccount.com"):
            add("origin_api_not_a_service", origin, root.creator)
    return found


def report(day: str, usage: list[dict[str, Any]], agents: list[HubAgent], project_teams: Mapping[str, str]) -> dict:
    found = reconcile(usage, agents, project_teams)
    return {
        "day": day,
        "usage_rows": len(usage),
        "records": sum(int(r.get("records") or 0) for r in usage),
        "hub_agents": len(agents),
        "projects": dict(project_teams),
        "discrepancies": [asdict(d) for d in found],
        "ok": not found,
    }


def format_report(data: Mapping[str, Any]) -> str:
    lines = [
        f"Factory run reconciliation for {data['day']}: {data['records']} usage records "
        f"({data['usage_rows']} runs) against {data['hub_agents']} hub agents."
    ]
    if data["ok"]:
        lines.append("✅ No discrepancies.")
        return "\n".join(lines)
    lines.append(f"❌ {len(data['discrepancies'])} discrepancies:")
    for d in data["discrepancies"]:
        hub = f" (hub: {d['hub']})" if d["hub"] else ""
        lines.append(f"  - {d['check']}: root {d['root_run']} run {d['run']}: declared {d['declared']!r}{hub}")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------
# inputs
# ------------------------------------------------------------------------------------------


def default_day(now: dt.datetime | None = None) -> str:
    """Yesterday (UTC): a full day of records."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now - dt.timedelta(days=1)).date().isoformat()


def load_json(path: str | Path) -> Any:
    return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))


def agents_from_payload(payload: Any) -> list[HubAgent]:
    """Agents from a ``GET /api/v1/agents`` page or an exported list."""
    items = (payload.get("agents") or payload.get("items") or []) if isinstance(payload, dict) else payload
    return [HubAgent.from_api(item) for item in items if isinstance(item, dict) and item.get("id")]


def fetch_hub_agents(client: Any, project_ids: Iterable[str], *, page_size: int = 200) -> list[HubAgent]:
    """Every agent of the given hub projects, deleted ones included (they still own past runs)."""
    agents: list[HubAgent] = []
    for project_id in project_ids:
        cursor = ""
        while True:
            params: dict[str, Any] = {"projectId": project_id, "includeDeleted": "true", "limit": page_size}
            if cursor:
                params["cursor"] = cursor
            page = client.request("GET", "/api/v1/agents", params=params) or {}
            agents.extend(agents_from_payload(page))
            cursor = str(page.get("nextCursor") or page.get("next_cursor") or "") if isinstance(page, dict) else ""
            if not cursor:
                break
    return agents


def hub_project_teams(client: Any, factory_projects: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Hub project id -> billed team, for each catalog team project (slug) that exists on the hub."""
    teams: dict[str, str] = {}
    for slug, spec in factory_projects.items():
        project = client.find_project(slug)
        if project and project.get("id"):
            teams[str(project["id"])] = str(spec.get("team") or slug)
    return teams


def query_usage(project: str, dataset: str, day: str, *, credentials: Any = None, transport: Any = None) -> list[dict]:
    """The day's run origin rows from ``usage_events`` (BigQuery REST ``jobs.query``, ADC credentials)."""
    import google.auth
    import google.auth.transport.requests
    import httpx

    if credentials is None:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery.readonly"])
    credentials.refresh(google.auth.transport.requests.Request())
    body = {
        "query": USAGE_SQL.format(project=project, dataset=dataset),
        "useLegacySql": False,
        "parameterMode": "NAMED",
        "queryParameters": [{"name": "day", "parameterType": {"type": "STRING"}, "parameterValue": {"value": day}}],
        "timeoutMs": 60000,
    }
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries"
    with httpx.Client(transport=transport, timeout=90) as client:
        response = client.post(url, json=body, headers={"Authorization": f"Bearer {credentials.token}"})
        response.raise_for_status()
        data = response.json()
    if not data.get("jobComplete", True):
        raise RuntimeError("BigQuery query did not complete within 60 s; retry or narrow --day")
    names = [f["name"] for f in data.get("schema", {}).get("fields", [])]
    return [{name: cell.get("v") for name, cell in zip(names, row.get("f", []))} for row in data.get("rows", [])]


# ------------------------------------------------------------------------------------------
# scheduled run (Cloud Run job)
# ------------------------------------------------------------------------------------------

# Log markers the layer-5 alert policies match (factories/scion-reconcile); keep them in sync.
MARKER_OK = "ESMERALDA_FACTORY_RECONCILE_OK"
MARKER_DISCREPANCIES = "ESMERALDA_FACTORY_RECONCILE_DISCREPANCIES"
MARKER_FAILED = "ESMERALDA_FACTORY_RECONCILE_FAILED"
LOG_DISCREPANCY_LIMIT = 50  # discrepancies listed in the log entry (the count is always complete)

ENV_VAR = "ESMERALDA_ENV"
HUB_URL_VAR = "ESMERALDA_FACTORY_HUB_URL"
PROJECTS_VAR = "ESMERALDA_FACTORY_PROJECTS"
GOVERNANCE_PROJECT_VAR = "ESMERALDA_GOVERNANCE_PROJECT"
DATASET_VAR = "ESMERALDA_USAGE_DATASET"


@dataclass(frozen=True)
class ScheduledConfig:
    """What the scheduled job needs, from its environment (set by Terraform)."""

    env: str
    hub_url: str
    governance_project: str
    dataset: str
    projects: Mapping[str, Mapping[str, str]]  # team Scion project slug -> {"team": billed team}


def scheduled_config(environ: Mapping[str, str]) -> ScheduledConfig:
    """``ESMERALDA_ENV``, ``ESMERALDA_FACTORY_HUB_URL``, ``ESMERALDA_GOVERNANCE_PROJECT``,
    ``ESMERALDA_USAGE_DATASET`` (default ``esmeralda_telemetry_logs_<env>``) and
    ``ESMERALDA_FACTORY_PROJECTS`` (JSON: team project slug -> billed team)."""
    env = environ.get(ENV_VAR, "").strip()
    missing = [name for name in (ENV_VAR, HUB_URL_VAR, GOVERNANCE_PROJECT_VAR, PROJECTS_VAR)
               if not environ.get(name, "").strip()]
    if missing:
        raise ValueError(f"the scheduled run needs {', '.join(missing)} in its environment")
    try:
        raw = json.loads(environ[PROJECTS_VAR])
    except ValueError as exc:
        raise ValueError(f"{PROJECTS_VAR} is not JSON: {exc}") from None
    if not isinstance(raw, dict) or not raw or not all(isinstance(v, str) and v for v in raw.values()):
        raise ValueError(f"{PROJECTS_VAR} must be a non-empty JSON object of team project slug -> team")
    return ScheduledConfig(
        env=env,
        hub_url=environ[HUB_URL_VAR].strip(),
        governance_project=environ[GOVERNANCE_PROJECT_VAR].strip(),
        dataset=environ.get(DATASET_VAR, "").strip() or f"esmeralda_telemetry_logs_{env}",
        projects={str(slug): {"team": team} for slug, team in sorted(raw.items())},
    )


def visible_project_teams(client: Any, projects: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, str], list[str]]:
    """``(hub project id -> billed team, catalog team projects the hub did not return)``.

    A hub user without read access to a project gets no error, only no project (and an empty agent
    list), which would turn every run into ``root_unknown``. The scheduled run fails on the second
    list instead, naming the projects its service account still needs read access to.
    """
    teams: dict[str, str] = {}
    missing: list[str] = []
    for slug, spec in projects.items():
        project = client.find_project(slug)
        if project and project.get("id"):
            teams[str(project["id"])] = str(spec.get("team") or slug)
        else:
            missing.append(slug)
    return teams, sorted(missing)


def log_entry(severity: str, marker: str, text: str, **fields: Any) -> str:
    """One JSON line on stdout: Cloud Logging (Cloud Run) makes it a log entry with this severity,
    ``jsonPayload.message`` = ``<marker> <text>`` and the other fields."""
    return json.dumps({"severity": severity, "message": f"{marker} {text}", **fields}, sort_keys=True)


def scheduled_outcome(env: str, data: Mapping[str, Any]) -> str:
    """The log line for a finished check: discrepancies (WARNING) or ok (INFO)."""
    common = {"env": env, "day": data["day"], "usage_records": data["records"], "usage_runs": data["usage_rows"],
              "hub_agents": data["hub_agents"]}
    if data["ok"]:
        return log_entry("INFO", MARKER_OK, f"env={env} day={data['day']} records={data['records']}", **common)
    found = list(data["discrepancies"])
    counts: dict[str, int] = {}
    for d in found:
        counts[d["check"]] = counts.get(d["check"], 0) + 1
    summary = ",".join(f"{check}:{n}" for check, n in sorted(counts.items()))
    return log_entry(
        "WARNING", MARKER_DISCREPANCIES,
        f"env={env} day={data['day']} count={len(found)} checks={summary}",
        **common, count=len(found), checks=counts, discrepancies=found[:LOG_DISCREPANCY_LIMIT],
        truncated=len(found) > LOG_DISCREPANCY_LIMIT,
    )


def scheduled_failure(env: str, day: str, error: str) -> str:
    return log_entry("ERROR", MARKER_FAILED, f"env={env} day={day}: {error}", env=env, day=day, error=error)


def run_scheduled(
    environ: Mapping[str, str],
    day: str,
    *,
    connect: Any,
    query: Any = None,
    emit: Any = print,
) -> tuple[int, dict[str, Any] | None]:
    """The scheduled check: ``(exit code, report)``; exactly one log line is emitted.

    Exit 0 when the check ran (with or without discrepancies: the WARNING entry is the alert, and a
    non-zero exit would make Cloud Run retry a check that already ran), 2 when it could not run.
    ``connect(hub_url, environ)`` is a context manager yielding a hub client (``factory.connect``
    with ``--auth sa`` in the CLI); ``query`` defaults to :func:`query_usage`.
    """
    env = environ.get(ENV_VAR, "") or "?"
    try:
        cfg = scheduled_config(environ)
        env = cfg.env
        usage = (query or query_usage)(cfg.governance_project, cfg.dataset, day)
        with connect(cfg.hub_url, environ) as client:
            teams, missing = visible_project_teams(client, cfg.projects)
            if missing:
                raise RuntimeError(
                    f"team projects not visible to the reconciler's hub user: {', '.join(missing)} (grant it read "
                    "access on the hub: see the runbook's manual steps)"
                )
            agents = fetch_hub_agents(client, teams)
    except Exception as exc:  # noqa: BLE001 - every failure becomes one alertable log entry
        emit(scheduled_failure(env, day, f"{type(exc).__name__}: {str(exc)[:500]}"))
        return 2, None
    data = report(day, usage, agents, teams)
    emit(scheduled_outcome(env, data))
    return 0, data
