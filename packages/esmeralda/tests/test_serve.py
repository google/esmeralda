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
    instrument_calls = []
    fake_resource = Resource.create({"gcp.project_id": "test-proj"})

    monkeypatch.setattr(gcp_tel, "get_gcp_resource", lambda proj: fake_resource if proj == "test-proj" else None)

    def fake_get_gcp_exporters(**kwargs):
        seen_exporters.update(kwargs)
        return "fake-hooks"

    def fake_maybe_set_otel_providers(**kwargs):
        seen_setup.update(kwargs)

    monkeypatch.setattr(gcp_tel, "get_gcp_exporters", fake_get_gcp_exporters)
    monkeypatch.setattr(tel_setup, "maybe_set_otel_providers", fake_maybe_set_otel_providers)
    monkeypatch.setattr(serve, "_setup_otel_instrumentation", lambda: instrument_calls.append(True))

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
    assert instrument_calls == [True]


def test_setup_otel_instrumentation_enables_genai_and_agent_runtime_clients(monkeypatch):
    import opentelemetry.instrumentation.google_genai as genai_mod
    import opentelemetry.instrumentation.grpc as grpc_mod
    import opentelemetry.instrumentation.httpx as httpx_mod

    instrumented: list[str] = []

    def make_fake(name: str, *, already: bool = False):
        class _FakeInstrumentor:
            is_instrumented_by_opentelemetry = already

            def instrument(self):
                instrumented.append(name)

        return _FakeInstrumentor

    monkeypatch.setattr(genai_mod, "GoogleGenAiSdkInstrumentor", make_fake("genai"))
    monkeypatch.setattr(httpx_mod, "HTTPXClientInstrumentor", make_fake("httpx"))
    monkeypatch.setattr(grpc_mod, "GrpcInstrumentorClient", make_fake("grpc"))

    # Off Agent Runtime: only GenAI SDK instrumentation is enabled.
    monkeypatch.delenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", raising=False)
    serve._setup_otel_instrumentation()
    assert instrumented == ["genai"]

    # On Agent Runtime: GenAI SDK, httpx, and gRPC client instrumentation are enabled.
    instrumented.clear()
    monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", "engine-123")
    serve._setup_otel_instrumentation()
    assert instrumented == ["genai", "httpx", "grpc"]

    # Idempotent: already-instrumented libraries are not re-instrumented.
    instrumented.clear()
    monkeypatch.setattr(genai_mod, "GoogleGenAiSdkInstrumentor", make_fake("genai", already=True))
    monkeypatch.setattr(httpx_mod, "HTTPXClientInstrumentor", make_fake("httpx", already=True))
    monkeypatch.setattr(grpc_mod, "GrpcInstrumentorClient", make_fake("grpc", already=True))
    serve._setup_otel_instrumentation()
    assert instrumented == []


def test_a2a_server_warns_on_unused_adk_telemetry_env_vars(a2a_dir, caplog):
    import logging

    (a2a_dir / "agent.yaml").write_text(
        textwrap.dedent(A2A_YAML).replace(
            "  AGENT_NAME: fake_agent",
            "  AGENT_NAME: fake_agent\n"
            "  GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY: true\n"
            "  USE_CUSTOM_TELEMETRY: false",
        )
    )
    config = AgentConfig.load(a2a_dir)
    with caplog.at_level(logging.WARNING, logger="esmeralda.serve"):
        serve.a2a_server(config)
    assert any(
        "GOOGLE_CLOUD_AGENT_ENGINE_ENABLE_TELEMETRY" in rec.message and "USE_CUSTOM_TELEMETRY" in rec.message
        for rec in caplog.records
    )


def _in_memory_tracer_provider():
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)
    exporter = InMemorySpanExporter()
    processor = SimpleSpanProcessor(exporter)
    provider.add_span_processor(processor)
    return provider, exporter, processor


def _remove_span_processor(provider, processor) -> None:
    multi = getattr(provider, "_active_span_processor", None)
    if multi is not None and hasattr(multi, "_span_processors"):
        with multi._lock:
            multi._span_processors = tuple(p for p in multi._span_processors if p is not processor)


