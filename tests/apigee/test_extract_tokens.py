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

"""Offline unit tests for apps/apigee/.../extract-tokens.js across SSE and JSON dialects."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
EXTRACT_TOKENS_JS = (
    REPO_ROOT
    / "apps"
    / "apigee"
    / "sharedflows"
    / "usage-metering"
    / "sharedflowbundle"
    / "resources"
    / "jsc"
    / "extract-tokens.js"
)


def _find_node_binary() -> str | None:
    """Finds a usable Node.js binary on PATH or standard user install locations."""
    found = shutil.which("node") or shutil.which("nodejs")
    if found:
        return found
    nvm_dir = Path.home() / ".nvm" / "versions" / "node"
    if nvm_dir.is_dir():
        candidates = sorted(nvm_dir.glob("*/bin/node"), reverse=True)
        if candidates:
            return str(candidates[0])
    return None


def _run_apigee_js(script_path: Path, initial_vars: dict[str, Any]) -> dict[str, Any]:
    """Executes an Apigee JavaScript resource against a mocked `context` object."""
    node_bin = _find_node_binary()
    assert node_bin is not None, "Node.js binary is required to run Apigee JS policy tests"

    harness = """
const fs = require('fs');
const store = Object.assign({}, JSON.parse(process.env.INITIAL_VARS || '{}'));
global.context = {
  getVariable: function(name) {
    return Object.prototype.hasOwnProperty.call(store, name) ? store[name] : null;
  },
  setVariable: function(name, value) {
    store[name] = value;
  }
};
const code = fs.readFileSync(process.env.SCRIPT_PATH, 'utf8');
eval(code);
process.stdout.write(JSON.stringify(store));
"""
    proc = subprocess.run(
        [node_bin, "-e", harness],
        env={
            "INITIAL_VARS": json.dumps(initial_vars),
            "SCRIPT_PATH": str(script_path),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_adk_stream_query_sse_event_stream() -> None:
    """Verifies ADK :streamQuery multi-chunk SSE stream extracts prompt, candidates, and total tokens."""
    chunks = [
        'data: {"content":{"parts":[{"text":"Checking Camila Rocha\'s order..."}]},"partial":true}\n\n',
        'data: {"content":{"parts":[{"text":" Refund approved for $185.00."}]},"partial":false,'
        '"model_version":"gemini-2.5-flash",'
        '"usage_metadata":{"prompt_token_count":142,"candidates_token_count":58,"total_token_count":200}}\n\n',
    ]

    state: dict[str, Any] = {"response.header.Content-Type": "text/event-stream"}
    for idx, chunk in enumerate(chunks):
        state["response.event.current.content"] = chunk
        state = _run_apigee_js(EXTRACT_TOKENS_JS, state)
        if idx == 0:
            assert state["isFinal"] is False

    assert state["isFinal"] is True
    assert state["llm.model"] == "gemini-2.5-flash"
    assert state["llm.promptTokenCount"] == 142
    assert state["llm.candidatesTokenCount"] == 58
    assert state["llm.totalTokenCount"] == state["llm.promptTokenCount"] + state["llm.candidatesTokenCount"]
    assert state["llm.totalTokenCount"] == 200


def test_a2a_nested_message_stream_sse() -> None:
    """Verifies A2A message/stream nested result.status.message.usage_metadata extraction."""
    sse_event = (
        'data: {"jsonrpc":"2.0","id":"1","result":{"status":{"state":"completed",'
        '"message":{"metadata":{"model":"gemini-2.5-pro","usage_metadata":'
        '{"prompt_token_count":310,"candidates_token_count":90}}}}}}\n\n'
    )
    state = _run_apigee_js(
        EXTRACT_TOKENS_JS,
        {
            "response.header.Content-Type": "text/event-stream",
            "response.event.current.content": sse_event,
        },
    )
    assert state["isFinal"] is True
    assert state["llm.model"] == "gemini-2.5-pro"
    assert state["llm.promptTokenCount"] == 310
    assert state["llm.candidatesTokenCount"] == 90
    assert state["llm.totalTokenCount"] == state["llm.promptTokenCount"] + state["llm.candidatesTokenCount"]
    assert state["llm.totalTokenCount"] == 400


def test_vertex_ai_gemini_sse_event_stream() -> None:
    """Verifies Vertex AI Gemini SSE stream (`usageMetadata`) sets total == prompt + candidates."""
    chunks = [
        'data: {"candidates":[{"content":{"parts":[{"text":"Part 1"}]}}],'
        '"usageMetadata":{"promptTokenCount":85,"candidatesTokenCount":12,"totalTokenCount":97}}\n\n',
        'data: {"candidates":[{"content":{"parts":[{"text":"Part 2"}]},"finishReason":"STOP"}],'
        '"modelVersion":"gemini-2.5-flash",'
        '"usageMetadata":{"promptTokenCount":85,"candidatesTokenCount":45,"totalTokenCount":130}}\n\n',
    ]

    state: dict[str, Any] = {"response.header.Content-Type": "text/event-stream"}
    for idx, chunk in enumerate(chunks):
        state["response.event.current.content"] = chunk
        state = _run_apigee_js(EXTRACT_TOKENS_JS, state)
        if idx == 0:
            assert state["isFinal"] is False

    assert state["isFinal"] is True
    assert state["llm.model"] == "gemini-2.5-flash"
    assert state["llm.promptTokenCount"] == 85
    assert state["llm.candidatesTokenCount"] == 45
    assert state["llm.totalTokenCount"] == state["llm.promptTokenCount"] + state["llm.candidatesTokenCount"]
    assert state["llm.totalTokenCount"] == 130


def test_anthropic_sse_event_stream() -> None:
    """Verifies Anthropic message_start + message_delta SSE stream accumulates input + output tokens."""
    start_chunk = (
        'event: message_start\n'
        'data: {"type":"message_start","message":{"model":"claude-sonnet-4-20250514",'
        '"usage":{"input_tokens":215,"output_tokens":1}}}\n\n'
    )
    delta_chunk = (
        'event: message_delta\n'
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"output_tokens":65}}\n\n'
    )

    state: dict[str, Any] = {
        "response.header.Content-Type": "text/event-stream",
        "response.event.current.content": start_chunk,
    }
    state = _run_apigee_js(EXTRACT_TOKENS_JS, state)
    assert state["isFinal"] is False
    assert state["llm.promptTokenCount"] == 215

    state["response.event.current.content"] = delta_chunk
    state = _run_apigee_js(EXTRACT_TOKENS_JS, state)
    assert state["isFinal"] is True
    assert state["llm.model"] == "claude-sonnet-4-20250514"
    assert state["llm.promptTokenCount"] == 215
    assert state["llm.candidatesTokenCount"] == 65
    assert state["llm.totalTokenCount"] == state["llm.promptTokenCount"] + state["llm.candidatesTokenCount"]
    assert state["llm.totalTokenCount"] == 280


def test_non_streaming_json_response() -> None:
    """Verifies non-streaming application/json response parses usage metadata cleanly."""
    json_body = json.dumps(
        {
            "model_version": "gemini-2.5-flash",
            "output": "Order ORD-2026-4102 qualifies for a full refund.",
            "usage_metadata": {
                "prompt_token_count": 120,
                "candidates_token_count": 34,
                "total_token_count": 154,
            },
        }
    )
    state = _run_apigee_js(
        EXTRACT_TOKENS_JS,
        {
            "response.header.Content-Type": "application/json",
            "response.content": json_body,
        },
    )
    assert state["isFinal"] is True
    assert state["llm.model"] == "gemini-2.5-flash"
    assert state["llm.promptTokenCount"] == 120
    assert state["llm.candidatesTokenCount"] == 34
    assert state["llm.totalTokenCount"] == state["llm.promptTokenCount"] + state["llm.candidatesTokenCount"]
    assert state["llm.totalTokenCount"] == 154


def test_ndjson_stream_query_response() -> None:
    """Verifies multi-line NDJSON response from Vertex AI Reasoning Engine :streamQuery extracts tokens."""
    ndjson_body = "\r\n".join(
        [
            json.dumps(
                {
                    "model_version": "gemini-3.7-flash",
                    "usage_metadata": {
                        "prompt_token_count": 303,
                        "candidates_token_count": 25,
                        "total_token_count": 391,
                    },
                }
            ),
            json.dumps(
                {
                    "content": {
                        "parts": [{"text": "Camila Rocha's refund is approved at $92.00."}],
                        "role": "model",
                    }
                }
            ),
        ]
    )
    state = _run_apigee_js(
        EXTRACT_TOKENS_JS,
        {
            "response.header.Content-Type": "application/json",
            "response.content": ndjson_body,
        },
    )
    assert state["isFinal"] is True
    assert state["llm.model"] == "gemini-3.7-flash"
    assert state["llm.promptTokenCount"] == 303
    assert state["llm.candidatesTokenCount"] == 25
    assert state["llm.totalTokenCount"] == 328


def test_ndjson_multi_turn_stream_query_sums_tokens_and_thoughts() -> None:
    """Multi-turn ADK :streamQuery NDJSON sums prompt, candidates, and thoughts across all turns."""
    ndjson_body = "\n".join(
        [
            json.dumps(
                {
                    "author": "support_assistant",
                    "model_version": "gemini-3.7-flash",
                    "usage_metadata": {
                        "prompt_token_count": 779,
                        "candidates_token_count": 27,
                        "thoughts_token_count": 78,
                        "total_token_count": 884,
                    },
                }
            ),
            json.dumps({"author": "support_assistant", "content": {"parts": [{"functionResponse": {"name": "kb"}}]}}),
            json.dumps(
                {
                    "author": "support_assistant",
                    "model_version": "gemini-3.7-flash",
                    "usage_metadata": {
                        "prompt_token_count": 1096,
                        "candidates_token_count": 22,
                        "thoughts_token_count": 16,
                        "total_token_count": 1134,
                    },
                }
            ),
            json.dumps({"author": "support_assistant", "content": {"parts": [{"functionResponse": {"name": "kb"}}]}}),
            json.dumps(
                {
                    "author": "support_assistant",
                    "model_version": "gemini-3.7-flash",
                    "usage_metadata": {
                        "prompt_token_count": 1791,
                        "candidates_token_count": 158,
                        "thoughts_token_count": 18,
                        "total_token_count": 1967,
                    },
                }
            ),
        ]
    )
    state = _run_apigee_js(
        EXTRACT_TOKENS_JS,
        {
            "response.header.Content-Type": "application/json",
            "response.content": ndjson_body,
            # Simulates EV-ExtractTokenCount pre-populating values before JS-extract-tokens runs:
            "llm.promptTokenCount": 779,
            "llm.candidatesTokenCount": 27,
            "llm.totalTokenCount": 806,
        },
    )
    assert state["isFinal"] is True
    assert state["llm.model"] == "gemini-3.7-flash"
    assert state["llm.promptTokenCount"] == 3666
    assert state["llm.candidatesTokenCount"] == 207
    assert state["llm.thoughtsTokenCount"] == 112
    assert state["llm.totalTokenCount"] == 3873


def test_adk_multi_turn_sse_event_stream_accumulates_across_events() -> None:
    """Multi-turn ADK SSE stream accumulates usage_metadata across separate EventFlow invocations."""
    chunks = [
        'data: {"model_version":"gemini-3.7-flash","usage_metadata":{"prompt_token_count":100,"candidates_token_count":20,"thoughts_token_count":10,"cached_content_token_count":30}}\n\n',
        'data: {"content":{"parts":[{"text":"calling tool"}]}}\n\n',
        'data: {"model_version":"gemini-3.7-flash","usage_metadata":{"prompt_token_count":250,"candidates_token_count":45,"thoughts_token_count":15,"cached_content_token_count":50}}\n\n',
    ]
    state: dict[str, Any] = {"response.header.Content-Type": "text/event-stream"}
    for chunk in chunks:
        state["response.event.current.content"] = chunk
        state = _run_apigee_js(EXTRACT_TOKENS_JS, state)

    assert state["isFinal"] is True
    assert state["llm.promptTokenCount"] == 350
    assert state["llm.candidatesTokenCount"] == 65
    assert state["llm.thoughtsTokenCount"] == 25
    assert state["llm.cachedTokenCount"] == 80
    assert state["llm.totalTokenCount"] == 415


def test_ensure_traceparent_generates_and_preserves() -> None:
    """ensure-traceparent.js synthesizes a valid W3C traceparent when absent/invalid and preserves valid ones."""
    import re

    script = (
        REPO_ROOT
        / "apps"
        / "apigee"
        / "proxies"
        / "partner-agents"
        / "apiproxy"
        / "resources"
        / "jsc"
        / "ensure-traceparent.js"
    )
    tp_re = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-01$")

    for bad in (None, "", "garbage", f"00-{'0' * 32}-00f067aa0ba902b7-01", f"00-{'a' * 32}-{'0' * 16}-01"):
        initial: dict[str, Any] = {} if bad is None else {"request.header.traceparent": bad}
        state = _run_apigee_js(script, initial)
        generated = state["request.header.traceparent"]
        match = tp_re.fullmatch(generated)
        assert match is not None, f"invalid generated traceparent {generated!r} for input {bad!r}"
        assert set(match.group(1)) != {"0"} and set(match.group(2)) != {"0"}

    valid = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    preserved = _run_apigee_js(script, {"request.header.traceparent": valid})
    assert preserved["request.header.traceparent"] == valid

    # Must generate unique trace ids per request even when Apigee's pod-static system.uuid is set.
    first = _run_apigee_js(script, {"system.uuid": "fa8c8842-b7e9-471d-a1c9-9d462ffad687"})["request.header.traceparent"]
    second = _run_apigee_js(script, {"system.uuid": "fa8c8842-b7e9-471d-a1c9-9d462ffad687"})["request.header.traceparent"]
    assert first != second
    assert "fa8c8842b7e9471da1c99d462ffad687" not in first
