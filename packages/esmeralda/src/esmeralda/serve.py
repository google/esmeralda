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

"""Serve an agent: the same server locally and in the container.

* ``google-adk`` agents: the ADK API server for the agent directory, with the Agent Runtime
  endpoints (``--gemini_enterprise_app_name agent``), or the ADK dev UI with ``web=True``.
* ``a2a`` agents: an A2A REST server for the package's ``app``, built from the ``agent_card`` in
  ``agent.yaml``, mounted at ``/``, ``/a2a`` and ``/api/a2a`` (gateway path compatibility).

Follow-up conversation context across A2A requests sharing a ``context_id`` is persisted in the ADK
session service (``VertexAiSessionService`` on Agent Runtime). Agent-specific A2A task storage comes
from an optional ``a2a_task_store_builder`` callable exported by the agent package. Without it, A2A
task state uses ``InMemoryTaskStore``, which requires a single worker process and
``resources.max_instances: 1`` in ``agent.yaml``.
"""

from __future__ import annotations

import asyncio
import atexit
import inspect
import logging
import os
import re
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from esmeralda.config import A2A_UNUSED_TELEMETRY_ENV_VARS, AgentConfig

logger = logging.getLogger(__name__)

APP_NAME = "agent"
A2A_MOUNTS = ("/a2a", "/api/a2a", "/")
_TASK_ID_PATH_RE = re.compile(r"(/v1/tasks/)[^/:]+")
_OTEL_FLUSH_TIMEOUT_MS = 5000
_OTEL_FLUSH_MAX_WORKERS = 4
_instrumentation_lock = threading.Lock()
_top_span_processor_lock = threading.Lock()
_flush_executor_lock = threading.Lock()
_flush_executor: ThreadPoolExecutor | None = None


def default_port() -> int:
    return int(os.environ.get("PORT", "8080"))


# ------------------------------------------------------------------------------------------
# ADK
# ------------------------------------------------------------------------------------------


def adk_command(
    config: AgentConfig, *, host: str, port: int, web: bool = False, otel_to_cloud: bool = False
) -> list[str]:
    """The ``adk`` command line that serves the agent directory."""
    command = ["adk", "web" if web else "api_server", str(config.directory), "--host", host, "--port", str(port)]
    command.append("--no-reload")
    if not web:
        command += ["--gemini_enterprise_app_name", APP_NAME]
    if otel_to_cloud:
        command.append("--otel_to_cloud")
    return command


# ------------------------------------------------------------------------------------------
# A2A
# ------------------------------------------------------------------------------------------


def agent_card(config: AgentConfig) -> Any:
    """The A2A agent card from ``agent.yaml`` ``agent_card``; ``A2A_AGENT_URL`` overrides its url."""
    from a2a.types import AgentCapabilities, AgentCard, AgentSkill, TransportProtocol

    data = config.agent_card
    capabilities = data.get("capabilities") or {}
    return AgentCard(
        name=data.get("name") or config.name,
        description=data.get("description") or config.name,
        version=str(data.get("version") or "1.0.0"),
        url=os.environ.get("A2A_AGENT_URL") or data.get("url") or f"https://{config.name}.esmeralda.internal",
        preferred_transport=data.get("preferred_transport") or TransportProtocol.http_json,
        capabilities=AgentCapabilities(**capabilities) if isinstance(capabilities, dict) else capabilities,
        default_input_modes=data.get("default_input_modes") or ["text/plain"],
        default_output_modes=data.get("default_output_modes") or ["application/json"],
        supports_authenticated_extended_card=data.get("supports_authenticated_extended_card", True),
        skills=[AgentSkill(**skill) for skill in data.get("skills") or []],
    )


def session_service() -> Any:
    """Vertex AI managed sessions on Agent Runtime; in memory locally or with USE_IN_MEMORY_SESSIONS=1."""
    from google.adk.sessions import InMemorySessionService, VertexAiSessionService

    engine_id = os.environ.get("GOOGLE_CLOUD_AGENT_ENGINE_ID")
    if os.environ.get("USE_IN_MEMORY_SESSIONS", "0") == "1" or not engine_id:
        logger.info("A2A sessions: in memory")
        return InMemorySessionService()
    logger.info("A2A sessions: Vertex AI managed sessions (engine %s)", engine_id)
    return VertexAiSessionService(
        project=os.environ.get("GOOGLE_CLOUD_PROJECT"),
        location=os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1"),
        agent_engine_id=engine_id,
    )


