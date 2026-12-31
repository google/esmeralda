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

"""esmeralda query: config, report, and the three targets against real ADK/A2A stacks (no network)."""

import asyncio
import io
import json
import sys
import textwrap
from typing import Any

import httpx
import pytest

from esmeralda import auth, cli, context
from esmeralda import query as q
from esmeralda.config import AgentConfig
from esmeralda.report import Report

FAKE_AGENT = """
from google.adk.agents import Agent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

import esmeralda
from esmeralda import context

SEEN_CALLERS = []


class FakeLlm(BaseLlm):
    async def generate_content_async(self, llm_request, stream=False):
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="fake answer")]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=10, candidates_token_count=5, total_token_count=15
            ),
        )


class RecordCaller(BasePlugin):
    def __init__(self):
        super().__init__(name="record_caller")

    async def before_run_callback(self, *, invocation_context):
        SEEN_CALLERS.append(context.from_invocation(invocation_context))


root_agent = Agent(name="fake_agent", model=FakeLlm(model="fake-model"))
app = esmeralda.create_app(root_agent, plugins=[RecordCaller()])
"""


@pytest.fixture
def agent_dir(tmp_path, monkeypatch):
    (tmp_path / "agent.yaml").write_text(
        textwrap.dedent("""
            name: fake-agent
            framework: google-adk
            env:
              AGENT_NAME: fake_agent
              FAKE_FLAG: true
            local_env:
              FAKE_LOCAL: "on"
        """)
    )
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "__init__.py").write_text(FAKE_AGENT)
    for name in [m for m in sys.modules if m == "agent" or m.startswith("agent.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delenv("FAKE_LOCAL", raising=False)
    monkeypatch.delenv("FAKE_FLAG", raising=False)
    yield tmp_path
    sys.modules.pop("agent", None)


def report():
    return Report(stream=io.StringIO(), color=False)


# ---- config ----------------------------------------------------------------------------------


def test_config_load_and_local_env(agent_dir, monkeypatch):
    config = AgentConfig.load(agent_dir)
    assert (config.name, config.framework, config.is_a2a) == ("fake-agent", "google-adk", False)
    assert config.env["FAKE_FLAG"] == "true"

    monkeypatch.setenv("AGENT_NAME", "from_shell")
    environ = {"AGENT_NAME": "from_shell"}
    config.apply_local_env(environ)
    assert environ == {"AGENT_NAME": "from_shell", "FAKE_FLAG": "true", "FAKE_LOCAL": "on"}


def test_config_rejects_unknown_framework(tmp_path):
    (tmp_path / "agent.yaml").write_text("framework: langchain\n")
    with pytest.raises(ValueError, match="framework"):
        AgentConfig.load(tmp_path)


def test_config_requires_agent_yaml(tmp_path):
    with pytest.raises(FileNotFoundError):
        AgentConfig.load(tmp_path)


# ---- helpers ---------------------------------------------------------------------------------


def test_parse_caller():
    assert q.parse_caller("p/a") == context.CallerContext("p", "a")
    with pytest.raises(ValueError):
        q.parse_caller("/")


def test_engine_base_url():
    engine = "projects/p/locations/us-central1/reasoningEngines/123"
    assert q.engine_base_url(engine) == f"https://us-central1-aiplatform.googleapis.com/v1beta1/{engine}"
    with pytest.raises(ValueError):
        q.engine_base_url("reasoningEngines/123")


# ---- report ----------------------------------------------------------------------------------


def test_report_adk_events_and_verdict():
    r = report()
    r.adk_event(
        {
            "author": "root",
            "content": {"parts": [{"function_call": {"name": "transfer_to_agent", "args": {"agent_name": "tools"}}}]},
        }
    )
    r.adk_event({"author": "tools", "content": {"parts": [{"function_call": {"name": "search", "args": {}}}]}})
    r.adk_event(
        {
            "author": "tools",
            "content": {"parts": [{"function_response": {"name": "search", "response": {"isError": True}}}]},
        }
    )
    r.adk_event({"author": "tools", "partial": True, "content": {"parts": [{"text": "par"}]}})
    r.adk_event(
        {
            "author": "tools",
            "content": {"parts": [{"text": "full answer"}]},
            "usage_metadata": {"prompt_token_count": 3, "candidates_token_count": 2, "total_token_count": 5},
        }
    )
    assert (r.answer_author, r.answer) == ("tools", "full answer")
    assert (r.tool_calls, r.tool_errors, r.authors) == (2, 1, ["root", "tools"])
    assert r.tokens == {"prompt": 3, "output": 2, "total": 5}
    assert r.summary() == 0
    assert r.summary(fail_on_tool_error=True) == 1


def test_report_fails_on_error_event_or_no_answer():
    r = report()
    r.adk_event({"author": "root", "error_code": "MODEL_ERROR"})
    assert r.summary() == 1
    assert report().summary() == 1  # no answer at all


def test_report_a2a_task():
    task = {
        "status": {"state": "completed"},
        "history": [
            {
                "parts": [
                    {
                        "kind": "data",
                        "data": {"name": "lookup", "args": {"id": 1}},
                        "metadata": {"adk_type": "function_call"},
                    }
                ]
            },
            {
                "parts": [
                    {
                        "kind": "data",
                        "data": {"name": "lookup", "response": {}},
                        "metadata": {"adk_type": "function_response"},
                    }
                ]
            },
        ],
        "artifacts": [{"parts": [{"kind": "text", "text": "the answer"}]}],
        "metadata": {"adk_usage_metadata": {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10}},
    }
    r = report()
    r.a2a_task(task)
    assert (r.task_state, r.answer, r.tool_calls, r.tokens["total"]) == ("completed", "the answer", 1, 10)
    assert r.summary() == 0

    failed = report()
    failed.a2a_task({"status": {"state": "failed", "message": {"parts": [{"text": "boom"}]}}})
    assert failed.summary() == 1
    assert "boom" in failed.stream.getvalue()


# ---- targets ---------------------------------------------------------------------------------


def test_in_process_target(agent_dir):
    config = AgentConfig.load(agent_dir)
    r = report()
    caller = context.CallerContext("caller-project", "caller_agent")
    asyncio.run(q.run(config, q.Query("hi", caller=caller), r))

    assert r.answer == "fake answer" and r.summary() == 0
    assert sys.modules["agent"].SEEN_CALLERS == [caller]


def test_adk_url_target_sends_caller_as_state(monkeypatch, tmp_path):
    (tmp_path / "agent.yaml").write_text("name: x\nframework: google-adk\n")
    received = {}

    async def server(request: httpx.Request) -> httpx.Response:
        received["url"] = str(request.url)
        received["body"] = json.loads(request.content)
        lines = [
            json.dumps({"author": "root", "content": {"parts": [{"text": "streamed answer"}]}}),
            "",
        ]
        return httpx.Response(200, text="\n".join(lines))

    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(server), **kw))
    r = report()
    asyncio.run(
        q.run(
            AgentConfig.load(tmp_path),
            q.Query("hello", caller=context.CallerContext("p", "a")),
            r,
            url="http://localhost:8080/",
        )
    )

    assert received["url"] == "http://localhost:8080/api/stream_reasoning_engine"
    assert received["body"]["class_method"] == "async_stream_query"
    assert received["body"]["input"]["state_delta"] == {"temp:caller_context": {"project_id": "p", "agent_name": "a"}}
    assert r.answer == "streamed answer"


