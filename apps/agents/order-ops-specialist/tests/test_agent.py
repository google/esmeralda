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

"""Tests for order-ops-specialist agent config, toolsets, error handling, and model settings."""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from agent.agent import (
    _find_http_status_error,
    _generate_content_config,
    _handle_tool_error,
    _max_output_tokens,
    _thinking_config_kwargs,
    order_ops_agent,
)
from agent.prompt import ORDER_OPS_INSTRUCTION
from agent.tools import (
    customers_toolset,
    customers_url,
    notifications_toolset,
    notifications_url,
    orders_toolset,
    orders_url,
    refunds_toolset,
    refunds_url,
)


def _make_http_status_error(status_code: int) -> httpx.HTTPStatusError:
    response = MagicMock(spec=httpx.Response)
    response.status_code = status_code
    return httpx.HTTPStatusError("error", request=MagicMock(), response=response)


class TestAgentWiring:
    def test_agent_and_toolsets_configured(self):
        assert order_ops_agent is not None
        assert orders_url.endswith("/mcp")
        assert customers_url.endswith("/mcp")
        assert refunds_url.endswith("/mcp")
        assert notifications_url.endswith("/mcp")
        assert orders_toolset is not None
        assert customers_toolset is not None
        assert refunds_toolset is not None
        assert notifications_toolset is not None

    def test_app_exported_from_package(self):
        import agent

        assert agent.order_ops_agent is order_ops_agent
        assert agent.app is not None


class TestInstruction:
    def test_covers_all_four_tool_prefixes(self):
        for prefix in ("orders_*", "customers_*", "refunds_*", "notify_*"):
            assert prefix in ORDER_OPS_INSTRUCTION

    def test_enforces_concise_format_and_safety_rules(self):
        assert "at most about 200 words" in ORDER_OPS_INSTRUCTION
        assert "NEVER invent or guess" in ORDER_OPS_INSTRUCTION
        assert "Never repeat a tool call" in ORDER_OPS_INSTRUCTION
        assert "403 policy denial" in ORDER_OPS_INSTRUCTION
        assert "NEVER retry" in ORDER_OPS_INSTRUCTION
        assert "in parallel" in ORDER_OPS_INSTRUCTION


class TestFindHttpStatusError:
    def test_direct_match(self):
        exc = _make_http_status_error(403)
        assert _find_http_status_error(exc, 403) is True

    def test_wrong_status_code(self):
        exc = _make_http_status_error(500)
        assert _find_http_status_error(exc, 403) is False

    def test_chained_via_cause(self):
        inner = _make_http_status_error(403)
        outer = RuntimeError("wrapper")
        outer.__cause__ = inner
        assert _find_http_status_error(outer, 403) is True

    def test_chained_via_context(self):
        inner = _make_http_status_error(403)
        outer = RuntimeError("wrapper")
        outer.__context__ = inner
        assert _find_http_status_error(outer, 403) is True

    def test_exception_group(self):
        inner = _make_http_status_error(403)
        group = BaseExceptionGroup("group", [RuntimeError("other"), inner])
        assert _find_http_status_error(group, 403) is True

    def test_no_match(self):
        exc = RuntimeError("unrelated")
        assert _find_http_status_error(exc, 403) is False

    def test_nested_exception_group(self):
        inner = _make_http_status_error(403)
        inner_group = BaseExceptionGroup("inner", [inner])
        outer_group = BaseExceptionGroup("outer", [inner_group])
        assert _find_http_status_error(outer_group, 403) is True


class TestHandleToolError:
    def test_403_returns_friendly_message(self):
        tool = MagicMock()
        tool.name = "refunds_initiate_refund"
        error = _make_http_status_error(403)
        result = _handle_tool_error(tool, {}, MagicMock(), error)
        assert result is not None
        assert "denied" in result["error"]
        assert "refunds_initiate_refund" in result["error"]

    def test_non_403_returns_none(self):
        tool = MagicMock()
        tool.name = "orders_get_order"
        error = _make_http_status_error(500)
        result = _handle_tool_error(tool, {}, MagicMock(), error)
        assert result is None

    def test_non_http_error_returns_none(self):
        tool = MagicMock()
        tool.name = "orders_get_order"
        error = RuntimeError("something broke")
        result = _handle_tool_error(tool, {}, MagicMock(), error)
        assert result is None


class TestThinkingConfig:
    def test_level(self):
        assert _thinking_config_kwargs("low") == {"thinking_level": "LOW"}
        assert _thinking_config_kwargs(" High ") == {"thinking_level": "HIGH"}
        assert _thinking_config_kwargs("minimal") == {"thinking_level": "MINIMAL"}

    def test_budget(self):
        assert _thinking_config_kwargs("1024") == {"thinking_budget": 1024}
        assert _thinking_config_kwargs("-1") == {"thinking_budget": -1}

    def test_empty_keeps_model_default(self):
        assert _thinking_config_kwargs("") == {}

    def test_invalid(self):
        with pytest.raises(ValueError):
            _thinking_config_kwargs("fast")


class TestMaxOutputTokens:
    def test_value(self):
        assert _max_output_tokens("2048") == 2048

    def test_empty_or_zero_keeps_model_default(self):
        assert _max_output_tokens("") is None
        assert _max_output_tokens("0") is None


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("MODEL_THINKING", "minimal"),
        ("MODEL_MAX_OUTPUT_TOKENS", "65537"),
        ("MODEL_LOCATION", "us-central1"),
    ],
)
def test_invalid_model_settings(monkeypatch, setting, value):
    monkeypatch.setenv("MODEL_NAME", "gemini-3.7-flash")
    monkeypatch.setenv(setting, value)
    with pytest.raises(ValueError):
        _generate_content_config()


def test_empty_model_location_is_global(monkeypatch):
    monkeypatch.setenv("MODEL_NAME", "gemini-3.7-flash")
    monkeypatch.setenv("MODEL_LOCATION", "")
    _generate_content_config()
