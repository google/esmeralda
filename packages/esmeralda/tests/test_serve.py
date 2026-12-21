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

"""esmeralda serve: the ADK command line, the A2A server (queried in memory), and env handling."""

import asyncio
import io
import os
import sys
import textwrap

import httpx
import pytest
from test_query import FAKE_AGENT

from esmeralda import cli, context, serve
from esmeralda import query as q
from esmeralda.config import AgentConfig
from esmeralda.report import Report

A2A_YAML = """
name: fake-a2a
framework: a2a
env:
  AGENT_NAME: fake_agent
local_env:
  FAKE_LOCAL: "on"
agent_card:
  name: fake-a2a
  description: A fake A2A agent
  version: "2.0.0"
  url: https://fake-a2a.esmeralda.internal
  preferred_transport: HTTP+JSON
  capabilities:
    streaming: false
  default_input_modes: ["text/plain"]
  default_output_modes: ["application/json"]
  skills:
    - id: answer
      name: Answer
      description: Answers
      tags: [fake]
"""


@pytest.fixture
def a2a_dir(tmp_path, monkeypatch, offline_vertex):
    (tmp_path / "agent.yaml").write_text(textwrap.dedent(A2A_YAML))
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "__init__.py").write_text(FAKE_AGENT)
    for name in [m for m in sys.modules if m == "agent" or m.startswith("agent.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(tmp_path))
    for var in ("FAKE_LOCAL", "A2A_AGENT_URL", "GOOGLE_CLOUD_AGENT_ENGINE_ID"):
        monkeypatch.delenv(var, raising=False)
    yield tmp_path
    sys.modules.pop("agent", None)


def test_adk_command():
    config = AgentConfig(directory="/app", name="x", framework="google-adk")  # type: ignore[arg-type]
    assert serve.adk_command(config, host="0.0.0.0", port=8080, otel_to_cloud=True) == [
        "adk", "api_server", "/app", "--host", "0.0.0.0", "--port", "8080", "--no-reload",
        "--gemini_enterprise_app_name", "agent", "--otel_to_cloud",
    ]  # fmt: skip
    assert serve.adk_command(config, host="127.0.0.1", port=9000, web=True)[:2] == ["adk", "web"]


def test_agent_card_from_yaml(a2a_dir, monkeypatch):
    card = serve.agent_card(AgentConfig.load(a2a_dir))
    assert (card.name, card.version, card.url) == ("fake-a2a", "2.0.0", "https://fake-a2a.esmeralda.internal")
    assert [s.id for s in card.skills] == ["answer"] and card.capabilities.streaming is False

    monkeypatch.setenv("A2A_AGENT_URL", "https://override.esmeralda.internal")
    assert serve.agent_card(AgentConfig.load(a2a_dir)).url == "https://override.esmeralda.internal"


def test_a2a_server_answers_on_every_mount(a2a_dir, monkeypatch):
    config = AgentConfig.load(a2a_dir)
    asgi = serve.a2a_server(config)
    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), **kw))
    caller = context.CallerContext("caller-project", "caller_agent")

    for mount in ("", "/a2a", "/api/a2a"):
        report = Report(stream=io.StringIO(), color=False)
        asyncio.run(q.run(config, q.Query("hi", caller=caller), report, url=f"http://localhost:8080{mount}"))
        assert report.summary() == 0, report.stream.getvalue()
        assert report.task_state == "completed" and "fake answer" in report.answer
    assert sys.modules["agent"].SEEN_CALLERS[-1] == caller


def test_serve_adk_execs_with_env(tmp_path, monkeypatch):
    (tmp_path / "agent.yaml").write_text(
        "name: x\nframework: google-adk\nenv:\n  FAKE_ENV: deployed\nlocal_env:\n  FAKE_LOCAL: 'on'\n"
    )
    for var in ("FAKE_ENV", "FAKE_LOCAL", "PORT"):
        monkeypatch.delenv(var, raising=False)
    calls = []
    monkeypatch.setattr(serve.os, "chdir", lambda path: calls.append(("chdir", str(path))))
    monkeypatch.setattr(serve.os, "execvp", lambda file, args: calls.append(("exec", args)))

    serve.serve(AgentConfig.load(tmp_path), otel_to_cloud=True)
    assert os.environ["FAKE_ENV"] == "deployed" and "FAKE_LOCAL" not in os.environ  # local_env only with local=True
    assert calls[-1][1][:3] == ["adk", "api_server", str(tmp_path)] and "--otel_to_cloud" in calls[-1][1]
    assert "8080" in calls[-1][1]

    serve.serve(AgentConfig.load(tmp_path), local=True, port=9001)
    assert os.environ["FAKE_LOCAL"] == "on" and "9001" in calls[-1][1]