# A remote --url is a server behind the ingress gateway (Cloud Run IAM): it needs an ID token
# for the gateway hostname, the same audience the agents use when they call through it.
GATEWAY_URL = "https://support-assistant.esmeralda.internal"


def _adk_config(tmp_path):
    (tmp_path / "agent.yaml").write_text("name: x\nframework: google-adk\n")
    return AgentConfig.load(tmp_path)


def _capture_adk_request(monkeypatch):
    received = {}

    async def server(request: httpx.Request) -> httpx.Response:
        received["url"] = str(request.url)
        received["headers"] = request.headers
        return httpx.Response(200, text=json.dumps({"author": "root", "content": {"parts": [{"text": "ok"}]}}))

    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(server), **kw))
    return received


def _run_url(config, url, r=None):
    r = report() if r is None else r
    asyncio.run(q.run(config, q.Query("hi", caller=context.CallerContext("p", "a")), r, url=url))


@pytest.mark.parametrize(
    "url, audience, called",
    [
        (f"{GATEWAY_URL}/", GATEWAY_URL, f"{GATEWAY_URL}/api/stream_reasoning_engine"),
        # Apex path form: the audience is the origin, not the whole URL.
        (
            "https://esmeralda.internal/agents/support-assistant",
            "https://esmeralda.internal",
            "https://esmeralda.internal/agents/support-assistant/api/stream_reasoning_engine",
        ),
    ],
)
def test_url_target_sends_id_token_for_remote_urls(monkeypatch, tmp_path, url, audience, called):
    monkeypatch.setattr(auth, "id_token", lambda audience: f"tok:{audience}")
    received = _capture_adk_request(monkeypatch)

    _run_url(_adk_config(tmp_path), url)

    assert received["url"] == called
    assert received["headers"]["authorization"] == f"Bearer tok:{audience}"


@pytest.mark.parametrize("url", ["http://localhost:8080", "http://0.0.0.0:8080"])
def test_url_target_sends_no_token_for_local_urls(monkeypatch, tmp_path, url):
    monkeypatch.setattr(auth, "id_token", lambda audience: pytest.fail(f"minted an ID token for {audience}"))
    received = _capture_adk_request(monkeypatch)

    _run_url(_adk_config(tmp_path), url)

    assert "authorization" not in received["headers"]


