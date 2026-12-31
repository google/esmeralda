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

"""``esmeralda verify --scenario factory``: end-to-end automated Agent Factory verification.

Supports both the single-node VM runtime (``--runtime vm``, GSA identity) and the GKE Standard
runtime (``--runtime gke``, GKE SPIFFE Agent Identity), as well as ``--runtime auto``:

1. **Hub & broker preflight** (``factory:hub-and-broker``): verifies Hub health (``/health``),
   resolves the target team Scion project and ``esmeralda-builder`` template, and checks registered
   runtime brokers against ``--runtime auto|vm|gke``.
2. **Ephemeral smoke agent** (``factory:start-agent``): starts ``esmeralda-builder`` with
   ``agentRole=baseline`` (permitted for User Access Tokens as well as interactive admins) and a
   tiny deterministic prompt that triggers a single governed Gemini call through Apigee
   ``llm-gateway`` with no file edits and no git push.
3. **Completion polling** (``factory:agent-completion``): polls the agent with bounded backoff until
   it finishes cleanly (container exit 0 or Scion turn completion), capturing status and log
   diagnostics on failure or timeout.
4. **BigQuery FinOps attribution** (``factory:usage-events``): polls ``usage_events`` for the smoke
   run and asserts ``http_status_code = 200``, ``caller_verified = true``, ``billing_team``,
   ``workload_name = esmeralda-builder``, and the expected ``caller_principal`` form (GKE SPIFFE
   ``principal://.../resources/container/.../ns/scion-agents/sa/fa-...`` for ``gke``; GSA
   ``fa-...@<factory-project>.iam.gserviceaccount.com`` for ``vm``).
5. **Guaranteed cleanup** (``factory:cleanup``): always deletes the ephemeral smoke agent in a
   ``finally:`` block (even when polling or assertions fail) unless ``--keep-agent`` is set.
"""

from __future__ import annotations

import datetime as dt
import re
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from esmeralda.ops import factory, factory_debug, repo
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import HubClient, HubError

SMOKE_AGENT = "esmeralda-builder"
SMOKE_ROLE = "baseline"
SMOKE_NAME_PREFIX = "verify-factory-"
DEFAULT_TEAM = "esmeralda-contributors"
VALID_RUNTIMES = ("auto", "vm", "gke")

SMOKE_PROMPT = (
    "Factory smoke verification: reply with 'FACTORY_VERIFY_OK' and immediately signal completion via "
    "`sciontool status task_completed \"FACTORY_VERIFY_OK\"`. "
    "Do not edit any files, do not run git commands, and do not push anything."
)

DEFAULT_AGENT_TIMEOUT = 240.0
DEFAULT_BQ_TIMEOUT = 90.0
DEFAULT_POLL_INITIAL = 2.0
DEFAULT_POLL_MAX = 10.0
DEFAULT_BQ_POLL_INTERVAL = 5.0
CLOCK_SKEW_SECONDS = 60

GKE_SPIFFE_PRINCIPAL_RE = re.compile(
    r"^principal://[^/]+/resources/container/projects/[^/]+/locations/[^/]+/clusters/[^/]+"
    r"/ns/scion-agents/sa/(fa-[a-z0-9-]+)$"
)
VM_GSA_PRINCIPAL_RE = re.compile(r"^(fa-[a-z0-9-]+)@[^/]+\.iam\.gserviceaccount\.com$", re.IGNORECASE)

_FAILURE_PHASES = frozenset({"error", "failed", "halted", "cancelled"})
_TERMINAL_OK_PHASES = frozenset({"stopped", "completed", "succeeded"})
_FAILURE_REASONS = frozenset({"error", "failed", "limits_exceeded", "cancelled", "timeout"})
_FAILURE_ACTIVITIES = frozenset({"error", "failed", "limits_exceeded", "blocked"})
_COMPLETED_ACTIVITIES = frozenset({"completed", "task_completed"})
_IDLE_ACTIVITIES = frozenset({"waiting_for_input", "idle"})
_OFFLINE_STATES = frozenset({"offline", "disconnected", "error", "unhealthy", "disabled", "inactive"})

SMOKE_USAGE_SQL = """
SELECT
  timestamp,
  event,
  http_status_code,
  caller_verified,
  caller_principal,
  billing_team,
  billing_status,
  workload_name,
  run_id,
  run_root,
  run_agent,
  run_scion_project,
  input_tokens,
  output_tokens
FROM `{project}.{dataset}.usage_events`
WHERE timestamp >= TIMESTAMP(@since)
  AND event = 'llm.call'
  AND (
    run_root = @agent_id
    OR run_id = @agent_id
    OR run_id = @agent_name
    OR run_root = @agent_name
  )
ORDER BY timestamp DESC
LIMIT 20
"""