class _ExecutorBuilder:
    """Builds the ADK A2A executor for the app (called by the A2A template's set_up)."""

    def __init__(self, app: Any):
        self.app = app

    def __call__(self) -> Any:
        from google.adk.a2a.executor.a2a_agent_executor import A2aAgentExecutor
        from google.adk.a2a.executor.config import A2aAgentExecutorConfig
        from google.adk.runners import Runner

        from esmeralda import a2a

        runner = Runner(
            agent=self.app.root_agent,
            app_name=APP_NAME,
            session_service=session_service(),
            plugins=list(self.app.plugins),
        )
        # The request converter keeps the user's token out of the persisted event metadata.
        config = A2aAgentExecutorConfig(request_converter=a2a.request_converter)
        return A2aAgentExecutor(runner=runner, use_legacy=False, config=config)


def _setup_otel_instrumentation() -> None:
    """Enables GenAI SDK instrumentation, plus httpx and gRPC client instrumentation on Agent Runtime.

    Mirrors what ``adk api_server --otel_to_cloud`` enables for ADK agents without importing ADK's
    private CLI helper.
    """
    with _instrumentation_lock:
        try:
            from opentelemetry.instrumentation.google_genai import GoogleGenAiSdkInstrumentor

            genai_inst = GoogleGenAiSdkInstrumentor()
            if not genai_inst.is_instrumented_by_opentelemetry:
                genai_inst.instrument()
        except (ImportError, AttributeError):
            logger.warning("Unable to enable GoogleGenAiSdkInstrumentor; GenAI SDK spans will not be emitted.")

        if os.getenv("GOOGLE_CLOUD_AGENT_ENGINE_ID"):
            try:
                from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

                httpx_inst = HTTPXClientInstrumentor()
                if not httpx_inst.is_instrumented_by_opentelemetry:
                    httpx_inst.instrument()
            except (ImportError, AttributeError):
                logger.warning(
                    "Unable to enable HTTPXClientInstrumentor; outbound httpx calls will not be auto-instrumented."
                )
            try:
                from opentelemetry.instrumentation.grpc import GrpcInstrumentorClient

                grpc_inst = GrpcInstrumentorClient()
                if not grpc_inst.is_instrumented_by_opentelemetry:
                    grpc_inst.instrument()
            except (ImportError, AttributeError):
                logger.warning(
                    "Unable to enable GrpcInstrumentorClient; outbound gRPC calls will not be auto-instrumented."
                )


def _register_top_span_processor() -> None:
    """Registers ADK's ``TopSpanProcessor`` on the global SDK tracer provider (once per provider)."""
    from google.adk.telemetry._agent_engine import TopSpanProcessor
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        return
    with _top_span_processor_lock:
        if getattr(provider, "_esmeralda_top_span_processor", False):
            return
        provider.add_span_processor(TopSpanProcessor())
        setattr(provider, "_esmeralda_top_span_processor", True)


def _get_flush_executor() -> ThreadPoolExecutor:
    """Bounded worker pool dedicated to per-request OTel flushes (keeps asyncio's default pool free)."""
    global _flush_executor
    if _flush_executor is None:
        with _flush_executor_lock:
            if _flush_executor is None:
                executor = ThreadPoolExecutor(
                    max_workers=_OTEL_FLUSH_MAX_WORKERS,
                    thread_name_prefix="esmeralda-otel-flush",
                )
                atexit.register(executor.shutdown, wait=False)
                _flush_executor = executor
    return _flush_executor