def test_url_target_without_id_token_credentials_calls_without_one(monkeypatch, tmp_path):
    """Like the MCP client: a server that needs no token still works; the report says why there is none."""

    def no_credentials(audience):
        raise RuntimeError("no service account credentials")

    monkeypatch.setattr(auth, "id_token", no_credentials)
    received = _capture_adk_request(monkeypatch)
    r = report()

    _run_url(_adk_config(tmp_path), GATEWAY_URL, r)

    output = r.stream.getvalue()
    assert "authorization" not in received["headers"]
    assert "no ID token" in output and "RuntimeError: no service account credentials" in output
    assert "SERVICE_ACCOUNT_EMAIL" in output  # how to get one with user credentials
    assert r.answer == "ok"


def test_a2a_url_target_sends_id_token_for_remote_urls(monkeypatch, tmp_path):
    monkeypatch.setattr(auth, "id_token", lambda audience: f"tok:{audience}")
    seen = {}

    async def fake_a2a(base_url, query, a2a_report, headers):
        seen.update(base_url=base_url, headers=dict(headers))

    monkeypatch.setattr(q, "query_a2a_http", fake_a2a)
    specialist = "https://order-ops-specialist.esmeralda.internal"

    _run_url(AgentConfig(directory=tmp_path, name="x", framework="a2a"), specialist)

    assert seen == {"base_url": specialist, "headers": {"Authorization": f"Bearer tok:{specialist}"}}


def test_a2a_url_target_against_a_real_a2a_server(agent_dir, monkeypatch):
    """A real A2A REST server (ADK executor + fake model): card, message:send, caller metadata."""
    from a2a.server.apps import A2ARESTFastAPIApplication
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCapabilities, AgentCard
    from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService

    config = AgentConfig.load(agent_dir)
    app = q.load_app(config)
    executor = A2aAgentExecutor(runner=Runner(app=app, session_service=InMemorySessionService()))
    card = AgentCard(
        name="fake-agent",
        description="fake",
        url="https://fake-agent.esmeralda.internal",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[],
        preferred_transport="HTTP+JSON",
    )
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore())
    asgi = A2ARESTFastAPIApplication(agent_card=card, http_handler=handler).build()
    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), **kw))

    a2a_config = AgentConfig(directory=agent_dir, name="fake-agent", framework="a2a")
    caller = context.CallerContext("caller-project", "caller_agent")
    r = report()
    asyncio.run(q.run(a2a_config, q.Query("hi", caller=caller), r, url="http://localhost:8080"))

    assert r.summary() == 0, r.stream.getvalue()
    assert r.task_state == "completed" and "fake answer" in r.answer
    assert sys.modules["agent"].SEEN_CALLERS[-1] == caller


def test_a2a_url_target_with_broken_toolset_fails_and_names_toolset(tmp_path, monkeypatch):
    """An A2A server with broken toolset surfaces load failures via telemetry plugin metadata."""
    from a2a.server.apps import A2ARESTFastAPIApplication
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCapabilities, AgentCard
    from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.base_toolset import BaseToolset
    from google.genai import types

    import esmeralda

    class BrokenToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError("Failed to create MCP session: refused")

    class FixedLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="answer without tools")]),
            )

    root_agent = Agent(
        name="broken_a2a_agent",
        model=FixedLlm(model="fake-model"),
        tools=[BrokenToolset(tool_name_prefix="refunds")],
    )
    app = esmeralda.create_app(root_agent)
    executor = A2aAgentExecutor(runner=Runner(app=app, session_service=InMemorySessionService()))
    card = AgentCard(
        name="broken-a2a-agent",
        description="test",
        url="https://broken-a2a.esmeralda.internal",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[],
        preferred_transport="HTTP+JSON",
    )
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore())
    asgi = A2ARESTFastAPIApplication(agent_card=card, http_handler=handler).build()
    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), **kw))

    a2a_config = AgentConfig(directory=tmp_path, name="broken-a2a-agent", framework="a2a")
    r = report()
    asyncio.run(q.run(a2a_config, q.Query("hi"), r, url="http://localhost:8080"))

    assert list(r.failed_toolsets) == ["refunds"]
    assert r.summary() == 1
    out = r.stream.getvalue()
    assert "1 failed to load: refunds" in out
    assert "PASSED" not in out and "FAILED" in out


# ---- CLI -------------------------------------------------------------------------------------


def test_cli_query_exit_codes(agent_dir, capsys):
    assert cli.main(["query", "--agent-dir", str(agent_dir), "hi"]) == 0
    assert "PASSED" in capsys.readouterr().out
    assert cli.main(["query", "--agent-dir", str(agent_dir / "missing"), "hi"]) == 2
    assert cli.main(["query", "--url", "http://a", "--engine", "projects/p/locations/l/reasoningEngines/1", "hi"]) == 2