UsageQueryFn = Callable[..., list[dict[str, Any]]]


@dataclass(frozen=True)
class SmokeTarget:
    """Resolved catalog target for a factory smoke run."""

    slug: str
    team: str
    sa_id: str
    gsa_email: str


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() == "true"


def _as_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------------------------------
# target & broker resolution
# ------------------------------------------------------------------------------------------


def resolve_target(root: Path, ctx: factory.Context, *, team: str | None = None) -> SmokeTarget:
    """Resolve the catalog team Scion project and ``esmeralda-builder`` identity."""
    agents = factory.load_factory_agents(root, ctx.env)
    if SMOKE_AGENT not in agents:
        raise OpsError(
            f"factory agent {SMOKE_AGENT!r} is missing from catalog/.resolved/{ctx.env}.json "
            f"(available: {', '.join(sorted(agents))})"
        )
    all_projects = factory.load_factory_projects(root, ctx.env)
    if team:
        chosen = factory.team_projects(all_projects, team)
    else:
        default_match = {
            slug: spec
            for slug, spec in all_projects.items()
            if slug == DEFAULT_TEAM or spec.get("team") == DEFAULT_TEAM
        }
        if default_match:
            chosen = default_match
        else:
            chosen = factory.team_projects(all_projects, None)
            if len(chosen) > 1:
                first_slug = sorted(chosen)[0]
                chosen = {first_slug: chosen[first_slug]}
    if len(chosen) > 1:
        names = ", ".join(sorted(chosen))
        raise OpsError(f"team {team!r} matched multiple Scion projects ({names}); pass a project slug as --team")
    slug, entry = next(iter(sorted(chosen.items())))
    agent_sas = entry.get("agents") or {}
    if SMOKE_AGENT not in agent_sas:
        raise OpsError(f"team {entry.get('team', slug)!r} may not pay for {SMOKE_AGENT} (catalog allowed_payers)")
    ctx.require("factory_project")
    sa_id = str(agent_sas[SMOKE_AGENT])
    return SmokeTarget(
        slug=slug,
        team=str(entry.get("team") or slug),
        sa_id=sa_id,
        gsa_email=factory.sa_email(sa_id, ctx.factory_project),
    )


def _broker_id(broker: Mapping[str, Any]) -> str:
    return str(broker.get("id") or broker.get("brokerId") or "")


def _broker_name(broker: Mapping[str, Any]) -> str:
    return str(broker.get("name") or broker.get("brokerName") or _broker_id(broker) or "")