async def _force_flush_otel(*, timeout_millis: int = _OTEL_FLUSH_TIMEOUT_MS) -> None:
    """Force-flushes the global OTel tracer and logger providers off the event loop.

    Matches ``AdkApp._force_flush_otel`` on Vertex AI Agent Runtime, where CPU is throttled as
    soon as a request ends and background batch processors would otherwise lose buffered spans or
    logs before export. Runs on a dedicated bounded executor so flushes never starve asyncio's
    default thread pool on 1-vCPU containers, is bounded by ``timeout_millis``, and never raises
    into request handling.
    """
    from opentelemetry import _logs, trace
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk.trace import TracerProvider

    loop = asyncio.get_running_loop()
    coros = []
    tracer_provider = trace.get_tracer_provider()
    if isinstance(tracer_provider, TracerProvider):
        coros.append(loop.run_in_executor(_get_flush_executor(), tracer_provider.force_flush, timeout_millis))

    logger_provider = _logs.get_logger_provider()
    if isinstance(logger_provider, LoggerProvider):
        coros.append(loop.run_in_executor(_get_flush_executor(), logger_provider.force_flush, timeout_millis))

    if not coros:
        return

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*coros, return_exceptions=True),
            timeout=timeout_millis / 1000.0,
        )
    except TimeoutError:
        logger.warning("OpenTelemetry per-request force_flush timed out after %dms", timeout_millis)
        return
    for result in results:
        if isinstance(result, Exception):
            logger.warning("OpenTelemetry per-request force_flush failed: %s", result)


def _detach_otel_context(token: object | None) -> None:
    """Detaches an OpenTelemetry context token without failing on cross-task closes."""
    if token is None:
        return
    from opentelemetry import context as otel_context

    try:
        otel_context.detach(token)
    except ValueError as exc:
        logger.debug("OTel context detach skipped after a context switch: %s", exc)