def test_serve_web_is_adk_only(a2a_dir):
    with pytest.raises(ValueError, match="ADK"):
        serve.serve(AgentConfig.load(a2a_dir), web=True)


def test_serve_adk_as_child_returns_its_exit_code(tmp_path, monkeypatch):
    (tmp_path / "agent.yaml").write_text("name: x\nframework: google-adk\n")
    calls = []
    monkeypatch.setattr(serve.os, "execvp", lambda *a: pytest.fail("must not exec"))
    monkeypatch.setattr(serve, "run_child", lambda cmd, cwd: calls.append((cmd, cwd)) or 3)
    config = AgentConfig.load(tmp_path)
    assert serve.serve(config, port=9002, replace_process=False) == 3
    assert calls[0][0][:2] == ["adk", "api_server"] and "9002" in calls[0][0] and calls[0][1] == config.directory


def test_run_child_exit_code():
    assert serve.run_child([sys.executable, "-c", "raise SystemExit(4)"], cwd=".") == 4


def test_run_child_stops_the_child_on_ctrl_c(monkeypatch):
    class Proc:
        signals: list = []

        def __init__(self, *a, **k):
            self.returncode = None
            self.waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt  # Ctrl+C while serving
            if self.returncode is None:
                raise serve.subprocess.TimeoutExpired("adk", timeout)  # ignores SIGINT and SIGTERM
            return self.returncode

        def poll(self):
            return self.returncode

        def send_signal(self, sig):
            Proc.signals.append(sig)
            if sig == serve.signal.SIGKILL:
                self.returncode = -9

    monkeypatch.setattr(serve.subprocess, "Popen", Proc)
    with pytest.raises(KeyboardInterrupt):
        serve.run_child(["adk"], cwd=".", stop_timeout=0.01)
    assert Proc.signals == [serve.signal.SIGTERM, serve.signal.SIGKILL]


def test_cli_serve_without_agent_yaml(tmp_path, capsys):
    assert cli.main(["serve", "--agent-dir", str(tmp_path)]) == 2
    assert "agent.yaml" in capsys.readouterr().err


def test_enable_otel_to_cloud_enables_metrics_and_semconv_defaults(monkeypatch):
    import google.adk.telemetry.google_cloud as gcp_tel
    import google.adk.telemetry.setup as tel_setup
    from opentelemetry.sdk.resources import Resource

    monkeypatch.delenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", raising=False)
    monkeypatch.delenv("OTEL_SEMCONV_STABILITY_OPT_IN", raising=False)
    monkeypatch.delenv("ADK_EXPERIMENTAL_TELEMETRY_FEATURES", raising=False)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-proj")

    seen_exporters = {}
    seen_setup = {}
    fake_resource = Resource.create({"gcp.project_id": "test-proj"})

    monkeypatch.setattr(gcp_tel, "get_gcp_resource", lambda proj: fake_resource if proj == "test-proj" else None)

    def fake_get_gcp_exporters(**kwargs):
        seen_exporters.update(kwargs)
        return "fake-hooks"

    def fake_maybe_set_otel_providers(**kwargs):
        seen_setup.update(kwargs)

    monkeypatch.setattr(gcp_tel, "get_gcp_exporters", fake_get_gcp_exporters)
    monkeypatch.setattr(tel_setup, "maybe_set_otel_providers", fake_maybe_set_otel_providers)

    serve._enable_otel_to_cloud()

    assert os.environ["OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT"] == "EVENT_ONLY"
    assert os.environ["OTEL_SEMCONV_STABILITY_OPT_IN"] == "gen_ai_latest_experimental"
    assert os.environ["ADK_EXPERIMENTAL_TELEMETRY_FEATURES"] == "token_usage"
    assert seen_exporters == {
        "enable_cloud_tracing": True,
        "enable_cloud_logging": True,
        "enable_cloud_metrics": True,
    }
    assert seen_setup["otel_hooks_to_setup"] == ["fake-hooks"]
    assert seen_setup["otel_resource"] == fake_resource