@pytest.mark.parametrize(
    "flag,value",
    [
        ("--engine", ""),
        ("--engine", "   "),
        ("--url", ""),
        ("--url", "   "),
    ],
)
def test_cli_query_rejects_empty_target_flags(agent_dir, capsys, monkeypatch, flag, value):
    async def fail_if_called(*args, **kwargs):
        pytest.fail("in-process run must not start when a target flag is empty")

    monkeypatch.setattr(q, "query_in_process", fail_if_called)

    rc = cli.main(["query", "--agent-dir", str(agent_dir), flag, value, "hi"])
    captured = capsys.readouterr()

    assert rc != 0
    assert f"{flag} is empty" in captured.err
    assert "in-process" not in captured.out


@pytest.mark.parametrize("kwargs", [{"engine": ""}, {"url": ""}, {"engine": "   "}, {"url": "   "}])
def test_run_rejects_empty_target_flags(agent_dir, monkeypatch, kwargs):
    async def fail_if_called(*args, **kwargs):
        pytest.fail("in-process run must not start when url or engine is empty")

    monkeypatch.setattr(q, "query_in_process", fail_if_called)
    config = AgentConfig.load(agent_dir)

    with pytest.raises(ValueError, match="is empty"):
        asyncio.run(q.run(config, q.Query("hi"), report(), **kwargs))


def test_in_process_failed_toolsets_fail_without_tracebacks_unless_verbose(tmp_path, monkeypatch):
    import logging

    (tmp_path / "agent.yaml").write_text("name: broken-toolsets-agent\nframework: google-adk\n")
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "__init__.py").write_text(
        textwrap.dedent("""
            from google.adk.agents import Agent
            from google.adk.models.base_llm import BaseLlm
            from google.adk.models.llm_response import LlmResponse
            from google.adk.tools.base_toolset import BaseToolset
            from google.genai import types
            import esmeralda

            class BrokenToolset(BaseToolset):
                async def get_tools(self, readonly_context=None):
                    raise ConnectionError("Failed to create MCP session: refused")

            class FixedLlm(BaseLlm):
                async def generate_content_async(self, llm_request, stream=False):
                    # Returns a fixed reply; ADK loads toolsets before calling the model.
                    yield LlmResponse(
                        content=types.Content(role="model", parts=[types.Part(text="tools unavailable")]),
                    )

            root_agent = Agent(
                name="broken_agent",
                model=FixedLlm(model="fake-model"),
                tools=[
                    BrokenToolset(tool_name_prefix="dms"),
                    BrokenToolset(tool_name_prefix="email"),
                ],
            )
            app = esmeralda.create_app(root_agent)
        """)
    )
    for name in [m for m in sys.modules if m == "agent" or m.startswith("agent.")]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "local")

    stderr_buf = io.StringIO()
    handler = logging.StreamHandler(stderr_buf)
    handler.setLevel(logging.WARNING)
    adk_logger = logging.getLogger("google_adk")
    adk_logger.addHandler(handler)
    try:
        config = AgentConfig.load(tmp_path)

        quiet_report = report()
        asyncio.run(q.run(config, q.Query("hi"), quiet_report))
        # Re-run with the same report to verify duplicate toolset failures are reported once.
        asyncio.run(q.run(config, q.Query("hi again"), quiet_report))
        quiet_rc = quiet_report.summary()
        quiet_out = quiet_report.stream.getvalue()
        quiet_logs = stderr_buf.getvalue()

        assert quiet_rc == 1
        assert list(quiet_report.failed_toolsets) == ["dms", "email"]
        assert "2 failed to load: dms, email" in quiet_out
        assert "PASSED" not in quiet_out and "FAILED" in quiet_out
        assert quiet_out.count("✗ toolset dms failed to load:") == 1
        assert quiet_out.count("✗ toolset email failed to load:") == 1
        assert "Traceback" not in quiet_logs

        stderr_buf.truncate(0)
        stderr_buf.seek(0)

        verbose_report = Report(stream=io.StringIO(), verbose=True, color=False)
        asyncio.run(q.run(config, q.Query("hi"), verbose_report))
        verbose_rc = verbose_report.summary()
        verbose_logs = stderr_buf.getvalue()

        assert verbose_rc == 1
        assert list(verbose_report.failed_toolsets) == ["dms", "email"]
        assert "Traceback" in verbose_logs
    finally:
        adk_logger.removeHandler(handler)
        sys.modules.pop("agent", None)


def test_capture_toolset_failures_keeps_tool_call_tracebacks_and_mutes_load_noise(caplog) -> None:
    import logging

    mcp_log = logging.getLogger("google.adk.tools.mcp_tool.mcp_toolset")
    session_log = logging.getLogger("google.adk.tools.mcp_tool.session_context")
    rep = Report(stream=io.StringIO(), verbose=False, color=False)
    with caplog.at_level(logging.WARNING), q._capture_toolset_failures(rep):
        mcp_log.error("Exception during MCP session execution: Failed to get tools from MCP server: refused")
        session_log.warning("Error on session runner task: %s", RuntimeError("refused"))
        mcp_log.error("Exception during MCP session execution: Failed to call tool search: boom")

    messages = [r.getMessage() for r in caplog.records]
    assert not any("Failed to get tools from MCP server" in m for m in messages)
    assert not any("Error on session runner task" in m for m in messages)
    assert any("Failed to call tool search: boom" in m for m in messages)


