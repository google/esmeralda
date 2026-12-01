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

"""The support-assistant orchestrator package: app, knowledge-base toolset, and A2A/local sub-agent."""

import importlib

from google.adk.agents import Agent
from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.apps import App


def test_app_serves_the_root_agent_with_the_telemetry_plugin():
    import agent

    assert isinstance(agent.app, App)
    assert agent.app.root_agent.name == "support_assistant"
    assert [p.name for p in agent.app.plugins] == ["esmeralda_telemetry"]


def test_root_agent_has_knowledge_base_toolset_and_order_ops_sub_agent():
    from agent.agent import root_agent
    from agent.remote_agent import order_ops_agent
    from agent.tools import knowledge_base_toolset

    assert knowledge_base_toolset in root_agent.tools
    assert knowledge_base_toolset.tool_name_prefix == "kb"
    assert order_ops_agent in root_agent.sub_agents


def test_specialist_is_an_a2a_sub_agent_through_the_gateway():
    from agent.remote_agent import A2A_AGENT_URL, order_ops_agent

    assert isinstance(order_ops_agent, RemoteA2aAgent)
    assert order_ops_agent.name == "order_ops_agent"
    assert order_ops_agent._agent_card_source == f"{A2A_AGENT_URL}/v1/card"


def test_local_mode_loads_order_ops_specialist_in_process(monkeypatch):
    import agent.remote_agent as remote_agent_mod

    monkeypatch.setenv("LOCAL_MODE", "true")
    try:
        reloaded = importlib.reload(remote_agent_mod)
        assert isinstance(reloaded.order_ops_agent, Agent)
        assert not isinstance(reloaded.order_ops_agent, RemoteA2aAgent)
        assert reloaded.order_ops_agent.name == "order_ops_agent"
    finally:
        monkeypatch.delenv("LOCAL_MODE", raising=False)
        importlib.reload(remote_agent_mod)


def test_instruction_routes_kb_directly_and_does_not_redelegate_after_error():
    from agent.agent import root_agent

    assert "knowledge-base" in root_agent.instruction
    assert "order_ops_agent" in root_agent.instruction
    assert "do not delegate the same request to it again" in root_agent.instruction
    assert "report the error to the user" in root_agent.instruction