def test_a2a_server_installs_request_metrics_middleware(a2a_dir, monkeypatch):
    import google.adk.telemetry._agent_engine as ae_tel

    calls = []
    monkeypatch.setattr(serve, "_enable_otel_to_cloud", lambda: calls.append(("enable_otel", True)))
    monkeypatch.setattr(
        ae_tel,
        "maybe_install_request_metrics_middleware",
        lambda app, *, otel_to_cloud: calls.append(("middleware", app.title, otel_to_cloud)),
    )

    config = AgentConfig.load(a2a_dir)
    app = serve.a2a_server(config, otel_to_cloud=True)
    assert ("enable_otel", True) in calls
    assert ("middleware", app.title, True) in calls


def test_a2a_server_warns_when_max_instances_exceeds_one_with_in_memory_task_store(a2a_dir, caplog):
    import logging

    (a2a_dir / "agent.yaml").write_text(textwrap.dedent(A2A_YAML) + "\nresources:\n  max_instances: 2\n")
    config = AgentConfig.load(a2a_dir)
    with caplog.at_level(logging.WARNING, logger="esmeralda.serve"):
        serve.a2a_server(config)
    assert any("InMemoryTaskStore" in rec.message and "max_instances=2" in rec.message for rec in caplog.records)


# ------------------------------------------------------------------------------------------
# catalog caller guard
# ------------------------------------------------------------------------------------------

_GUARD_ALLOWLIST = (
    '{"policy": {"unmapped_caller": "deny", "declared_mismatch": "reject"}, '
    '"callers": [{"principal": "sa-vm@example.iam.gserviceaccount.com", "team": "platform"}]}'
)


def _guarded_app():
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/v1/card")
    def card():
        return {"name": "fake"}

    return app


def test_caller_guard_is_off_without_an_allowlist(monkeypatch):
    monkeypatch.delenv("ESMERALDA_CALLER_ALLOWLIST", raising=False)
    app = _guarded_app()
    assert serve.install_caller_guard(app) is False


def test_caller_guard_is_skipped_on_agent_runtime(monkeypatch, caplog):
    monkeypatch.setenv("ESMERALDA_CALLER_ALLOWLIST", _GUARD_ALLOWLIST)
    monkeypatch.setenv("ESMERALDA_RUNTIME", "agent_engine")
    assert serve.install_caller_guard(_guarded_app()) is False
    assert "does not forward the caller's credential" in caplog.text


def test_caller_guard_rejects_unverified_callers_off_agent_runtime(monkeypatch):
    from starlette.testclient import TestClient

    monkeypatch.setenv("ESMERALDA_CALLER_ALLOWLIST", _GUARD_ALLOWLIST)
    monkeypatch.setenv("ESMERALDA_RUNTIME", "cloud_run")
    app = _guarded_app()
    assert serve.install_caller_guard(app) is True
    assert TestClient(app).get("/v1/card").status_code == 401


def test_a2a_trace_context_middleware_attaches_incoming_traceparent():
    from fastapi import FastAPI
    from opentelemetry import trace
    from starlette.testclient import TestClient

    app = FastAPI()
    app.add_middleware(serve._TraceContextMiddleware)
    seen: list[str] = []

    @app.get("/ping")
    def ping():
        ctx = trace.get_current_span().get_span_context()
        seen.append(format(ctx.trace_id, "032x") if ctx.is_valid else "")
        return {"ok": True}

    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    client = TestClient(app)
    resp = client.get("/ping", headers={"traceparent": f"00-{trace_id}-00f067aa0ba902b7-01"})
    assert resp.status_code == 200
    assert seen == [trace_id]
    # Context is detached after the request finishes.
    assert not trace.get_current_span().get_span_context().is_valid