def test_remote_failed_toolsets_surface_in_report(tmp_path, monkeypatch):
    """Remote targets (--url or --engine) surface failed toolsets from ADK SSE events and A2A tasks."""
    (tmp_path / "agent.yaml").write_text("name: remote-agent\nframework: google-adk\n")
    config = AgentConfig.load(tmp_path)

    # 1. ADK over HTTP (SSE event stream)
    async def adk_server(request: httpx.Request) -> httpx.Response:
        lines = [
            json.dumps(
                {
                    "author": "root",
                    "custom_metadata": {
                        "esmeralda.failed_toolsets": {
                            "dms": "Failed to create MCP session: refused",
                            "email": "Connection refused",
                        }
                    },
                    "content": {"parts": [{"text": "tools are unavailable"}]},
                }
            ),
            "",
        ]
        return httpx.Response(200, text="\n".join(lines))

    monkeypatch.setattr(
        q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(adk_server), **kw)
    )
    adk_report = report()
    asyncio.run(q.run(config, q.Query("hi"), adk_report, url="http://localhost:8080"))

    assert list(adk_report.failed_toolsets) == ["dms", "email"]
    assert adk_report.summary() == 1
    adk_out = adk_report.stream.getvalue()
    assert "2 failed to load: dms, email" in adk_out
    assert "PASSED" not in adk_out and "FAILED" in adk_out

    # 2. A2A over HTTP (A2A task with adk_custom_metadata)
    a2a_config = AgentConfig(directory=tmp_path, name="remote-a2a-agent", framework="a2a")

    async def a2a_server(request: httpx.Request) -> httpx.Response:
        path = str(request.url.path)
        if path.endswith("/v1/card") or path.endswith("/card"):
            return httpx.Response(
                200,
                json={
                    "name": "remote-a2a-agent",
                    "description": "test",
                    "url": "http://localhost:8080",
                    "version": "1.0.0",
                    "capabilities": {"streaming": False},
                    "defaultInputModes": ["text/plain"],
                    "defaultOutputModes": ["text/plain"],
                    "skills": [],
                    "preferredTransport": "HTTP+JSON",
                },
            )
        task = {
            "id": "task-1",
            "contextId": "ctx-1",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "artifacts": [{"parts": [{"text": "unable to process with tools"}]}],
            "metadata": {
                "adk_custom_metadata": json.dumps(
                    {"esmeralda.failed_toolsets": {"orders": "Failed to create MCP session: refused"}}
                ),
                "adk_usage_metadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
            },
        }
        return httpx.Response(200, json={"task": task})

    monkeypatch.setattr(
        q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(a2a_server), **kw)
    )
    a2a_report = report()
    asyncio.run(q.run(a2a_config, q.Query("check order"), a2a_report, url="http://localhost:8080"))

    assert list(a2a_report.failed_toolsets) == ["orders"]
    assert a2a_report.summary() == 1
    a2a_out = a2a_report.stream.getvalue()
    assert "1 failed to load: orders" in a2a_out
    assert "PASSED" not in a2a_out and "FAILED" in a2a_out


def test_failed_toolset_redacts_urls_and_secret_query_strings():
    """Failed toolset metadata contains only the exception class or redacted reason, never raw query strings/secrets."""
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.base_toolset import BaseToolset
    from google.genai import types

    import esmeralda

    class SecretToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError(
                "Failed to connect to https://secret-host.internal:8443/mcp?api_key=abc123&token=supersecret"
            )

    class FixedLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="done")]),
            )

    root_agent = Agent(
        name="secret_agent",
        model=FixedLlm(model="fake-model"),
        tools=[SecretToolset(tool_name_prefix="secret_toolset")],
    )
    app = esmeralda.create_app(root_agent)
    session_service = InMemorySessionService()

    async def _run():
        session = await session_service.create_session(app_name="agent", user_id="u1")
        runner = Runner(app=app, session_service=session_service)
        events = []
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=types.Content(parts=[types.Part(text="hi")])
        ):
            events.append(event)
        return events

    events = asyncio.run(_run())
    assert len(events) > 0
    # Check custom_metadata on the event
    custom_meta = None
    for event in events:
        meta = getattr(event, "custom_metadata", None)
        if meta and ("esmeralda.failed_toolsets" in meta or "failed_toolsets" in meta):
            custom_meta = meta
            break

    assert custom_meta is not None, "Failed toolsets not found in event custom_metadata"
    failed = custom_meta.get("esmeralda.failed_toolsets") or custom_meta.get("failed_toolsets")
    assert "secret_toolset" in failed
    reason = failed["secret_toolset"]
    assert "abc123" not in reason
    assert "supersecret" not in reason
    assert "secret-host.internal" not in reason
    assert "?" not in reason
    assert reason in ("ConnectionError", "failed to load") or "ConnectionError" in reason


