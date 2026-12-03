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

import os

from google.adk.agents import Agent

from agent.remote_agent import order_ops_agent
from agent.tools import knowledge_base_toolset
from esmeralda import models_limits

MODEL_NAME = os.getenv("MODEL_NAME", "gemini-3.7-flash")
models_limits.check_model_settings(MODEL_NAME, location=os.getenv("MODEL_LOCATION") or "global")

# Tool and token telemetry come from EsmeraldaTelemetryPlugin (esmeralda.create_app in agent/__init__.py).
root_agent = Agent(
    name=os.getenv("AGENT_NAME", "support_assistant"),
    model=MODEL_NAME,
    instruction=(
        "You are the frontline customer support assistant for Garimpo, a curated online secondhand and vintage store. "
        "Answer general policy, return, refund, warranty, shipping, privacy, and FAQ questions "
        "directly using the knowledge-base tools (prefixed with `kb_`). "
        "Delegate all order lookup, shipment tracking, customer profile, refund eligibility or "
        "processing, and customer notification operations to the order_ops_agent. "
        "If the order_ops_agent returns an error or times out, do not delegate the same request "
        "to it again: report the error to the user and stop."
    ),
    tools=[knowledge_base_toolset],
    sub_agents=[order_ops_agent],
)