def _broker_strings(broker: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("runtime", "runtimeType", "type", "name", "brokerName", "slug", "id", "brokerId"):
        if broker.get(key):
            values.append(str(broker[key]).lower())
    for key in ("profiles", "runtimes", "capabilities"):
        raw = broker.get(key)
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                values.append(str(k).lower())
                if isinstance(v, Mapping):
                    for sub in ("type", "runtime", "name"):
                        if v.get(sub):
                            values.append(str(v[sub]).lower())
                elif isinstance(v, str):
                    values.append(v.lower())
        elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                if isinstance(item, Mapping):
                    for sub in ("type", "runtime", "name"):
                        if item.get(sub):
                            values.append(str(item[sub]).lower())
                elif item:
                    values.append(str(item).lower())
    return values


def classify_broker_runtime(broker: Mapping[str, Any]) -> str:
    """Classify a Scion runtime broker as ``gke`` (Kubernetes) or ``vm`` (Docker/local)."""
    tokens = _broker_strings(broker)
    if any(marker in token for token in tokens for marker in ("kubernetes", "k8s", "gke")):
        return "gke"
    return "vm"


def is_broker_online(broker: Mapping[str, Any]) -> bool:
    """Whether a hub broker entry reports itself online and ready to accept work."""
    if (
        broker.get("online") is False
        or broker.get("connected") is False
        or broker.get("commandsConnected") is False
        or broker.get("policyEligible") is False
    ):
        return False
    state = str(broker.get("status") or broker.get("connectionState") or broker.get("state") or "").strip().lower()
    return state not in _OFFLINE_STATES


def select_broker(
    brokers: Sequence[Mapping[str, Any]],
    requested_runtime: str,
    project: Mapping[str, Any] | None = None,
) -> tuple[str, Mapping[str, Any] | None]:
    """Select ``(effective_runtime, broker)`` for ``requested_runtime`` (``auto|vm|gke``).

    Raises ``OpsError`` when the requested runtime has no online broker available.
    """
    if requested_runtime not in VALID_RUNTIMES:
        raise OpsError(f"invalid --runtime {requested_runtime!r} (expected one of {', '.join(VALID_RUNTIMES)})")
    online = [b for b in brokers if is_broker_online(b)]
    gke_brokers = [b for b in online if classify_broker_runtime(b) == "gke"]
    vm_brokers = [b for b in online if classify_broker_runtime(b) == "vm"]

    if requested_runtime == "gke":
        if not gke_brokers:
            seen = ", ".join(
                f"{_broker_name(b) or '?'} ({classify_broker_runtime(b)}, {b.get('status') or 'unknown'})"
                for b in brokers
            ) or "none"
            raise OpsError(f"no online GKE runtime broker registered on the hub (brokers seen: {seen})")
        return "gke", gke_brokers[0]

    if requested_runtime == "vm":
        if brokers and not vm_brokers:
            seen = ", ".join(
                f"{_broker_name(b) or '?'} ({classify_broker_runtime(b)}, {b.get('status') or 'unknown'})"
                for b in brokers
            )
            raise OpsError(f"no online VM runtime broker registered on the hub (brokers seen: {seen})")
        return "vm", (vm_brokers[0] if vm_brokers else None)

    # auto
    if brokers and not online:
        raise OpsError(f"no online runtime broker registered on the hub ({len(brokers)} broker(s) offline)")
    default_id = str((project or {}).get("defaultRuntimeBrokerId") or (project or {}).get("runtimeBrokerId") or "")
    if default_id:
        for broker in online:
            if _broker_id(broker) == default_id:
                return classify_broker_runtime(broker), broker
    if gke_brokers and not vm_brokers:
        return "gke", gke_brokers[0]
    if vm_brokers and not gke_brokers:
        return "vm", vm_brokers[0]
    if gke_brokers and vm_brokers:
        return "auto", None
    return "vm", None


# ------------------------------------------------------------------------------------------
# agent request & polling
# ------------------------------------------------------------------------------------------


def smoke_agent_name() -> str:
    return f"{SMOKE_NAME_PREFIX}{uuid.uuid4().hex[:8]}"


def build_smoke_request(
    target: SmokeTarget,
    *,
    name: str | None = None,
    broker_id: str | None = None,
) -> dict[str, Any]:
    """Build the ``CreateAgentRequest`` body (without ``projectId``) for the ephemeral smoke run."""
    body: dict[str, Any] = {
        "name": name or smoke_agent_name(),
        "template": SMOKE_AGENT,
        "task": SMOKE_PROMPT,
        "acceptAsyncLaunch": True,
        "agentRole": SMOKE_ROLE,
        "labels": {
            "esmeralda-team": target.team,
            "esmeralda-agent": SMOKE_AGENT,
            "esmeralda-verify": "factory",
        },
        "config": {"env": {"ESMERALDA_ORIGIN": "cli"}},
        "gcp_identity": {
            "metadata_mode": "assign",
            "service_account_id": target.gsa_email,
        },
    }
    if broker_id:
        body["runtimeBrokerId"] = broker_id
    return body


def evaluate_agent_state(data: Mapping[str, Any]) -> tuple[str, str]:
    """Classify one ``GET .../agents/{agent}`` snapshot as ``('done'|'failed'|'running', detail)``."""
    info = factory_debug.agent_summary(dict(data))
    phase = str(info.get("phase") or "").strip().lower()
    activity = str(info.get("activity") or "").strip().lower()
    exit_code = info.get("exit_code")
    exit_reason = str(info.get("exit_reason") or "").strip().lower()
    message = str(info.get("message") or "").strip()
    model_calls = _as_int(info.get("model_calls")) or 0
    turns = _as_int(info.get("turns")) or 0

    bits = [b for b in (phase or "unknown", activity, exit_reason) if b]
    if exit_code is not None:
        bits.append(f"exit={exit_code}")
    if model_calls:
        bits.append(f"model_calls={model_calls}")
    summary = ", ".join(bits)
    if message:
        summary = f"{summary}: {repo.short(message, 160)}"

    if phase in _FAILURE_PHASES:
        return "failed", summary
    if phase in _TERMINAL_OK_PHASES:
        if exit_code not in (None, 0) or exit_reason in _FAILURE_REASONS or activity in _FAILURE_ACTIVITIES:
            return "failed", summary
        return "done", summary
    if activity in _FAILURE_ACTIVITIES:
        return "failed", summary
    if activity in _COMPLETED_ACTIVITIES:
        return "done", summary
    if activity in _IDLE_ACTIVITIES and (model_calls >= 1 or turns >= 1):
        return "done", summary
    if phase == "suspended" and exit_code not in (None, 0):
        return "failed", summary
    return "running", summary


def wait_for_agent(
    client: HubClient,
    project_id: str,
    agent_ref: str,
    *,
    timeout: float = DEFAULT_AGENT_TIMEOUT,
    poll_initial: float = DEFAULT_POLL_INITIAL,
    poll_max: float = DEFAULT_POLL_MAX,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[bool, dict[str, Any], str]:
    """Poll an ephemeral smoke agent with bounded backoff until it completes, fails, or times out."""
    deadline = monotonic() + timeout
    delay = max(0.0, poll_initial)
    last_data: dict[str, Any] = {}
    last_detail = "no status received"

    while True:
        last_data = client.get_agent(project_id, agent_ref)
        state, last_detail = evaluate_agent_state(last_data)
        if state == "done":
            return True, last_data, last_detail
        if state == "failed":
            return False, last_data, last_detail
        remaining = deadline - monotonic()
        if remaining <= 0:
            return False, last_data, f"timed out after {timeout:.0f}s (last: {last_detail})"
        sleep(min(delay, remaining))
        delay = min(delay * 1.5, poll_max) if delay > 0 else 0.0


def _failure_log_snippet(client: HubClient, project_id: str, agent_ref: str) -> str:
    try:
        raw = client.agent_logs(project_id, agent_ref, tail=20)
    except HubError:
        return ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return repo.short(" | ".join(lines[-5:]), 240) if lines else ""


# ------------------------------------------------------------------------------------------
# BigQuery usage_events query & assertions
# ------------------------------------------------------------------------------------------


def query_smoke_usage(
    project: str,
    dataset: str,
    *,
    since: str,
    agent_id: str,
    agent_name: str,
    credentials: Any = None,
    transport: Any = None,
) -> list[dict[str, Any]]:
    """Query ``usage_events`` for the smoke run's ``llm.call`` rows (BigQuery REST ``jobs.query``)."""
    import google.auth
    import google.auth.transport.requests
    import httpx

    if credentials is None:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/bigquery.readonly"])
    credentials.refresh(google.auth.transport.requests.Request())
    body = {
        "query": SMOKE_USAGE_SQL.format(project=project, dataset=dataset),
        "useLegacySql": False,
        "parameterMode": "NAMED",
        "queryParameters": [
            {"name": "since", "parameterType": {"type": "STRING"}, "parameterValue": {"value": since}},
            {"name": "agent_id", "parameterType": {"type": "STRING"}, "parameterValue": {"value": agent_id}},
            {"name": "agent_name", "parameterType": {"type": "STRING"}, "parameterValue": {"value": agent_name}},
        ],
        "timeoutMs": 60000,
    }
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries"
    with httpx.Client(transport=transport, timeout=90) as http:
        response = http.post(url, json=body, headers={"Authorization": f"Bearer {credentials.token}"})
        response.raise_for_status()
        data = response.json()
    if not data.get("jobComplete", True):
        raise RuntimeError("BigQuery query did not complete within 60s")
    names = [f["name"] for f in data.get("schema", {}).get("fields", [])]
    return [{name: cell.get("v") for name, cell in zip(names, row.get("f", []))} for row in data.get("rows", [])]


def validate_principal(
    principal: str,
    *,
    runtime: str,
    expected_sa_id: str,
    expected_gsa_email: str,
) -> tuple[bool, str, str]:
    """Validate ``caller_principal`` against the expected runtime identity model.

    Returns ``(ok, detected_runtime, detail)``.
    """
    value = (principal or "").strip()
    spiffe_match = GKE_SPIFFE_PRINCIPAL_RE.fullmatch(value)
    gsa_match = VM_GSA_PRINCIPAL_RE.fullmatch(value)

    if runtime == "gke":
        if not spiffe_match:
            return (
                False,
                "",
                f"caller_principal={value!r} is not a GKE SPIFFE principal "
                f"(expected principal://.../resources/container/.../ns/scion-agents/sa/{expected_sa_id})",
            )
        if spiffe_match.group(1) != expected_sa_id:
            return (
                False,
                "gke",
                f"caller_principal KSA={spiffe_match.group(1)!r} != expected {expected_sa_id!r}",
            )
        return True, "gke", "gke-spiffe"

    if runtime == "vm":
        if not gsa_match or value.lower() != expected_gsa_email.lower():
            return (
                False,
                "",
                f"caller_principal={value!r} != expected VM GSA {expected_gsa_email!r}",
            )
        return True, "vm", "vm-gsa"

    # auto: accept either valid GKE SPIFFE principal or valid VM GSA for expected_sa_id
    if spiffe_match and spiffe_match.group(1) == expected_sa_id:
        return True, "gke", "gke-spiffe"
    if gsa_match and value.lower() == expected_gsa_email.lower():
        return True, "vm", "vm-gsa"
    return (
        False,
        "",
        f"caller_principal={value!r} matched neither expected VM GSA {expected_gsa_email!r} "
        f"nor GKE SPIFFE KSA {expected_sa_id!r}",
    )


def validate_usage_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    runtime: str,
    expected_team: str,
    expected_workload: str,
    expected_sa_id: str,
    expected_gsa_email: str,
) -> tuple[bool, dict[str, Any] | None, list[str], str]:
    """Validate BigQuery ``usage_events`` rows for the smoke run.

    Returns ``(passed, normalized_row, errors, detected_runtime)``.
    """
    if not rows:
        return False, None, ["no matching llm.call row found in usage_events"], ""

    raw = rows[0]
    http_status = _as_int(raw.get("http_status_code"))
    caller_verified = _as_bool(raw.get("caller_verified"))
    billing_team = str(raw.get("billing_team") or "")
    workload_name = str(raw.get("workload_name") or "")
    caller_principal = str(raw.get("caller_principal") or "")

    normalized = {
        "timestamp": str(raw.get("timestamp") or ""),
        "event": str(raw.get("event") or "llm.call"),
        "http_status_code": http_status,
        "caller_verified": caller_verified,
        "caller_principal": caller_principal,
        "billing_team": billing_team,
        "billing_status": str(raw.get("billing_status") or ""),
        "workload_name": workload_name,
        "run_id": str(raw.get("run_id") or ""),
        "run_root": str(raw.get("run_root") or ""),
        "run_agent": str(raw.get("run_agent") or ""),
        "run_scion_project": str(raw.get("run_scion_project") or ""),
        "input_tokens": _as_int(raw.get("input_tokens")),
        "output_tokens": _as_int(raw.get("output_tokens")),
    }

    errors: list[str] = []
    if http_status != 200:
        errors.append(f"http_status_code={http_status} (expected 200)")
    if not caller_verified:
        errors.append(f"caller_verified={caller_verified!r} (expected True)")
    if billing_team != expected_team:
        errors.append(f"billing_team={billing_team!r} (expected {expected_team!r})")
    if workload_name != expected_workload:
        errors.append(f"workload_name={workload_name!r} (expected {expected_workload!r})")

    principal_ok, detected_runtime, principal_detail = validate_principal(
        caller_principal,
        runtime=runtime,
        expected_sa_id=expected_sa_id,
        expected_gsa_email=expected_gsa_email,
    )
    if not principal_ok:
        errors.append(principal_detail)

    return not errors, normalized, errors, detected_runtime


def poll_usage_events(
    query_fn: UsageQueryFn,
    governance_project: str,
    dataset: str,
    *,
    since: str,
    agent_id: str,
    agent_name: str,
    timeout: float = DEFAULT_BQ_TIMEOUT,
    poll_interval: float = DEFAULT_BQ_POLL_INTERVAL,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Poll BigQuery ``usage_events`` briefly to absorb Cloud Logging -> BigQuery streaming lag."""
    deadline = monotonic() + timeout
    while True:
        rows = query_fn(
            governance_project,
            dataset,
            since=since,
            agent_id=agent_id,
            agent_name=agent_name,
        )
        if rows:
            return rows
        remaining = deadline - monotonic()
        if remaining <= 0:
            return []
        sleep(min(max(0.0, poll_interval), remaining))


# ------------------------------------------------------------------------------------------
# pipeline
# ------------------------------------------------------------------------------------------


def _resolve_governance_project(root: Path, env: str, *, state_repo: str | None = None) -> str:
    source = Path(state_repo).expanduser().resolve() if state_repo else root
    outputs, _ = factory._outputs(source, env, factory.PROJECTS_UNIT)
    return str(outputs.get("governance_project_id") or "")


def _list_brokers_safe(client: HubClient, project_id: str) -> list[dict[str, Any]]:
    """Fetch runtime brokers linked to the project (``/projects/{id}/providers``, else ``/runtime-brokers``)."""
    try:
        providers = client.list_project_providers(project_id)
        if providers:
            return providers
    except HubError as exc:
        if exc.status not in (403, 404, 405, 501):
            raise
    try:
        brokers = client.list_runtime_brokers(project_id)
        if brokers:
            return brokers
        return client.list_runtime_brokers()
    except HubError as exc:
        if exc.status in (403, 404, 405, 501):
            return []
        raise


def verify_factory(
    root: Path,
    env: str,
    *,
    runtime: str = "auto",
    team: str | None = None,
    keep_agent: bool = False,
    auth: str = "auto",
    hub_url: str | None = None,
    state_repo: str | None = None,
    agent_timeout: float = DEFAULT_AGENT_TIMEOUT,
    bq_timeout: float = DEFAULT_BQ_TIMEOUT,
    poll_initial: float = DEFAULT_POLL_INITIAL,
    poll_max: float = DEFAULT_POLL_MAX,
    bq_poll_interval: float = DEFAULT_BQ_POLL_INTERVAL,
    # Test seams
    ctx: factory.Context | None = None,
    client: HubClient | None = None,
    governance_project: str | None = None,
    usage_dataset: str | None = None,
    query_usage_fn: UsageQueryFn | None = None,
    agent_name: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    now_utc: Callable[[], dt.datetime] | None = None,
) -> dict[str, Any]:
    """Run the 5-stage end-to-end Agent Factory verification pipeline."""
    if runtime not in VALID_RUNTIMES:
        raise OpsError(f"invalid --runtime {runtime!r} (expected one of {', '.join(VALID_RUNTIMES)})")

    started = monotonic()
    resolved_ctx = ctx or factory.load_context(root, env, state_repo=state_repo, hub_url=hub_url)
    target = resolve_target(root, resolved_ctx, team=team)
    gov_project = governance_project if governance_project is not None else _resolve_governance_project(
        root, env, state_repo=state_repo
    )
    if not gov_project:
        raise OpsError(
            f"missing governance_project_id output for {env}: deploy {factory.PROJECTS_UNIT} "
            "or pass --state-repo pointing at the checkout holding the Terraform state"
        )
    dataset = usage_dataset or f"esmeralda_telemetry_logs_{env}"
    query_fn = query_usage_fn or query_smoke_usage
    clock_now = now_utc or (lambda: dt.datetime.now(dt.timezone.utc))

    steps: list[dict[str, Any]] = []
    resolved_runtime = runtime
    broker_info: dict[str, Any] = {}
    agent_info: dict[str, Any] = {}
    usage_row: dict[str, Any] | None = None

    connection = nullcontext(client) if client is not None else factory.connect(resolved_ctx, auth)
    with connection as hub:
        # 1. Hub health, target project/template & runtime broker check
        step_started = monotonic()
        try:
            health = hub.health()
            health_status = str(health.get("status") or "ok").lower()
            if health_status in ("error", "unhealthy", "fail", "down"):
                raise OpsError(f"hub health check reported unhealthy status: {health_status}")
            project = hub.find_project(target.slug)
            if project is None:
                raise OpsError(f"project '{target.slug}' does not exist on the hub (run `esmeralda factory sync`)")
            project_id = str(project["id"])
            if hub.find_template(project_id, SMOKE_AGENT) is None:
                raise OpsError(
                    f"template '{SMOKE_AGENT}' is not synced on project '{target.slug}' "
                    f"(run `esmeralda factory sync --env {env}`)"
                )
            brokers = _list_brokers_safe(hub, project_id)
            resolved_runtime, selected_broker = select_broker(brokers, runtime, project)
            broker_id = _broker_id(selected_broker) if selected_broker else ""
            broker_name = (_broker_name(selected_broker) or "hub-default") if selected_broker else "hub-default"
            broker_info = {"id": broker_id, "name": broker_name, "runtime": resolved_runtime}
            steps.append(
                {
                    "step": "factory:hub-and-broker",
                    "passed": True,
                    "seconds": round(monotonic() - step_started, 1),
                    "detail": (
                        f"hub {health_status}, project '{target.slug}' (team {target.team}), "
                        f"broker '{broker_name}' (runtime={resolved_runtime})"
                    ),
                }
            )
        except (OpsError, HubError) as exc:
            steps.append(
                {
                    "step": "factory:hub-and-broker",
                    "passed": False,
                    "seconds": round(monotonic() - step_started, 1),
                    "detail": repo.short(str(exc), 300),
                }
            )
            return _result(
                env=env,
                runtime=runtime,
                resolved_runtime=resolved_runtime,
                target=target,
                broker=broker_info,
                agent=agent_info,
                usage=usage_row,
                keep_agent=keep_agent,
                steps=steps,
                started=started,
                monotonic=monotonic,
            )

        # 2. Start ephemeral smoke agent (always baseline role)
        created_agent_ref = ""
        agent_slug = ""
        agent_id = ""
        since_dt = clock_now() - dt.timedelta(seconds=CLOCK_SKEW_SECONDS)
        since_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        step_started = monotonic()
        req_body = build_smoke_request(
            target,
            name=agent_name,
            broker_id=broker_info.get("id") or None,
        )
        create_timeout = max(60.0, min(agent_timeout, 180.0))
        try:
            created, start_warnings, _, recovered = factory.create_agent_with_recovery(
                hub, project_id, req_body, timeout=create_timeout,
            )
            agent_id = str(created.get("id") or "")
            agent_slug = str(created.get("slug") or created.get("name") or req_body["name"])
            created_agent_ref = agent_id or agent_slug
            agent_info = {
                "id": agent_id,
                "slug": agent_slug,
                "template": SMOKE_AGENT,
                "role": SMOKE_ROLE,
                "phase": str(created.get("phase") or "provisioning"),
            }
        except (OpsError, HubError) as exc:
            steps.append(
                {
                    "step": "factory:start-agent",
                    "passed": False,
                    "seconds": round(monotonic() - step_started, 1),
                    "detail": repo.short(str(exc), 300),
                }
            )
            return _result(
                env=env,
                runtime=runtime,
                resolved_runtime=resolved_runtime,
                target=target,
                broker=broker_info,
                agent=agent_info,
                usage=usage_row,
                keep_agent=keep_agent,
                steps=steps,
                started=started,
                monotonic=monotonic,
            )

        # Launch wait, 3 & 4 inside try/finally so the ephemeral smoke agent is ALWAYS deleted (unless --keep-agent)
        try:
            launch_remaining = max(0.0, create_timeout - (monotonic() - step_started))
            created, settled = factory.wait_for_launch(
                hub,
                project_id,
                created_agent_ref,
                created,
                timeout=launch_remaining,
                poll_initial=poll_initial,
                poll_max=poll_max,
                sleep=sleep,
                monotonic=monotonic,
            )
            agent_id = str(created.get("id") or agent_id)
            agent_slug = str(created.get("slug") or created.get("name") or agent_slug)
            created_agent_ref = agent_id or agent_slug
            launch_phase = str(created.get("phase") or "provisioning").strip().lower()
            agent_info["phase"] = launch_phase
            if launch_phase in _FAILURE_PHASES:
                launch_detail = f"agent '{agent_slug}' entered phase '{launch_phase}' during async launch"
                snippet = _failure_log_snippet(hub, project_id, created_agent_ref)
                if snippet:
                    launch_detail = f"{launch_detail} | logs: {snippet}"
                steps.append(
                    {
                        "step": "factory:start-agent",
                        "passed": False,
                        "seconds": round(monotonic() - step_started, 1),
                        "detail": repo.short(launch_detail, 360),
                    }
                )
                return _result(
                    env=env,
                    runtime=runtime,
                    resolved_runtime=resolved_runtime,
                    target=target,
                    broker=broker_info,
                    agent=agent_info,
                    usage=usage_row,
                    keep_agent=keep_agent,
                    steps=steps,
                    started=started,
                    monotonic=monotonic,
                )
            start_detail = (
                f"started '{agent_slug}' (id={agent_id or '-'}, template={SMOKE_AGENT}, "
                f"role={SMOKE_ROLE}, phase={launch_phase})"
            )
            if recovered and start_warnings:
                start_detail = f"{start_detail} [recovered: {start_warnings[0]}]"
            elif not settled:
                start_detail = f"{start_detail} [still launching]"
            steps.append(
                {
                    "step": "factory:start-agent",
                    "passed": True,
                    "seconds": round(monotonic() - step_started, 1),
                    "detail": repo.short(start_detail, 300),
                }
            )
            # 3. Poll agent completion
            step_started = monotonic()
            agent_ok = False
            try:
                agent_ok, final_data, status_detail = wait_for_agent(
                    hub,
                    project_id,
                    created_agent_ref,
                    timeout=agent_timeout,
                    poll_initial=poll_initial,
                    poll_max=poll_max,
                    sleep=sleep,
                    monotonic=monotonic,
                )
                if final_data:
                    agent_info.update(factory_debug.agent_summary(final_data))
                if not agent_ok:
                    snippet = _failure_log_snippet(hub, project_id, created_agent_ref)
                    if snippet:
                        status_detail = f"{status_detail} | logs: {snippet}"
                steps.append(
                    {
                        "step": "factory:agent-completion",
                        "passed": agent_ok,
                        "seconds": round(monotonic() - step_started, 1),
                        "detail": repo.short(status_detail, 360),
                    }
                )
            except (OpsError, HubError) as exc:
                steps.append(
                    {
                        "step": "factory:agent-completion",
                        "passed": False,
                        "seconds": round(monotonic() - step_started, 1),
                        "detail": repo.short(f"polling failed: {exc}", 300),
                    }
                )

            # 4. Verify BigQuery usage_events attribution (run only if agent completed cleanly)
            if agent_ok:
                step_started = monotonic()
                try:
                    rows = poll_usage_events(
                        query_fn,
                        gov_project,
                        dataset,
                        since=since_iso,
                        agent_id=agent_id or agent_slug,
                        agent_name=agent_slug,
                        timeout=bq_timeout,
                        poll_interval=bq_poll_interval,
                        sleep=sleep,
                        monotonic=monotonic,
                    )
                    bq_ok, usage_row, errors, detected_runtime = validate_usage_rows(
                        rows,
                        runtime=resolved_runtime,
                        expected_team=target.team,
                        expected_workload=SMOKE_AGENT,
                        expected_sa_id=target.sa_id,
                        expected_gsa_email=target.gsa_email,
                    )
                    if detected_runtime:
                        resolved_runtime = detected_runtime
                    if bq_ok and usage_row is not None:
                        detail = (
                            f"HTTP 200, verified=true, team={usage_row['billing_team']}, "
                            f"workload={usage_row['workload_name']}, runtime={resolved_runtime}, "
                            f"principal={repo.short(usage_row['caller_principal'], 90)}"
                        )
                    else:
                        detail = "; ".join(errors) or "usage_events validation failed"
                    steps.append(
                        {
                            "step": "factory:usage-events",
                            "passed": bq_ok,
                            "seconds": round(monotonic() - step_started, 1),
                            "detail": repo.short(detail, 360),
                        }
                    )
                except Exception as exc:  # noqa: BLE001 - capture BQ/auth errors cleanly before cleanup
                    steps.append(
                        {
                            "step": "factory:usage-events",
                            "passed": False,
                            "seconds": round(monotonic() - step_started, 1),
                            "detail": repo.short(f"usage_events query failed: {type(exc).__name__}: {exc}", 300),
                        }
                    )
        finally:
            if created_agent_ref:
                cleanup_started = monotonic()
                if keep_agent:
                    steps.append(
                        {
                            "step": "factory:cleanup",
                            "passed": True,
                            "skipped": True,
                            "seconds": 0.0,
                            "detail": f"kept smoke agent '{agent_slug}' (--keep-agent)",
                        }
                    )
                else:
                    try:
                        hub.delete_agent(project_id, created_agent_ref)
                    except HubError as exc:
                        if exc.status == 404:
                            steps.append(
                                {
                                    "step": "factory:cleanup",
                                    "passed": True,
                                    "seconds": round(monotonic() - cleanup_started, 1),
                                    "detail": f"smoke agent '{agent_slug}' already removed",
                                }
                            )
                        else:
                            steps.append(
                                {
                                    "step": "factory:cleanup",
                                    "passed": False,
                                    "seconds": round(monotonic() - cleanup_started, 1),
                                    "detail": repo.short(f"failed to delete smoke agent '{agent_slug}': {exc}", 300),
                                }
                            )
                    except Exception as exc:  # noqa: BLE001 - never lose cleanup errors
                        steps.append(
                            {
                                "step": "factory:cleanup",
                                "passed": False,
                                "seconds": round(monotonic() - cleanup_started, 1),
                                "detail": repo.short(
                                    f"failed to delete smoke agent '{agent_slug}': {type(exc).__name__}: {exc}", 300
                                ),
                            }
                        )
                    else:
                        steps.append(
                            {
                                "step": "factory:cleanup",
                                "passed": True,
                                "seconds": round(monotonic() - cleanup_started, 1),
                                "detail": f"deleted smoke agent '{agent_slug}'",
                            }
                        )

    return _result(
        env=env,
        runtime=runtime,
        resolved_runtime=resolved_runtime,
        target=target,
        broker=broker_info,
        agent=agent_info,
        usage=usage_row,
        keep_agent=keep_agent,
        steps=steps,
        started=started,
        monotonic=monotonic,
    )


def _result(
    *,
    env: str,
    runtime: str,
    resolved_runtime: str,
    target: SmokeTarget,
    broker: dict[str, Any],
    agent: dict[str, Any],
    usage: dict[str, Any] | None,
    keep_agent: bool,
    steps: list[dict[str, Any]],
    started: float,
    monotonic: Callable[[], float],
) -> dict[str, Any]:
    return {
        "env": env,
        "scenario": "factory",
        "runtime": runtime,
        "resolved_runtime": resolved_runtime,
        "team": target.team,
        "project": target.slug,
        "broker": broker,
        "agent": agent,
        "usage": usage,
        "keep_agent": keep_agent,
        "passed": bool(steps) and all(bool(s.get("passed")) for s in steps),
        "steps": steps,
        "seconds": round(monotonic() - started, 1),
    }