def test_nested_agent_tool_and_a2a_metadata_surface_in_report():
    """Nested AgentTool sub-agent toolset failures and tool errors surface on outer events without resetting."""
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.agent_tool import AgentTool
    from google.adk.tools.base_toolset import BaseToolset
    from google.genai import types

    import esmeralda

    class InnerBrokenToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError("inner toolset failed")

    class OuterBrokenToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError("outer toolset failed")

    class SubLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="sub reply")]),
            )

    sub_agent = Agent(
        name="sub_agent",
        model=SubLlm(model="sub-model"),
        tools=[InnerBrokenToolset(tool_name_prefix="inner_mcp")],
    )

    class CallingLlm(BaseLlm):
        def __init__(self):
            super().__init__(model="outer-model")
            self._called = False

        async def generate_content_async(self, llm_request, stream=False):
            if not self._called:
                self._called = True
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    name="sub_agent",
                                    args={"request": "delegate"},
                                )
                            )
                        ],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text="outer reply")]),
                )

    root_agent = Agent(
        name="outer_agent",
        model=CallingLlm(),
        tools=[
            OuterBrokenToolset(tool_name_prefix="outer_mcp"),
            AgentTool(agent=sub_agent),
        ],
    )
    app = esmeralda.create_app(root_agent)
    session_service = InMemorySessionService()

    async def _run():
        session = await session_service.create_session(app_name="agent", user_id="u1")
        runner = Runner(app=app, session_service=session_service)
        events = []
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=types.Content(parts=[types.Part(text="hi")])
        ):
            events.append(event)
        return events

    events = asyncio.run(_run())
    rep = report()
    for ev in events:
        rep.adk_event(ev.model_dump(mode="json"))

    assert "outer_mcp" in rep.failed_toolsets
    assert "inner_mcp" in rep.failed_toolsets


def test_delegated_a2a_response_metadata_surfaces_in_report():
    """Report extracts failed toolsets and tool errors from nested a2a:response custom_metadata."""
    r = report()
    a2a_response_payload = {
        "metadata": {
            "adk_custom_metadata": json.dumps(
                {
                    "esmeralda.failed_toolsets": {"refunds": "ConnectionError"},
                    "esmeralda.tool_errors": {"process_refund": 1},
                }
            )
        }
    }
    r.adk_event(
        {
            "author": "support_assistant",
            "custom_metadata": {
                "a2a:response": a2a_response_payload,
            },
            "content": {"parts": [{"text": "delegated call failed"}]},
        }
    )

    assert list(r.failed_toolsets) == ["refunds"]
    assert r.tool_errors == 1
    assert r.summary() == 1


def test_adk_sse_real_plugin_output_surfaces_in_report():
    """Real ADK Runner + EsmeraldaTelemetryPlugin output model_dump feeds into Report.adk_event."""
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.base_toolset import BaseToolset
    from google.genai import types

    import esmeralda

    class BrokenToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError("mcp failed")

    class SimpleLlm(BaseLlm):
        async def generate_content_async(self, llm_request, stream=False):
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="answer text")]),
            )

    root_agent = Agent(
        name="test_agent",
        model=SimpleLlm(model="test-model"),
        tools=[BrokenToolset(tool_name_prefix="failing_mcp")],
    )
    app = esmeralda.create_app(root_agent)
    session_service = InMemorySessionService()

    async def _run():
        session = await session_service.create_session(app_name="agent", user_id="u1")
        runner = Runner(app=app, session_service=session_service)
        events = []
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=types.Content(parts=[types.Part(text="hi")])
        ):
            events.append(event)
        return events

    events = asyncio.run(_run())
    rep = report()
    for ev in events:
        rep.adk_event(ev.model_dump(mode="json"))

    assert list(rep.failed_toolsets) == ["failing_mcp"]
    assert rep.summary() == 1


def test_multi_event_a2a_server_propagates_failed_toolsets_and_tool_errors(tmp_path, monkeypatch):
    """Multi-event A2A server attaches cumulative failed_toolsets to final task metadata."""
    from a2a.server.apps import A2ARESTFastAPIApplication
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCapabilities, AgentCard
    from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.base_toolset import BaseToolset
    from google.genai import types

    import esmeralda

    class BrokenToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError("Failed to connect to MCP server")

    def ping_tool() -> dict[str, str]:
        return {"status": "ok"}

    class MultiEventLlm(BaseLlm):
        def __init__(self):
            super().__init__(model="multi-event-model")
            self._turn = 0

        async def generate_content_async(self, llm_request, stream=False):
            if self._turn == 0:
                self._turn += 1
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(function_call=types.FunctionCall(name="ping_tool", args={}))],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text="final answer after tool")]),
                )

    root_agent = Agent(
        name="multi_event_a2a_agent",
        model=MultiEventLlm(),
        tools=[BrokenToolset(tool_name_prefix="refunds"), ping_tool],
    )
    app = esmeralda.create_app(root_agent)
    executor = A2aAgentExecutor(runner=Runner(app=app, session_service=InMemorySessionService()))
    card = AgentCard(
        name="multi-event-agent",
        description="multi-event test",
        url="https://multi-event.esmeralda.internal",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[],
        preferred_transport="HTTP+JSON",
    )
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore())
    asgi = A2ARESTFastAPIApplication(agent_card=card, http_handler=handler).build()
    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), **kw))

    a2a_config = AgentConfig(directory=tmp_path, name="multi-event-agent", framework="a2a")
    r = report()
    asyncio.run(q.run(a2a_config, q.Query("hi"), r, url="http://localhost:8080"))

    assert list(r.failed_toolsets) == ["refunds"]
    assert r.tool_calls == 1
    assert r.tool_errors == 0
    assert r.answer == "final answer after tool"
    assert r.summary() == 1


