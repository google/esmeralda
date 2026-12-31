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

"""Unit tests for ``esmeralda verify --scenario factory`` (``esmeralda.ops.verify_factory``)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import envfile, factory, runtime, scion_hub, verify_factory
from esmeralda.ops.repo import OpsError
from esmeralda.ops.scion_hub import HubClient

PUBLIC = "https://hub.example.test"
FACTORY_PROJECT = "esm-dev-factory-mock"
GOV_PROJECT = "esm-dev-gov-mock"
TOKEN = "scion_pat_" + "z" * 24  # synthetic

EXPECTED_SA_ID = "fa-ec-bld-dev"
EXPECTED_GSA = f"{EXPECTED_SA_ID}@{FACTORY_PROJECT}.iam.gserviceaccount.com"
EXPECTED_SPIFFE = (
    "principal://agents.global.org-123456789012.system.id.goog/"
    "resources/container/projects/123456789012/locations/us-central1-c/"
    f"clusters/scion-gke-dev/ns/scion-agents/sa/{EXPECTED_SA_ID}"
)

AGENTS = {
    "esmeralda-lead": {"owner_team": "ai-coe", "short": "lead", "scion_template": "apps/factory/agents/esmeralda-lead"},
    "esmeralda-builder": {
        "owner_team": "platform",
        "short": "bld",
        "scion_template": "apps/factory/agents/esmeralda-builder",
    },
}
PROJECTS = {
    "esmeralda-contributors": {
        "team": "esmeralda-contributors",
        "default_cost_center": "cc-esmeralda-contributors",
        "cost_centers": ["cc-esmeralda-contributors"],
        "agents": {"esmeralda-builder": EXPECTED_SA_ID, "esmeralda-lead": "fa-ec-lead-dev"},
    },
    "cx-factory": {
        "team": "cx",
        "default_cost_center": "cc-cx",
        "cost_centers": ["cc-cx"],
        "agents": {"esmeralda-builder": "fa-cx-bld-dev", "esmeralda-lead": "fa-cx-lead-dev"},
    },
}


@pytest.fixture(autouse=True)
def _no_user_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "no-such-env-file"))


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "infrastructure" / "live").mkdir(parents=True)
    (root / "infrastructure" / "live" / "root.hcl").write_text("# test checkout\n")
    resolved = root / "catalog" / ".resolved"
    resolved.mkdir(parents=True)
    (resolved / "dev.json").write_text(json.dumps({"factory_agents": AGENTS, "factory_projects": PROJECTS}))
    for name in AGENTS:
        tpl = root / "apps/factory/agents" / name
        tpl.mkdir(parents=True)
        (tpl / "scion-agent.yaml").write_text(f"harness: gemini-cli\n# {name}\n")
    return root


def _ctx(**overrides: Any) -> factory.Context:
    base: dict[str, Any] = dict(
        env="dev",
        hub_url=PUBLIC,
        instance="scion-hub-test",
        zone="us-central1-c",
        factory_project=FACTORY_PROJECT,
        vertex_project="esm-dev-cx-agents-mock",
    )
    base.update(overrides)
    return factory.Context(**base)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(seconds, 1.0)


class FakeVerifyHub:
    """In-memory Scion Hub supporting health, projects, templates, brokers, agent lifecycle, and delete."""

    def __init__(
        self,
        *,
        brokers: list[dict[str, Any]] | None = None,
        providers: list[dict[str, Any]] | None = None,
        poll_states: list[dict[str, Any]] | None = None,
        health_status: str = "ok",
        has_project: bool = True,
        has_template: bool = True,
        logs_text: str = "line 1\nagent error trace\n",
        delete_status: int = 200,
        raise_on_poll: Exception | None = None,
        timeout_on_create: bool = False,
    ) -> None:
        self.health_status = health_status
        self.has_project = has_project
        self.has_template = has_template
        self.brokers = brokers if brokers is not None else [
            {"id": "brk-vm-1", "name": "scion-hub-vm", "runtimeType": "docker", "status": "online"},
        ]
        self.providers = providers
        self.poll_states = list(
            poll_states
            if poll_states is not None
            else [
                {"id": "agent-smoke-1", "slug": "verify-factory-abc12345", "phase": "provisioning"},
                {"id": "agent-smoke-1", "slug": "verify-factory-abc12345", "phase": "running", "activity": "working"},
                {"id": "agent-smoke-1", "slug": "verify-factory-abc12345", "phase": "stopped", "exitCode": 0},
            ]
        )
        self.logs_text = logs_text
        self.delete_status = delete_status
        self.raise_on_poll = raise_on_poll
        self.timeout_on_create = timeout_on_create
        self.created_bodies: list[dict[str, Any]] = []
        self.deleted_agents: list[tuple[str, str]] = []
        self.poll_count = 0
        self.requests: list[httpx.Request] = []

    def client(self) -> HubClient:
        return HubClient(
            PUBLIC, scion_hub.UatAuth(TOKEN), public_url=PUBLIC, transport=httpx.MockTransport(self.handle)
        )

    def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901
        self.requests.append(request)
        method, path = request.method, request.url.path
        query = dict(urllib.parse.parse_qsl(request.url.query.decode()))
        body = json.loads(request.content) if request.content else None
        ok = lambda data, code=200: httpx.Response(code, json=data)  # noqa: E731

        if path == "/health":
            return ok({"status": self.health_status})
        if path == "/api/v1/projects":
            slug = query.get("slug", "")
            if not self.has_project or slug not in PROJECTS:
                return ok({"projects": []})
            return ok({"projects": [{"id": f"pid-{slug}", "slug": slug, "name": slug}]})
        if path == "/api/v1/templates":
            if not self.has_template:
                return ok({"templates": []})
            pid = query.get("projectId", "")
            name = query.get("name", "")
            return ok({"templates": [{"id": "tpl-1", "name": name, "projectId": pid, "scopeId": pid, "files": []}]})
        if path == "/api/v1/runtime-brokers":
            return ok({"brokers": self.brokers})
        parts = path.split("/")
        if len(parts) == 6 and parts[1:4] == ["api", "v1", "projects"] and parts[5] == "providers" and method == "GET":
            return ok({"providers": self.providers or []})
        if len(parts) == 6 and parts[1:4] == ["api", "v1", "projects"] and parts[5] == "agents" and method == "POST":
            self.created_bodies.append(body)
            if self.timeout_on_create:
                raise httpx.ReadTimeout("timed out waiting for cold-start node")
            return ok(
                {
                    "agent": {
                        "id": "agent-smoke-1",
                        "name": body["name"],
                        "slug": body["name"],
                        "phase": "provisioning",
                    }
                },
                201,
            )
        if len(parts) == 7 and parts[1:4] == ["api", "v1", "projects"] and parts[5] == "agents":
            pid, agent_ref = parts[4], parts[6]
            if method == "GET":
                self.poll_count += 1
                if self.raise_on_poll is not None:
                    raise self.raise_on_poll
                idx = min(self.poll_count - 1, len(self.poll_states) - 1)
                return ok({"agent": self.poll_states[idx]})
            if method == "DELETE":
                self.deleted_agents.append((pid, agent_ref))
                if self.delete_status == 404:
                    return ok({"error": {"message": "not found"}}, 404)
                return ok({"deleted": True}, self.delete_status)
        if len(parts) == 8 and parts[1:4] == ["api", "v1", "projects"] and parts[5] == "agents" and parts[7] == "logs":
            return ok({"logs": self.logs_text})
        return ok({"error": {"message": f"unhandled {method} {path}"}}, 404)


def _usage_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "timestamp": "2026-12-03T03:00:10Z",
        "event": "llm.call",
        "http_status_code": "200",
        "caller_verified": "true",
        "caller_principal": EXPECTED_GSA,
        "billing_team": "esmeralda-contributors",
        "billing_status": "catalog_checked",
        "workload_name": "esmeralda-builder",
        "run_id": "agent-smoke-1",
        "run_root": "agent-smoke-1",
        "run_agent": "esmeralda-builder",
        "run_scion_project": "pid-esmeralda-contributors",
        "input_tokens": "120",
        "output_tokens": "12",
    }
    row.update(overrides)
    return row


# ------------------------------------------------------------------------------------------
# Happy paths: VM (GSA) + GKE (SPIFFE) + auto
# ------------------------------------------------------------------------------------------


def test_verify_factory_vm_happy_path_and_cleanup(repo_root: Path) -> None:
    hub = FakeVerifyHub()
    clock = FakeClock()
    bq_calls: list[dict[str, Any]] = []

    def fake_bq(project: str, dataset: str, **kw: Any) -> list[dict[str, Any]]:
        bq_calls.append({"project": project, "dataset": dataset, **kw})
        # Simulate brief streaming lag on the first poll, then return the row.
        return [] if len(bq_calls) == 1 else [_usage_row(caller_principal=EXPECTED_GSA)]

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=fake_bq,
        agent_name="verify-factory-abc12345",
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        now_utc=lambda: dt.datetime(2026, 12, 3, 3, 0, 0, tzinfo=dt.timezone.utc),
    )

    assert result["passed"] is True
    assert result["scenario"] == "factory"
    assert result["runtime"] == "vm"
    assert result["resolved_runtime"] == "vm"
    assert result["team"] == "esmeralda-contributors"
    assert [s["step"] for s in result["steps"]] == [
        "factory:hub-and-broker",
        "factory:start-agent",
        "factory:agent-completion",
        "factory:usage-events",
        "factory:cleanup",
    ]
    assert all(s["passed"] for s in result["steps"])

    # Smoke agent request uses baseline role, esmeralda-builder template, and assign GSA identity
    assert len(hub.created_bodies) == 1
    req = hub.created_bodies[0]
    assert req["name"] == "verify-factory-abc12345"
    assert req["template"] == "esmeralda-builder"
    assert req["agentRole"] == "baseline"
    assert req["runtimeBrokerId"] == "brk-vm-1"
    assert req["gcp_identity"] == {"metadata_mode": "assign", "service_account_id": EXPECTED_GSA}

    # BigQuery queried with correct dataset, project, and run identifiers
    assert len(bq_calls) == 2
    assert bq_calls[0]["project"] == GOV_PROJECT
    assert bq_calls[0]["dataset"] == "esmeralda_telemetry_logs_dev"
    assert bq_calls[0]["agent_id"] == "agent-smoke-1"
    assert bq_calls[0]["agent_name"] == "verify-factory-abc12345"

    # Ephemeral smoke agent deleted after run
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


def test_verify_factory_gke_spiffe_happy_path_and_turn_completion(repo_root: Path) -> None:
    brokers = [
        {"id": "brk-vm-1", "name": "scion-hub-vm", "runtimeType": "docker", "status": "online"},
        {"id": "brk-gke-1", "name": "scion-gke-broker", "runtimeType": "kubernetes", "status": "online"},
    ]
    # Simulate Scion interactive turn completion (phase=running, activity=waiting_for_input, currentModelCalls=1)
    poll_states = [
        {"id": "agent-smoke-1", "slug": "verify-factory-gke00001", "phase": "provisioning"},
        {"id": "agent-smoke-1", "slug": "verify-factory-gke00001", "phase": "running", "activity": "working"},
        {
            "id": "agent-smoke-1",
            "slug": "verify-factory-gke00001",
            "phase": "running",
            "activity": "waiting_for_input",
            "currentModelCalls": 1,
        },
    ]
    hub = FakeVerifyHub(brokers=brokers, poll_states=poll_states)
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="gke",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [_usage_row(caller_principal=EXPECTED_SPIFFE)],
        agent_name="verify-factory-gke00001",
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is True
    assert result["runtime"] == "gke"
    assert result["resolved_runtime"] == "gke"
    assert hub.created_bodies[0]["runtimeBrokerId"] == "brk-gke-1"
    assert hub.created_bodies[0]["agentRole"] == "baseline"
    assert result["usage"]["caller_principal"] == EXPECTED_SPIFFE
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


def test_verify_factory_auto_runtime_accepts_spiffe_when_both_brokers_online(repo_root: Path) -> None:
    brokers = [
        {"id": "brk-vm-1", "name": "scion-hub-vm", "runtimeType": "docker", "status": "online"},
        {"id": "brk-gke-1", "name": "scion-gke-broker", "runtimeType": "kubernetes", "status": "online"},
    ]
    hub = FakeVerifyHub(brokers=brokers)
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="auto",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [_usage_row(caller_principal=EXPECTED_SPIFFE)],
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is True
    assert result["resolved_runtime"] == "gke"
    assert "runtimeBrokerId" not in hub.created_bodies[0]
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


# ------------------------------------------------------------------------------------------
# Fail-loud BigQuery & principal assertions
# ------------------------------------------------------------------------------------------


def test_verify_factory_fails_loud_on_missing_bigquery_row_and_cleans_up(repo_root: Path) -> None:
    hub = FakeVerifyHub()
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [],
        bq_timeout=10.0,
        bq_poll_interval=5.0,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is False
    bq_step = next(s for s in result["steps"] if s["step"] == "factory:usage-events")
    assert bq_step["passed"] is False
    assert "no matching llm.call row" in bq_step["detail"]
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


@pytest.mark.parametrize(
    ("runtime_mode", "row_overrides", "expected_error"),
    [
        ("vm", {"caller_verified": "false"}, "caller_verified=False"),
        ("vm", {"billing_team": "cx"}, "billing_team='cx'"),
        ("vm", {"http_status_code": "403"}, "http_status_code=403"),
        ("vm", {"workload_name": "esmeralda-lead"}, "workload_name='esmeralda-lead'"),
        ("gke", {"caller_principal": EXPECTED_GSA}, "not a GKE SPIFFE principal"),
        (
            "gke",
            {
                "caller_principal": (
                    "principal://agents.global.org-123456789012.system.id.goog/"
                    "resources/container/projects/123456789012/locations/us-central1-c/"
                    "clusters/scion-gke-dev/ns/scion-agents/sa/fa-ec-lead-dev"
                )
            },
            "KSA='fa-ec-lead-dev'",
        ),
        ("vm", {"caller_principal": EXPECTED_SPIFFE}, "expected VM GSA"),
    ],
)
def test_verify_factory_fails_loud_on_invalid_usage_row_and_cleans_up(
    repo_root: Path,
    runtime_mode: str,
    row_overrides: dict[str, Any],
    expected_error: str,
) -> None:
    brokers = [
        {"id": "brk-vm-1", "name": "scion-hub-vm", "runtimeType": "docker", "status": "online"},
        {"id": "brk-gke-1", "name": "scion-gke-broker", "runtimeType": "kubernetes", "status": "online"},
    ]
    hub = FakeVerifyHub(brokers=brokers)
    clock = FakeClock()
    default_principal = EXPECTED_SPIFFE if runtime_mode == "gke" else EXPECTED_GSA
    row = _usage_row(**{"caller_principal": default_principal, **row_overrides})

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime=runtime_mode,
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [row],
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is False
    bq_step = next(s for s in result["steps"] if s["step"] == "factory:usage-events")
    assert bq_step["passed"] is False
    assert expected_error in bq_step["detail"]
    # Cleanup always runs even when BigQuery assertions fail
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


def test_query_smoke_usage_sends_parameterized_bq_request() -> None:
    captured: dict[str, Any] = {}

    class FakeCreds:
        token = "fake-bq-token"

        def refresh(self, _req: Any) -> None:
            return None

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "jobComplete": True,
                "schema": {
                    "fields": [
                        {"name": "http_status_code"},
                        {"name": "caller_verified"},
                        {"name": "billing_team"},
                    ]
                },
                "rows": [{"f": [{"v": "200"}, {"v": "true"}, {"v": "esmeralda-contributors"}]}],
            },
        )

    rows = verify_factory.query_smoke_usage(
        GOV_PROJECT,
        "esmeralda_telemetry_logs_dev",
        since="2026-12-03T03:00:00Z",
        agent_id="agent-smoke-1",
        agent_name="verify-factory-abc12345",
        credentials=FakeCreds(),
        transport=httpx.MockTransport(handler),
    )

    assert captured["url"].endswith(f"/projects/{GOV_PROJECT}/queries")
    assert captured["auth"] == "Bearer fake-bq-token"
    assert captured["body"]["parameterMode"] == "NAMED"
    params = {p["name"]: p["parameterValue"]["value"] for p in captured["body"]["queryParameters"]}
    assert params == {
        "since": "2026-12-03T03:00:00Z",
        "agent_id": "agent-smoke-1",
        "agent_name": "verify-factory-abc12345",
    }
    assert rows == [{"http_status_code": "200", "caller_verified": "true", "billing_team": "esmeralda-contributors"}]


# ------------------------------------------------------------------------------------------
# Guaranteed cleanup on failure / timeout / exception & --keep-agent
# ------------------------------------------------------------------------------------------


def test_verify_factory_cleans_up_on_agent_timeout_and_captures_logs(repo_root: Path) -> None:
    hub = FakeVerifyHub(
        poll_states=[{"id": "agent-smoke-1", "slug": "verify-factory-slow", "phase": "running", "activity": "working"}],
        logs_text="booting proxy\nwaiting for vertex\n",
    )
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: pytest.fail("BigQuery should not run when agent timed out"),
        agent_timeout=15.0,
        poll_initial=5.0,
        poll_max=10.0,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is False
    poll_step = next(s for s in result["steps"] if s["step"] == "factory:agent-completion")
    assert poll_step["passed"] is False
    assert "timed out" in poll_step["detail"]
    assert "waiting for vertex" in poll_step["detail"]
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


def test_verify_factory_cleans_up_on_unexpected_exception(repo_root: Path) -> None:
    hub = FakeVerifyHub(raise_on_poll=RuntimeError("simulated poll crash"))
    clock = FakeClock()

    with pytest.raises(RuntimeError, match="simulated poll crash"):
        verify_factory.verify_factory(
            repo_root,
            "dev",
            runtime="vm",
            ctx=_ctx(),
            client=hub.client(),
            governance_project=GOV_PROJECT,
            query_usage_fn=lambda *a, **kw: [],
            sleep=clock.sleep,
            monotonic=clock.monotonic,
        )

    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


def test_verify_factory_keep_agent_skips_deletion_even_on_failure(repo_root: Path) -> None:
    hub = FakeVerifyHub(
        poll_states=[
            {
                "id": "agent-smoke-1",
                "slug": "verify-factory-keep",
                "phase": "stopped",
                "exitCode": 1,
                "exitReason": "error",
            }
        ]
    )
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        keep_agent=True,
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [],
        agent_name="verify-factory-keep",
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is False
    assert result["keep_agent"] is True
    assert hub.deleted_agents == []
    cleanup = next(s for s in result["steps"] if s["step"] == "factory:cleanup")
    assert cleanup["passed"] is True
    assert cleanup.get("skipped") is True
    assert "kept smoke agent" in cleanup["detail"]


def test_verify_factory_fails_fast_when_gke_broker_missing(repo_root: Path) -> None:
    # Only VM broker online, but user explicitly asked for --runtime gke
    hub = FakeVerifyHub(
        brokers=[{"id": "brk-vm-1", "name": "scion-hub-vm", "runtimeType": "docker", "status": "online"}]
    )

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="gke",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [],
    )

    assert result["passed"] is False
    assert len(result["steps"]) == 1
    assert result["steps"][0]["step"] == "factory:hub-and-broker"
    assert "no online GKE runtime broker" in result["steps"][0]["detail"]
    assert hub.created_bodies == []
    assert hub.deleted_agents == []


# ------------------------------------------------------------------------------------------
# CLI option parsing & runtime.verify dispatch
# ------------------------------------------------------------------------------------------


def test_cli_verify_factory_options_and_dispatch(
    repo_root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = cli._parser()
    ns = parser.parse_args(
        ["verify", "--env", "dev", "--scenario", "factory", "--runtime", "gke", "--team", "cx", "--keep-agent"]
    )
    assert ns.scenario == "factory"
    assert ns.runtime == "gke"
    assert ns.team == "cx"
    assert ns.keep_agent is True

    # Invalid --runtime rejected by argparse
    with pytest.raises(SystemExit):
        parser.parse_args(["verify", "--scenario", "factory", "--runtime", "cloudrun"])

    # --help exits 0 and documents factory options
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["verify", "--help"])
    assert exc_info.value.code == 0
    help_text = capsys.readouterr().out
    assert "factory" in help_text
    assert "--runtime" in help_text
    assert "--keep-agent" in help_text

    # Passing --runtime without --scenario factory fails cleanly (exit 2)
    monkeypatch.setattr(cli, "_resolve_root", lambda _arg: repo_root)
    rc_bad = cli.main(["verify", "--env", "dev", "--runtime", "gke"])
    assert rc_bad == 2
    assert "--scenario factory" in capsys.readouterr().err

    # Dispatching --scenario factory reaches verify_factory via runtime.verify
    captured: dict[str, Any] = {}

    def fake_verify_factory(root: Path, env: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(root=root, env=env, **kwargs)
        return {
            "env": env,
            "scenario": "factory",
            "runtime": kwargs["runtime"],
            "passed": True,
            "steps": [{"step": "factory:hub-and-broker", "passed": True, "seconds": 0.1, "detail": "ok"}],
        }

    monkeypatch.setattr(verify_factory, "verify_factory", fake_verify_factory)

    rc_json = cli.main(
        [
            "verify",
            "--env",
            "dev",
            "--scenario",
            "factory",
            "--runtime",
            "gke",
            "--team",
            "cx",
            "--keep-agent",
            "--json",
        ]
    )
    assert rc_json == 0
    assert captured["runtime"] == "gke"
    assert captured["team"] == "cx"
    assert captured["keep_agent"] is True
    payload = json.loads(capsys.readouterr().out)
    assert payload["scenario"] == "factory"
    assert payload["passed"] is True

    # Direct runtime.verify call also delegates to verify_factory
    res = asyncio.run(runtime.verify(repo_root, "dev", scenario="factory", runtime="vm", team="esmeralda-contributors"))
    assert res["passed"] is True
    assert captured["runtime"] == "vm"
    assert captured["team"] == "esmeralda-contributors"


def test_verify_factory_custom_team_uses_that_teams_identity(repo_root: Path) -> None:
    hub = FakeVerifyHub()
    clock = FakeClock()
    cx_gsa = f"fa-cx-bld-dev@{FACTORY_PROJECT}.iam.gserviceaccount.com"

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        team="cx",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [_usage_row(billing_team="cx", caller_principal=cx_gsa)],
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is True
    assert result["team"] == "cx"
    assert result["project"] == "cx-factory"
    assert hub.created_bodies[0]["gcp_identity"]["service_account_id"] == cx_gsa
    assert hub.deleted_agents == [("pid-cx-factory", "agent-smoke-1")]


def test_verify_factory_invalid_runtime_raises_ops_error(repo_root: Path) -> None:
    with pytest.raises(OpsError, match="invalid --runtime"):
        verify_factory.verify_factory(repo_root, "dev", runtime="bogus", ctx=_ctx(), governance_project=GOV_PROJECT)


def test_verify_factory_discovers_gke_broker_via_project_providers_and_recovers_from_create_timeout(
    repo_root: Path,
) -> None:
    """Live Scion Hub exposes project-linked brokers via /projects/{id}/providers (with brokerId/brokerName)
    and cold-start GKE node autoscale can cause POST /agents to ReadTimeout after creating the agent record."""
    hub = FakeVerifyHub(
        brokers=[],
        providers=[
            {
                "brokerId": "brk-gke-provider-1",
                "brokerName": "scion-gke-broker",
                "status": "online",
                "policyEligible": True,
            }
        ],
        timeout_on_create=True,
    )
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="gke",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [_usage_row(caller_principal=EXPECTED_SPIFFE)],
        agent_name="verify-factory-cold0001",
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is True
    assert result["resolved_runtime"] == "gke"
    assert hub.created_bodies[0]["runtimeBrokerId"] == "brk-gke-provider-1"
    assert hub.created_bodies[0]["acceptAsyncLaunch"] is True
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]


def test_verify_factory_recovers_http_504_start_outcome_unknown_via_agent_id(repo_root: Path) -> None:
    """HTTP 504 with error.code=start_outcome_unknown carries error.details.agentId; recover and poll it."""
    hub = FakeVerifyHub(
        poll_states=[
            {"id": "ag-504-uuid", "slug": "verify-factory-504", "phase": "starting"},
            {"id": "ag-504-uuid", "slug": "verify-factory-504", "phase": "running", "activity": "working"},
            {"id": "ag-504-uuid", "slug": "verify-factory-504", "phase": "stopped", "exitCode": 0},
        ],
    )
    orig_handle = hub.handle
    fetched_refs: list[str] = []

    def handle_with_504(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/agents"):
            body = json.loads(request.content)
            hub.created_bodies.append(body)
            return httpx.Response(
                504,
                json={
                    "error": {
                        "code": "start_outcome_unknown",
                        "message": "broker dispatch timed out",
                        "details": {"agentId": "ag-504-uuid", "phase": "starting"},
                    }
                },
            )
        if request.method == "GET" and "/agents/" in request.url.path and not request.url.path.endswith("/logs"):
            fetched_refs.append(request.url.path.rsplit("/", 1)[1])
        return orig_handle(request)

    hub.handle = handle_with_504  # type: ignore[method-assign]
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: [_usage_row()],
        agent_name="verify-factory-504",
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is True
    assert hub.created_bodies[0]["acceptAsyncLaunch"] is True
    assert fetched_refs and all(ref == "ag-504-uuid" for ref in fetched_refs)
    start_step = next(s for s in result["steps"] if s["step"] == "factory:start-agent")
    assert start_step["passed"] is True
    assert "start_outcome_unknown" in start_step["detail"]
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "ag-504-uuid")]


def test_verify_factory_cleans_up_when_async_launch_enters_error_phase(repo_root: Path) -> None:
    hub = FakeVerifyHub(
        poll_states=[
            {"id": "agent-smoke-1", "slug": "verify-factory-err", "phase": "error"},
        ],
        logs_text="pod failed to schedule\n",
    )
    clock = FakeClock()

    result = verify_factory.verify_factory(
        repo_root,
        "dev",
        runtime="vm",
        ctx=_ctx(),
        client=hub.client(),
        governance_project=GOV_PROJECT,
        query_usage_fn=lambda *a, **kw: pytest.fail("BigQuery should not run when async launch failed"),
        sleep=clock.sleep,
        monotonic=clock.monotonic,
    )

    assert result["passed"] is False
    start_step = next(s for s in result["steps"] if s["step"] == "factory:start-agent")
    assert start_step["passed"] is False
    assert "error" in start_step["detail"]
    assert hub.deleted_agents == [("pid-esmeralda-contributors", "agent-smoke-1")]