def _enable_otel_to_cloud() -> None:
    """The A2A equivalent of adk api_server --otel_to_cloud: Cloud Trace, Logging, and Monitoring exporters."""
    from google.adk.telemetry.google_cloud import get_gcp_exporters, get_gcp_resource
    from google.adk.telemetry.setup import maybe_set_otel_providers

    os.environ.setdefault("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "EVENT_ONLY")
    os.environ.setdefault("OTEL_SEMCONV_STABILITY_OPT_IN", "gen_ai_latest_experimental")
    os.environ.setdefault("ADK_EXPERIMENTAL_TELEMETRY_FEATURES", "token_usage")

    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT")
    hooks = get_gcp_exporters(
        enable_cloud_tracing=True,
        enable_cloud_logging=True,
        enable_cloud_metrics=True,
    )
    maybe_set_otel_providers(
        otel_hooks_to_setup=[hooks],
        otel_resource=get_gcp_resource(project_id),
    )
    _setup_otel_instrumentation()
    logger.info("OpenTelemetry Cloud Trace, Cloud Logging, and Cloud Monitoring exporters enabled.")


def _fastapi_telemetry_disabled_kwargs(fastapi_cls: Any) -> dict[str, Any]:
    """Disables FastAPI's built-in trace span when supported so ``_A2AFastAPI`` owns server tracing."""
    if "telemetry" in inspect.signature(fastapi_cls.__init__).parameters:
        return {"telemetry": {"tracing": False}}
    return {}


def _build_a2a_fastapi_app(title: str) -> Any:
    """Builds the outer FastAPI app with Agent Runtime trace context propagation and per-request flush.

    FastAPI's built-in OTel middleware extracts only plain ``traceparent`` before user middleware
    runs; on Agent Runtime ``POST /api/a2a/v1/message:send`` arrives with an unsampled platform
    ``traceparent`` (``00``) alongside ``Google-Agent-Engine-Traceparent``, which would drop the
    server span. Disabling FastAPI's built-in trace span and opening the HTTP server span here from
    ADK's ``get_propagated_context`` ensures the server span (with ``supportID`` from
    ``TopSpanProcessor``) and every ADK/GenAI child span are recorded together, then flushes traces
    and logs off the event loop before the final ASGI response frame completes.
    """
    from fastapi import FastAPI
    from google.adk.telemetry._agent_engine import get_propagated_context
    from opentelemetry import context as otel_context
    from opentelemetry import trace
    from opentelemetry.trace import SpanKind, StatusCode
    from starlette.requests import Request

    class _A2AFastAPI(FastAPI):
        async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
            if scope.get("type") != "http":
                await super().__call__(scope, receive, send)
                return

            # Start each incoming HTTP request from a clean root context (never inheriting an
            # in-process caller span such as httpx.ASGITransport in tests). Strictly synchronous
            # (no await) so clean_token always detaches in the same context.
            clean_token = otel_context.attach(otel_context.Context())
            try:
                ctx = get_propagated_context(Request(scope))
            finally:
                _detach_otel_context(clean_token)

            method = str(scope.get("method") or "HTTP")
            path = str(scope.get("path") or "")
            route_path = _TASK_ID_PATH_RE.sub(r"\1{id}", path)
            tracer = trace.get_tracer("esmeralda.serve")
            token = otel_context.attach(ctx)
            span: Any = None
            status_code: int | None = None
            has_trailers = False
            span_ended = False
            flushed = False

            def finish_span(error: BaseException | None = None) -> None:
                nonlocal span_ended
                if span_ended or span is None:
                    return
                span_ended = True
                if status_code is not None:
                    span.set_attribute("http.response.status_code", status_code)
                if error is not None:
                    span.record_exception(error)
                    span.set_status(StatusCode.ERROR, str(error))
                elif status_code is not None and status_code >= 500:
                    span.set_status(StatusCode.ERROR)
                span.end()

            async def flush_once() -> None:
                nonlocal flushed
                if flushed:
                    return
                flushed = True
                await _force_flush_otel()

            async def wrapped_send(message: dict[str, Any]) -> None:
                nonlocal status_code, has_trailers
                msg_type = message.get("type")
                if msg_type == "http.response.start":
                    status_code = message.get("status")
                    has_trailers = bool(message.get("trailers", False))
                elif (
                    (msg_type == "http.response.body" and not message.get("more_body", False) and not has_trailers)
                    or (msg_type == "http.response.trailers" and not message.get("more_trailers", False))
                    or msg_type == "http.response.pathsend"
                ):
                    # End the server span and flush while the request still holds unthrottled CPU
                    # on Agent Runtime (before the final ASGI frame closes the HTTP response).
                    finish_span()
                    await flush_once()
                await send(message)

            try:
                span = tracer.start_span(
                    f"{method} {route_path}".strip(),
                    context=ctx,
                    kind=SpanKind.SERVER,
                    attributes={
                        "http.request.method": method,
                        "url.path": path,
                        "url.scheme": str(scope.get("scheme") or "http"),
                    },
                )
                with trace.use_span(
                    span,
                    end_on_exit=False,
                    record_exception=False,
                    set_status_on_exception=False,
                ):
                    await super().__call__(scope, receive, wrapped_send)
            except BaseException as exc:
                finish_span(exc)
                raise
            finally:
                finish_span()
                _detach_otel_context(token)
                await flush_once()

    return _A2AFastAPI(title=title, **_fastapi_telemetry_disabled_kwargs(FastAPI))


def a2a_server(config: AgentConfig, *, otel_to_cloud: bool = False) -> Any:
    """The FastAPI application serving the agent over A2A (REST transport)."""
    from a2a.server.apps import A2ARESTFastAPIApplication
    from fastapi import FastAPI
    from google.adk.telemetry._agent_engine import maybe_install_request_metrics_middleware
    from vertexai.preview.reasoning_engines.templates.a2a import A2aAgent

    import esmeralda
    from esmeralda.query import load_app, load_package

    unused_tel = [var for var in A2A_UNUSED_TELEMETRY_ENV_VARS if var in config.env]
    if unused_tel:
        logger.warning(
            "A2A agent '%s' sets %s in agent.yaml; these variables only configure ADK's built-in "
            "Agent Runtime telemetry and have no effect on A2A agents (use `esmeralda serve --otel-to-cloud`).",
            config.name,
            ", ".join(unused_tel),
        )

    app = load_app(config)
    package = load_package(config)
    card = agent_card(config)
    url = card.url
    task_store_builder = getattr(package, "a2a_task_store_builder", None)
    max_instances = config.resources.get("max_instances")
    if task_store_builder is None and isinstance(max_instances, int) and max_instances > 1:
        logger.warning(
            "A2A agent '%s' uses the default InMemoryTaskStore with resources.max_instances=%d; "
            "in-memory task state requires a single worker with max_instances: 1 (or a custom a2a_task_store_builder).",
            config.name,
            max_instances,
        )

    if otel_to_cloud:
        _enable_otel_to_cloud()
    _register_top_span_processor()
    esmeralda.finalize()  # the tracer provider exists now

    template = A2aAgent(
        agent_card=card,
        agent_executor_builder=_ExecutorBuilder(app),
        task_store_builder=task_store_builder,
    )
    template.set_up()
    template.agent_card.url = url  # set_up points the card at the engine; keep the gateway address

    rest = A2ARESTFastAPIApplication(
        agent_card=template.agent_card,
        extended_agent_card=template.agent_card,
        http_handler=template.request_handler,
    ).build(**_fastapi_telemetry_disabled_kwargs(FastAPI))
    server = _build_a2a_fastapi_app(f"{card.name} (A2A)")
    for path in A2A_MOUNTS:
        server.mount(path, rest)
    maybe_install_request_metrics_middleware(server, otel_to_cloud=otel_to_cloud)
    install_caller_guard(server)
    return server


def install_caller_guard(server: Any) -> bool:
    """Adds the catalog caller guard (``esmeralda.attribution``) when an allowlist is configured.

    Only where the platform hands the container a verified caller identity (Cloud Run, GKE behind
    an authenticating proxy, local runs with a configured allowlist). On Agent Runtime the
    container never sees the caller's credential, so the guard would reject every call: it is
    skipped there and the Agent Gateway record attributes the hop. Returns whether it was added.
    """
    from esmeralda import attribution, usage

    allowlist = attribution.Allowlist.from_env()
    if allowlist is None:
        return False
    if usage.detect_runtime() == "agent_engine":
        logger.warning(
            "%s is set, but Agent Runtime does not forward the caller's credential to the container: "
            "the caller guard is off and the Agent Gateway record attributes calls to this agent.",
            attribution.ALLOWLIST_ENV,
        )
        return False
    server.add_middleware(attribution.CallerGuard, allowlist=allowlist)
    logger.info("Caller guard on (%d principal(s), unmapped_caller=%s, declared_mismatch=%s)",
                len(allowlist.entries), allowlist.unmapped_caller, allowlist.declared_mismatch)
    return True


# ------------------------------------------------------------------------------------------
# entry point
# ------------------------------------------------------------------------------------------


def serve(
    config: AgentConfig,
    *,
    host: str = "0.0.0.0",
    port: int | None = None,
    local: bool = False,
    web: bool = False,
    otel_to_cloud: bool = False,
    replace_process: bool = True,
) -> int:
    """Serves the agent until it stops; returns its exit code.

    ADK agents replace this process with ``adk`` (``replace_process=False`` runs ``adk`` as a child
    instead, so the caller can clean up afterwards, e.g. stop local MCP servers); A2A agents run
    uvicorn in this process.
    """
    port = port or default_port()
    if local:
        config.apply_local_env()
    else:
        for key, value in config.env.items():  # already set on Agent Runtime; defaults elsewhere
            os.environ.setdefault(key, value)

    if config.is_a2a:
        if web:
            raise ValueError("--web is only available for ADK agents")
        import uvicorn

        uvicorn.run(a2a_server(config, otel_to_cloud=otel_to_cloud), host=host, port=port)
        return 0

    command = adk_command(config, host=host, port=port, web=web, otel_to_cloud=otel_to_cloud)
    if not replace_process:
        logger.info("run %s", " ".join(command))
        return run_child(command, cwd=config.directory)
    logger.info("exec %s", " ".join(command))
    os.chdir(config.directory)
    os.execvp(command[0], command)
    return 0  # unreachable: execvp only returns by raising


CHILD_STOP_TIMEOUT = 10.0


def run_child(command: list[str], *, cwd: Any, stop_timeout: float = CHILD_STOP_TIMEOUT) -> int:
    """Runs ``command`` in the foreground and returns its exit code.

    On Ctrl+C the child (same process group) gets SIGINT from the terminal too: it is given
    ``stop_timeout`` seconds to exit, then SIGTERM, then SIGKILL, and the ``KeyboardInterrupt`` is
    re-raised so the caller's cleanup runs.
    """
    proc = subprocess.Popen(command, cwd=cwd)
    try:
        return proc.wait()
    except KeyboardInterrupt:
        for sig in (None, signal.SIGTERM, signal.SIGKILL):
            if sig is not None and proc.poll() is None:
                proc.send_signal(sig)
            try:
                proc.wait(timeout=stop_timeout)
                break
            except subprocess.TimeoutExpired:
                continue
        raise