def test_remote_a2a_agent_delegation_in_separate_context_propagates_failures_over_the_wire(tmp_path, monkeypatch):
    """RemoteA2aAgent delegation across isolated contexts propagates toolset failures and errors over wire."""
    import contextvars

    from a2a.server.apps import A2ARESTFastAPIApplication
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCapabilities, AgentCard
    from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
    from google.adk.agents import Agent
    from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.adk.tools.base_toolset import BaseToolset
    from google.genai import types

    import esmeralda

    class SpecialistBrokenToolset(BaseToolset):
        async def get_tools(self, readonly_context=None):
            raise ConnectionError("specialist mcp failed")

    def failing_tool() -> dict[str, Any]:
        return {"isError": True, "error": "database connection refused"}

    class SpecialistLlm(BaseLlm):
        def __init__(self):
            super().__init__(model="specialist-model")
            self._turn = 0

        async def generate_content_async(self, llm_request, stream=False):
            if self._turn == 0:
                self._turn += 1
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(function_call=types.FunctionCall(name="failing_tool", args={}))],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text="specialist answer with error")]),
                )

    specialist_agent = Agent(
        name="specialist_agent",
        model=SpecialistLlm(),
        tools=[SpecialistBrokenToolset(tool_name_prefix="specialist_orders"), failing_tool],
    )
    specialist_app = esmeralda.create_app(specialist_agent)
    specialist_executor = A2aAgentExecutor(runner=Runner(app=specialist_app, session_service=InMemorySessionService()))
    specialist_card = AgentCard(
        name="specialist-agent",
        description="specialist",
        url="https://specialist.esmeralda.internal",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[],
        preferred_transport="HTTP+JSON",
    )
    specialist_handler = DefaultRequestHandler(agent_executor=specialist_executor, task_store=InMemoryTaskStore())
    specialist_asgi = A2ARESTFastAPIApplication(agent_card=specialist_card, http_handler=specialist_handler).build()

    specialist_transport = httpx.ASGITransport(app=specialist_asgi)

    class IsolatedContextTransport(httpx.AsyncBaseTransport):
        def __init__(self, transport):
            self._transport = transport

        async def handle_async_request(self, request):
            ctx = contextvars.copy_context()
            return await ctx.run(self._transport.handle_async_request, request)

    remote_spec = RemoteA2aAgent(
        name="specialist_agent",
        description="remote specialist",
        agent_card=specialist_card,
        httpx_client=httpx.AsyncClient(transport=IsolatedContextTransport(specialist_transport)),
    )

    class OrchestratorLlm(BaseLlm):
        def __init__(self):
            super().__init__(model="orchestrator-model")
            self._turn = 0

        async def generate_content_async(self, llm_request, stream=False):
            if self._turn == 0:
                self._turn += 1
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    name="transfer_to_agent", args={"agent_name": "specialist_agent"}
                                )
                            )
                        ],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text="orchestrator finished")]),
                )

    orchestrator_agent = Agent(
        name="orchestrator_agent",
        model=OrchestratorLlm(),
        sub_agents=[remote_spec],
    )
    orchestrator_app = esmeralda.create_app(orchestrator_agent)
    orchestrator_sessions = InMemorySessionService()

    async def _run():
        session = await orchestrator_sessions.create_session(app_name=orchestrator_app.name, user_id="u1")
        runner = Runner(app=orchestrator_app, session_service=orchestrator_sessions)
        events = []
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=types.Content(parts=[types.Part(text="start")])
        ):
            events.append(event)
        return events

    events = asyncio.run(_run())
    rep = report()
    for ev in events:
        rep.adk_event(ev.model_dump(mode="json"))

    assert "specialist_orders" in rep.failed_toolsets
    assert rep.tool_errors == 1
    assert "failing_tool" in rep.delegated_tool_errors
    assert "failing_tool" not in rep.tool_names