def _send_a2a_message(asgi, *, headers: dict[str, str], metadata: dict | None = None):
    payload = {
        "message": {
            "messageId": "msg-1",
            "role": "ROLE_USER",
            "content": [{"text": "hello"}],
        },
        "configuration": {"blocking": True},
        "metadata": metadata or {},
    }

    async def _post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi)) as client:
            return await client.post(
                "http://localhost:8080/api/a2a/v1/message:send",
                json=payload,
                headers=headers,
            )

    return asyncio.run(_post())


def _assert_a2a_completed(response: httpx.Response) -> None:
    assert response.status_code == 200, response.text
    body = response.json()
    task = body.get("task", body)
    state = (task.get("status") or {}).get("state", "")
    assert "COMPLETED" in str(state).upper(), body


def test_a2a_server_records_message_send_spans_with_agent_engine_traceparent_and_span_link(a2a_dir, monkeypatch):
    provider, exporter, processor = _in_memory_tracer_provider()
    try:
        monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", "engine-42")
        monkeypatch.setenv("USE_IN_MEMORY_SESSIONS", "1")
        asgi = serve.a2a_server(AgentConfig.load(a2a_dir))

        platform_trace_id = "00000000000000001111111111111111"
        platform_span_id = "2222222222222222"
        platform_tp = f"00-{platform_trace_id}-{platform_span_id}-00"  # unsampled platform header

        ae_trace_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        ae_span_id = "bbbbbbbbbbbbbbbb"
        ae_tp = f"00-{ae_trace_id}-{ae_span_id}-01"  # sampled Agent Engine traceparent

        orch_trace_id = "cccccccccccccccccccccccccccccccc"
        orch_span_id = "dddddddddddddddd"
        orch_tp = f"00-{orch_trace_id}-{orch_span_id}-01"

        response = _send_a2a_message(
            asgi,
            headers={
                "traceparent": platform_tp,
                "Google-Agent-Engine-Traceparent": ae_tp,
            },
            metadata={
                "caller_context": {"project_id": "cx-proj", "agent_name": "support_assistant"},
                "traceparent": orch_tp,
                "tracestate": "esmeralda=orch",
            },
        )
        _assert_a2a_completed(response)

        spans = exporter.get_finished_spans()
        names = [s.name for s in spans]
        assert "POST /api/a2a/v1/message:send" in names, names
        assert any(name == "invocation" or name.startswith("invoke_agent") for name in names), names

        # Every recorded span belongs to Google-Agent-Engine-Traceparent, not the unsampled platform traceparent.
        assert all(format(s.context.trace_id, "032x") == ae_trace_id for s in spans), [
            (s.name, format(s.context.trace_id, "032x")) for s in spans
        ]

        # Top server span carries supportID from TopSpanProcessor and parents from ae_span_id.
        server_span = next(s for s in spans if s.name == "POST /api/a2a/v1/message:send")
        assert server_span.parent is not None
        assert format(server_span.parent.span_id, "016x") == ae_span_id
        assert server_span.attributes.get("supportID") == platform_tp
        assert server_span.attributes.get("http.response.status_code") == 200

        # Only the top span gets supportID; ADK spans carry caller.* from BaggageSpanProcessor.
        non_server = [s for s in spans if s is not server_span]
        assert all("supportID" not in s.attributes for s in non_server)
        assert any(
            s.attributes.get("caller.project_id") == "cx-proj"
            and s.attributes.get("caller.agent_name") == "support_assistant"
            for s in non_server
        )

        # Because Agent Runtime re-rooted the trace (ae_trace_id != orch_trace_id), a span link connects back.
        linked = [
            (s.name, format(link.context.trace_id, "032x"), format(link.context.span_id, "016x"))
            for s in spans
            for link in s.links
        ]
        assert any(tid == orch_trace_id and sid == orch_span_id for _, tid, sid in linked), linked
    finally:
        exporter.clear()
        _remove_span_processor(provider, processor)


def test_a2a_server_records_spans_on_agent_runtime_with_only_unsampled_traceparent(a2a_dir, monkeypatch):
    provider, exporter, processor = _in_memory_tracer_provider()
    try:
        monkeypatch.setenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", "engine-42")
        monkeypatch.setenv("USE_IN_MEMORY_SESSIONS", "1")
        asgi = serve.a2a_server(AgentConfig.load(a2a_dir))

        platform_trace_id = "00000000000000003333333333333333"
        platform_tp = f"00-{platform_trace_id}-4444444444444444-00"

        response = _send_a2a_message(asgi, headers={"traceparent": platform_tp})
        _assert_a2a_completed(response)

        spans = exporter.get_finished_spans()
        names = [s.name for s in spans]
        assert "POST /api/a2a/v1/message:send" in names, names
        assert any(name == "invocation" or name.startswith("invoke_agent") for name in names), names
        server_span = next(s for s in spans if s.name == "POST /api/a2a/v1/message:send")
        assert format(server_span.context.trace_id, "032x") != platform_trace_id
        assert server_span.attributes.get("supportID") == platform_tp
    finally:
        exporter.clear()
        _remove_span_processor(provider, processor)


