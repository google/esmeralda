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

"""Query report: one rendering and one verdict for ADK and A2A agents, on every target.

ADK agents stream events (agent author, text, function calls and responses, token usage). A2A
agents return a task (state, history with function calls and responses, artifacts). Both are
reduced to the same report: a live trace, the answer, tool and token statistics, and a verdict.
"""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass, field
from typing import Any, TextIO

_COMPLETED_STATES = {"completed", "taskstate.completed", "task_state_completed"}


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _short(value: Any, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def is_tool_error(response: Any) -> bool:
    """True when a tool result is flagged as an error (MCP ``isError``, ``is_error`` or ``error``).

    Shared by the report and ``EsmeraldaTelemetryPlugin`` so both count tool errors the same way.
    """
    return isinstance(response, dict) and bool(
        response.get("isError") or response.get("is_error") or response.get("error")
    )


def _parse_dict_or_json(val: Any) -> dict[str, Any] | None:
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except Exception:
            return None
    return val if isinstance(val, dict) else None


def _extract_failures_and_errors(
    obj: Any,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not isinstance(obj, dict):
        return None, None

    meta: dict[str, Any] | None = None
    for key in ("custom_metadata", "customMetadata", "adk_custom_metadata", "metadata"):
        if key in obj:
            parsed = _parse_dict_or_json(obj[key])
            if isinstance(parsed, dict):
                if "adk_custom_metadata" in parsed:
                    adk_inner = _parse_dict_or_json(parsed["adk_custom_metadata"])
                    if isinstance(adk_inner, dict):
                        meta = adk_inner
                        break
                meta = parsed
                break

    if meta is None and ("esmeralda.failed_toolsets" in obj or "esmeralda.tool_errors" in obj or "a2a:response" in obj):
        meta = obj

    if not isinstance(meta, dict):
        return None, None

    failed: dict[str, Any] = {}
    errors: dict[str, Any] = {}

    top_failed = meta.get("esmeralda.failed_toolsets")
    if isinstance(top_failed, dict):
        failed.update(top_failed)

    a2a_resp = _parse_dict_or_json(meta.get("a2a:response"))
    if isinstance(a2a_resp, dict):
        a2a_meta = a2a_resp.get("metadata")
        if isinstance(a2a_meta, dict):
            adk_meta = _parse_dict_or_json(a2a_meta.get("adk_custom_metadata"))
            if isinstance(adk_meta, dict):
                nested_failed = adk_meta.get("esmeralda.failed_toolsets")
                if isinstance(nested_failed, dict):
                    failed.update(nested_failed)
                nested_errors = adk_meta.get("esmeralda.tool_errors")
                if isinstance(nested_errors, dict):
                    errors.update(nested_errors)

    if not ("content" in obj and isinstance(obj.get("content"), dict)):
        top_errors = meta.get("esmeralda.tool_errors")
        if isinstance(top_errors, dict):
            errors.update(top_errors)

    return failed or None, errors or None


@dataclass
class Report:
    stream: TextIO = field(default_factory=lambda: sys.stdout)
    verbose: bool = False
    color: bool | None = None
    started: float = field(default_factory=time.monotonic)

    events: int = 0
    errors: list[Any] = field(default_factory=list)
    failed_toolsets: dict[str, str] = field(default_factory=dict)
    tool_calls: int = 0
    tool_errors: int = 0
    tool_names: list[str] = field(default_factory=list)
    delegated_tool_errors: list[str] = field(default_factory=list)
    authors: list[str] = field(default_factory=list)
    answer_author: str | None = None
    answer: str = ""
    tokens: dict[str, int] = field(default_factory=lambda: {"prompt": 0, "output": 0, "total": 0})
    task_state: str | None = None

    def __post_init__(self) -> None:
        if self.color is None:
            self.color = hasattr(self.stream, "isatty") and self.stream.isatty()

    # ---- output helpers -------------------------------------------------------------------

    def _c(self, code: str, text: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def line(self, text: str = "") -> None:
        print(text, file=self.stream, flush=True)

    def section(self, title: str) -> None:
        self.line()
        self.line(self._c("1", title))

    def kv(self, key: str, value: Any) -> None:
        self.line(f"  {self._c('2', f'{key:<14}')} {value}")

    def _trace(self, author: str, text: str) -> None:
        elapsed = self._c("2", f"[{time.monotonic() - self.started:6.1f}s]")
        self.line(f"  {elapsed} {self._c('35', f'{author:<28}')} {text}")

    def _author(self, author: str | None) -> str:
        author = author or "?"
        if author not in self.authors:
            self.authors.append(author)
        return author

    # ---- ADK events -----------------------------------------------------------------------

    def _record_failed_toolsets(self, failed: dict[str, Any], author: str | None = None) -> None:
        if isinstance(failed, dict):
            for name, reason in failed.items():
                if isinstance(reason, dict):
                    r_text = reason.get("reason", str(reason))
                    agent = reason.get("agent") or author
                else:
                    r_text = str(reason)
                    agent = author
                self.toolset_failure(str(name), r_text, agent=agent)

    def _record_tool_errors(self, errors: dict[str, Any], author: str | None = None) -> None:
        if isinstance(errors, dict):
            for name, count in errors.items():
                err_count = int(count) if isinstance(count, int) or (isinstance(count, str) and count.isdigit()) else 1
                self.tool_errors += err_count
                if str(name) not in self.delegated_tool_errors:
                    self.delegated_tool_errors.append(str(name))

    def adk_event(self, event: Any) -> None:
        """Handles one ADK event, as a JSON dict (remote) or an Event model dump (in-process)."""
        self.events += 1
        if self.verbose:
            self.line(self._c("2", f"  [raw] {json.dumps(event, default=str)}"))
        if not isinstance(event, dict):
            self._trace("?", self._c("2", _short(str(event))))
            return

        failed, errors = _extract_failures_and_errors(event)
        if failed:
            self._record_failed_toolsets(failed, author=event.get("author"))
        if errors:
            self._record_tool_errors(errors, author=event.get("author"))

        if event.get("error") or event.get("error_code"):
            self.errors.append(event)
            self._trace(event.get("author") or "?", self._c("31", "✗ error ") + _short(event, 300))
            return

        usage = event.get("usage_metadata") or {}
        if usage and not event.get("partial"):
            self.tokens["prompt"] += usage.get("prompt_token_count") or 0
            self.tokens["output"] += usage.get("candidates_token_count") or 0
            self.tokens["total"] += usage.get("total_token_count") or 0

        content = event.get("content")
        if not (isinstance(content, dict) and content.get("parts")):
            return
        author = self._author(event.get("author"))
        for part in content["parts"]:
            if not isinstance(part, dict):
                continue
            if part.get("function_call"):
                call = part["function_call"]
                self.tool_calls += 1
                self.tool_names.append(str(call.get("name")))
                args = call.get("args") or {}
                if call.get("name") == "transfer_to_agent":
                    self._trace(author, self._c("33", "⇢ transfer_to_agent → ") + str(args.get("agent_name")))
                else:
                    self._trace(author, self._c("33", f"→ {call.get('name')}") + self._c("2", f"({_short(args, 100)})"))
            elif part.get("function_response"):
                response = part["function_response"]
                self._tool_result(author, response.get("name"), response.get("response"))
                resp_obj = response.get("response")
                if isinstance(resp_obj, dict):
                    nested_failed, nested_errors = _extract_failures_and_errors(resp_obj)
                    if nested_failed:
                        self._record_failed_toolsets(nested_failed, author=author)
                    if nested_errors:
                        self._record_tool_errors(nested_errors, author=author)
            elif part.get("text"):
                if part.get("thought"):
                    self._trace(author, self._c("2", "💭 " + _short(part["text"], 100)))
                elif not event.get("partial"):
                    self.answer_author, self.answer = author, part["text"]
                    self._trace(author, self._c("32", "💬 text ") + self._c("2", _short(part["text"], 70)))

    # ---- A2A tasks ------------------------------------------------------------------------

    def a2a_task(self, task: Any) -> None:
        """Handles the final A2A task (dict or SDK model)."""
        self.events += 1
        if hasattr(task, "model_dump"):
            task = task.model_dump(mode="json", exclude_none=True, by_alias=False)
        if self.verbose:
            self.line(self._c("2", f"  [raw] {json.dumps(task, default=str)}"))

        metadata = _get(task, "metadata") or {}
        failed, errors = _extract_failures_and_errors(metadata if isinstance(metadata, dict) else task)
        author = self._author(_get(task, "metadata", {}).get("adk_author") or "agent")
        if failed:
            self._record_failed_toolsets(failed, author=author)

        status = _get(task, "status") or {}
        state = _get(status, "state")
        self.task_state = str(getattr(state, "value", state) or "unknown")

        for message in _get(task, "history") or []:
            for part in _get(message, "parts") or []:
                part = _get(part, "root", part)
                data, meta = _get(part, "data"), _get(part, "metadata") or {}
                kind = meta.get("adk_type") if isinstance(meta, dict) else None
                if not isinstance(data, dict):
                    continue
                # Heuristic: some A2A servers send function calls and responses as data parts
                # without the ``adk_type`` metadata. A data part with ``args`` is treated as a
                # call and one with ``response`` as a response.
                if kind == "function_call" or (kind is None and "args" in data):
                    self.tool_calls += 1
                    name, args = data.get("name"), data.get("args") or {}
                    self.tool_names.append(str(name))
                    self._trace(author, self._c("33", f"→ {name}") + self._c("2", f"({_short(args, 100)})"))
                elif kind == "function_response" or (kind is None and "response" in data):
                    self._tool_result(author, data.get("name"), data.get("response"))

        # Heuristic: the task metadata repeats tool errors that the history may already show.
        # Use the metadata counts only when the history showed none, so errors are not counted
        # twice. When the history has no tool calls at all (servers that do not send it), count
        # each errored call from the metadata as a tool call too, so the summary stays consistent.
        if errors and self.tool_errors == 0:
            self._record_tool_errors(errors, author=author)
            if self.tool_calls == 0:
                self.tool_calls += sum(int(c) for c in errors.values() if isinstance(c, int) or str(c).isdigit())

        usage = (_get(task, "metadata") or {}).get("adk_usage_metadata") or {}
        self.tokens["prompt"] += int(usage.get("promptTokenCount") or 0)
        self.tokens["output"] += int(usage.get("candidatesTokenCount") or 0)
        self.tokens["total"] += int(usage.get("totalTokenCount") or 0)

        texts = [
            text
            for artifact in _get(task, "artifacts") or []
            for part in _get(artifact, "parts") or []
            if (text := _get(_get(part, "root", part), "text"))
        ]
        if texts:
            self.answer_author, self.answer = author, "\n\n".join(texts)
            self._trace(author, self._c("32", "💬 text ") + self._c("2", _short(self.answer, 70)))
        if self.task_state.lower() not in _COMPLETED_STATES:
            message = " ".join(
                t for p in _get(_get(status, "message") or {}, "parts") or [] if (t := _get(_get(p, "root", p), "text"))
            )
            self.errors.append({"task_state": self.task_state, "message": message})
            self._trace(author, self._c("31", f"✗ task {self.task_state} ") + _short(message, 200))

    def _tool_result(self, author: str, name: Any, response: Any) -> None:
        failed = is_tool_error(response)
        self.tool_errors += failed
        mark = self._c("31", "✗ error") if failed else self._c("32", "✓")
        self._trace(author, self._c("2", f"← {name} ") + mark + " " + self._c("2", _short(response, 90)))

    def toolset_failure(self, name: str, reason: str, *, agent: str | None = None) -> None:
        """Records a failed toolset load once and emits a single trace line."""
        if name in self.failed_toolsets:
            return
        self.failed_toolsets[name] = reason
        self._trace(agent or "?", self._c("31", f"✗ toolset {name} failed to load: ") + _short(reason, 160))

    # ---- summary --------------------------------------------------------------------------

    def failures(self, *, fail_on_tool_error: bool = False) -> list[str]:
        problems = []
        if self.errors:
            problems.append(f"{len(self.errors)} error(s) reported by the agent")
        if self.failed_toolsets:
            names = ", ".join(self.failed_toolsets)
            problems.append(f"{len(self.failed_toolsets)} toolset(s) failed to load ({names})")
        if not self.answer:
            problems.append("the agent returned no text answer")
        if fail_on_tool_error and self.tool_errors:
            problems.append(f"{self.tool_errors} tool call(s) returned an error")
        return problems

    def summary(self, *, fail_on_tool_error: bool = False) -> int:
        """Prints the answer and the result; returns the process exit code."""
        self.section("🤖 Answer" + (f" (from {self.answer_author})" if self.answer_author else ""))
        if self.answer:
            for row in self.answer.splitlines() or [""]:
                self.line(f"  {row}")
        else:
            self.line(self._c("33", "  (no text answer)"))

        self.section("📋 Result")
        if self.task_state:
            self.kv("task state", self.task_state)
        self.kv("events", self.events)
        self.kv("agents", " → ".join(self.authors) or "-")
        tools = str(self.tool_calls) + (self._c("31", f" ({self.tool_errors} errored)") if self.tool_errors else "")
        self.kv("tool calls", tools)
        if self.failed_toolsets:
            names = ", ".join(self.failed_toolsets)
            self.kv("toolsets", self._c("31", f"{len(self.failed_toolsets)} failed to load: {names}"))
        self.kv(
            "tokens", f"prompt={self.tokens['prompt']}  output={self.tokens['output']}  total={self.tokens['total']}"
        )
        self.kv("time", f"{time.monotonic() - self.started:.1f}s")

        problems = self.failures(fail_on_tool_error=fail_on_tool_error)
        for error in self.errors:
            self.line(self._c("31", "  " + _short(error, 400)))
        if problems:
            self.line(self._c("31;1", "  ❌ FAILED: " + "; ".join(problems)))
            return 1
        if self.tool_errors:
            self.line(self._c("33", f"  ⚠️  {self.tool_errors} tool call(s) returned an error (see the trace)."))
        self.line(self._c("32;1", "  ✅ PASSED"))
        return 0