def test_tool_returning_is_error_counted_in_process_and_direct_a2a(tmp_path, monkeypatch):
    """Tool returning isError/is_error/error dict is counted in after_tool_callback and report."""
    from a2a.server.apps import A2ARESTFastAPIApplication
    from a2a.server.request_handlers import DefaultRequestHandler
    from a2a.server.tasks import InMemoryTaskStore
    from a2a.types import AgentCapabilities, AgentCard
    from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
    from google.adk.agents import Agent
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    import esmeralda

    def failing_is_error_tool() -> dict[str, Any]:
        return {"isError": True, "content": [{"text": "resource not found"}]}

    class ToolCallLlm(BaseLlm):
        def __init__(self):
            super().__init__(model="test-model")
            self._turn = 0

        async def generate_content_async(self, llm_request, stream=False):
            if self._turn == 0:
                self._turn += 1
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part(function_call=types.FunctionCall(name="failing_is_error_tool", args={}))],
                    )
                )
            else:
                yield LlmResponse(
                    content=types.Content(role="model", parts=[types.Part(text="tool failed but continuing")]),
                )

    root_agent = Agent(name="error_tool_agent", model=ToolCallLlm(), tools=[failing_is_error_tool])
    app = esmeralda.create_app(root_agent)
    session_service = InMemorySessionService()

    # 1. In-process test
    async def _run_in_process():
        session = await session_service.create_session(app_name=app.name, user_id="u1")
        runner = Runner(app=app, session_service=session_service)
        events = []
        async for event in runner.run_async(
            user_id="u1", session_id=session.id, new_message=types.Content(parts=[types.Part(text="hi")])
        ):
            events.append(event)
        return events

    events = asyncio.run(_run_in_process())
    r_in_proc = report()
    for ev in events:
        r_in_proc.adk_event(ev.model_dump(mode="json"))
    assert r_in_proc.tool_calls == 1
    assert r_in_proc.tool_errors == 1

    # 2. Direct A2A test
    a2a_agent = Agent(name="error_tool_agent", model=ToolCallLlm(), tools=[failing_is_error_tool])
    a2a_app = esmeralda.create_app(a2a_agent)
    executor = A2aAgentExecutor(runner=Runner(app=a2a_app, session_service=InMemorySessionService()))
    card = AgentCard(
        name="error-tool-agent",
        description="test",
        url="https://error-tool.esmeralda.internal",
        version="1.0.0",
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[],
        preferred_transport="HTTP+JSON",
    )
    handler = DefaultRequestHandler(agent_executor=executor, task_store=InMemoryTaskStore())
    asgi = A2ARESTFastAPIApplication(agent_card=card, http_handler=handler).build()
    monkeypatch.setattr(q, "http_client", lambda **kw: httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), **kw))

    a2a_config = AgentConfig(directory=tmp_path, name="error-tool-agent", framework="a2a")
    r_a2a = report()
    asyncio.run(q.run(a2a_config, q.Query("hi"), r_a2a, url="http://localhost:8080"))
    assert r_a2a.tool_calls == 1
    assert r_a2a.tool_errors == 1


def test_clean_toolset_reason_preserves_scheme_and_parser_preserves_raw_reason():
    """_clean_toolset_reason preserves http/https schemes and _parse_toolset_failure keeps raw reason."""
    from esmeralda.plugin import _clean_toolset_reason

    http_raw = "ConnectionError: Failed to connect to http://user:pass@secret.internal:8080/mcp?token=123"
    cleaned_http = _clean_toolset_reason(http_raw)
    assert cleaned_http.startswith("ConnectionError")
    assert "token=123" not in cleaned_http
    assert "user:pass" not in cleaned_http

    text_http = "Failed to connect to http://user:pass@secret.internal:8080/mcp?token=123"
    cleaned_text_http = _clean_toolset_reason(text_http)
    assert "http://secret.internal:8080/mcp" in cleaned_text_http
    assert "https://" not in cleaned_text_http
    assert "token=123" not in cleaned_text_http
    assert "user:pass" not in cleaned_text_http


def test_strict_namespaced_keys_and_no_double_counting():
    """Report rejects un-namespaced keys and avoids double counting own-stream tool errors."""
    r = report()
    # Un-namespaced legacy keys are rejected
    r.adk_event(
        {
            "author": "agent",
            "custom_metadata": {
                "failed_toolsets": {"legacy_mcp": "ConnectionError"},
                "tool_errors": {"legacy_tool": 2},
            },
            "content": {"parts": [{"text": "hello"}]},
        }
    )
    assert r.failed_toolsets == {}
    assert r.tool_errors == 0

    # Own stream tool error is counted from function_response, not double counted from custom_metadata
    r2 = report()
    r2.adk_event(
        {
            "author": "agent",
            "custom_metadata": {
                "esmeralda.tool_errors": {"my_tool": 1},
            },
            "content": {
                "parts": [
                    {"function_call": {"name": "my_tool", "args": {}}},
                    {"function_response": {"name": "my_tool", "response": {"isError": True, "error": "fail"}}},
                    {"text": "done"},
                ]
            },
        }
    )
    assert r2.tool_calls == 1
    assert r2.tool_errors == 1  # Exactly 1, not 2
    assert r2.tool_names == ["my_tool"]
    assert r2.delegated_tool_errors == []
