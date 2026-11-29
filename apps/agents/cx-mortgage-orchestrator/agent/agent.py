# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import os

from google.adk.agents import Agent

from agent.remote_agent import mortgage_tools_agent
from esmeralda import models_limits

MODEL_NAME = os.getenv("MODEL_NAME", "gemini-3.7-flash")
models_limits.check_model_settings(MODEL_NAME, location=os.getenv("MODEL_LOCATION") or "global")

# Tool and token telemetry come from EsmeraldaTelemetryPlugin (esmeralda.create_app in agent/__init__.py).
root_agent = Agent(
    name=os.getenv("AGENT_NAME", "cx_mortgage_orchestrator"),
    model=MODEL_NAME,
    instruction="You are a mortgage underwriting assistant coordinator. "
                "Delegate all document search, income verification, and email "
                "operations to the mortgage_tools_agent. "
                "If the mortgage_tools_agent returns an error or times out, do not delegate the "
                "same request to it again: report the error to the user and stop.",
    sub_agents=[mortgage_tools_agent],
)
