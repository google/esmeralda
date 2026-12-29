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

import logging
import os
import signal
import subprocess
from typing import Any

from esmeralda.config import AgentConfig

logger = logging.getLogger(__name__)

APP_NAME = "agent"
A2A_MOUNTS = ("/a2a", "/api/a2a", "/")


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
    logger.info("OpenTelemetry Cloud Trace, Cloud Logging, and Cloud Monitoring exporters enabled.")


def a2a_server(config: AgentConfig, *, otel_to_cloud: bool = False) -> Any:
    """The FastAPI application serving the agent over A2A (REST transport)."""
    from a2a.server.apps import A2ARESTFastAPIApplication
    from fastapi import FastAPI
    from google.adk.telemetry._agent_engine import maybe_install_request_metrics_middleware
    from vertexai.preview.reasoning_engines.templates.a2a import A2aAgent

    import esmeralda
    from esmeralda.query import load_app, load_package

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
    template = A2aAgent(
        agent_card=card,
        agent_executor_builder=_ExecutorBuilder(app),
        task_store_builder=task_store_builder,
    )
    template.set_up()
    template.agent_card.url = url  # set_up points the card at the engine; keep the gateway address

    if otel_to_cloud:
        _enable_otel_to_cloud()
    esmeralda.finalize()  # the tracer provider exists now

    rest = A2ARESTFastAPIApplication(
        agent_card=template.agent_card,
        extended_agent_card=template.agent_card,
        http_handler=template.request_handler,
    ).build()
    server = FastAPI(title=f"{card.name} (A2A)")
    for path in A2A_MOUNTS:
        server.mount(path, rest)
    maybe_install_request_metrics_middleware(server, otel_to_cloud=otel_to_cloud)
    server.add_middleware(_TraceContextMiddleware)
    install_caller_guard(server)
    return server


class _TraceContextMiddleware:
    """ASGI middleware that attaches incoming W3C ``traceparent``/``tracestate`` to the OTel context.

    ``adk api_server`` instruments FastAPI automatically, whereas the A2A REST FastAPI app does not.
    Attaching the extracted context per HTTP request keeps delegated A2A calls (and their model and
    tool spans) on the same ``trace_id`` as the caller without buffering streaming responses.
    """

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        token = None
        try:
            from opentelemetry import context as otel_context
            from opentelemetry import propagate

            carrier = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()}
            if "traceparent" in carrier:
                token = otel_context.attach(propagate.extract(carrier))
        except Exception:  # noqa: BLE001 - tracing must never break an A2A request
            logger.debug("Could not extract trace context from incoming A2A request", exc_info=True)
        try:
            await self.app(scope, receive, send)
        finally:
            if token is not None:
                from opentelemetry import context as otel_context

                otel_context.detach(token)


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
