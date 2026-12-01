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

"""Mock heavy dependencies so unit tests don't require ADK installed."""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

AGENT_ROOT = str(Path(__file__).resolve().parents[1])
if AGENT_ROOT not in sys.path:
    sys.path.insert(0, AGENT_ROOT)

os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project")

# `import agent` runs esmeralda.prepare(), which patches the real google-genai/aiohttp clients.
# Those modules are mocked below, and the patches are covered by packages/esmeralda/tests.
import esmeralda  # noqa: E402

esmeralda.prepare = lambda *args, **kwargs: None

for mod in [
    "google.adk",
    "google.adk.sessions",
    "google.adk.runners",
    "google.adk.a2a",
    "google.adk.a2a.executor",
    "google.adk.a2a.executor.a2a_agent_executor",
    "google.adk.a2a.executor.a2a_agent_executor_impl",
    "google.adk.agents",
    "google.adk.agents.llm_agent",
    "google.adk.agents.remote_a2a_agent",
    "google.adk.agents.callback_context",
    "google.adk.apps",
    "google.adk.tools",
    "google.adk.tools.base_tool",
    "google.adk.tools.tool_context",
    "google.adk.tools.mcp_tool",
    "google.genai",
    "google.genai.types",
]:
    sys.modules.setdefault(mod, MagicMock())


class BasePlugin:
    def __init__(self, name: str = "base"):
        self.name = name


base_plugin_mod = MagicMock()
base_plugin_mod.BasePlugin = BasePlugin
sys.modules.setdefault("google.adk.plugins", base_plugin_mod)
sys.modules.setdefault("google.adk.plugins.base_plugin", base_plugin_mod)