def test_a2a_server_no_redundant_span_link_when_trace_id_matches(a2a_dir, monkeypatch):
    provider, exporter, processor = _in_memory_tracer_provider()
    try:
        monkeypatch.delenv("GOOGLE_CLOUD_AGENT_ENGINE_ID", raising=False)
        asgi = serve.a2a_server(AgentConfig.load(a2a_dir))

        shared_trace_id = "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        http_tp = f"00-{shared_trace_id}-1234567890abcdef-01"
        meta_tp = f"00-{shared_trace_id}-fedcba0987654321-01"

        response = _send_a2a_message(
            asgi,
            headers={"traceparent": http_tp},
            metadata={"traceparent": meta_tp},
        )
        _assert_a2a_completed(response)

        spans = exporter.get_finished_spans()
        assert spans and all(format(s.context.trace_id, "032x") == shared_trace_id for s in spans)
        assert not [link for s in spans for link in s.links]
    finally:
        exporter.clear()
        _remove_span_processor(provider, processor)


def test_a2a_server_force_flushes_tracer_and_logger_providers_off_event_loop(a2a_dir, monkeypatch, caplog):
    import logging
    import threading

    from opentelemetry import _logs
    from opentelemetry.sdk._logs import LoggerProvider

    provider, exporter, processor = _in_memory_tracer_provider()
    logger_provider = LoggerProvider()
    monkeypatch.setattr(_logs, "get_logger_provider", lambda: logger_provider)

    loop_thread_id: list[int] = []
    tracer_flush_calls: list[tuple[int, bool]] = []
    logger_flush_calls: list[int] = []
    real_tracer_flush = provider.force_flush

    def spy_tracer_flush(*args, **kwargs):
        # The HTTP server span must already be ended before force_flush drains the batch queue.
        server_ended = any(s.name == "POST /api/a2a/v1/message:send" for s in exporter.get_finished_spans())
        tracer_flush_calls.append((threading.get_ident(), server_ended))
        return real_tracer_flush(*args, **kwargs)

    def spy_logger_flush(*args, **kwargs):
        logger_flush_calls.append(threading.get_ident())
        return True

    monkeypatch.setattr(provider, "force_flush", spy_tracer_flush)
    monkeypatch.setattr(logger_provider, "force_flush", spy_logger_flush)

    try:
        asgi = serve.a2a_server(AgentConfig.load(a2a_dir))

        async def _run_on_loop():
            loop_thread_id.append(threading.get_ident())
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi)) as client:
                return await client.post(
                    "http://localhost:8080/api/a2a/v1/message:send",
                    json={
                        "message": {"messageId": "m-flush", "role": "ROLE_USER", "content": [{"text": "hi"}]},
                        "configuration": {"blocking": True},
                    },
                )

        resp = asyncio.run(_run_on_loop())
        assert resp.status_code == 200
        assert len(tracer_flush_calls) == 1
        assert len(logger_flush_calls) == 1
        assert tracer_flush_calls[0][0] != loop_thread_id[0], "tracer force_flush must run off the event loop"
        assert logger_flush_calls[0] != loop_thread_id[0], "logger force_flush must run off the event loop"
        assert tracer_flush_calls[0][1] is True, "server span must end before force_flush runs"

        # A failing flush must never break the A2A response.
        def failing_flush(*args, **kwargs):
            raise RuntimeError("transient telemetry network error")

        monkeypatch.setattr(provider, "force_flush", failing_flush)
        with caplog.at_level(logging.WARNING, logger="esmeralda.serve"):
            resp_err = asyncio.run(_run_on_loop())
        assert resp_err.status_code == 200
        assert any("force_flush failed" in rec.message for rec in caplog.records)
    finally:
        exporter.clear()
        _remove_span_processor(provider, processor)
        logger_provider.shutdown()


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
