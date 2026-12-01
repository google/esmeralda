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

"""The Solara Market order operations specialist, as the orchestrator's sub-agent.

Deployed: an A2A call through the gateway (``A2A_AGENT_URL``), with the right bearer token for the
host (access token or ID token, see ``esmeralda.auth.token_kind``), this agent's caller context and
the user's token handled by ``esmeralda.a2a.remote_agent``.

``LOCAL_MODE=true`` (workstation runs): the specialist's agent runs in-process instead.
"""

import logging
import os

from esmeralda import a2a

logger = logging.getLogger(__name__)

A2A_AGENT_URL = os.getenv("A2A_AGENT_URL", "https://order-ops-specialist.esmeralda.internal")
NAME = "order_ops_agent"
DESCRIPTION = (
    "Solara Market order operations specialist with order lookup, shipment tracking, customer "
    "profile, refund eligibility and processing, and customer notification capabilities. Delegate "
    "all order, customer, refund, and notification requests to this agent."
)


def _load_local_specialist():
    """Imports the specialist's agent in-process (both agents' packages are named `agent`)."""
    import sys

    specialist_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../order-ops-specialist"))
    saved_modules = {
        name: sys.modules.pop(name) for name in list(sys.modules) if name == "agent" or name.startswith("agent.")
    }
    original_path = list(sys.path)
    sys.path.insert(0, specialist_dir)
    try:
        from agent.agent import order_ops_agent as local_specialist
    finally:
        for name in list(sys.modules):
            if name == "agent" or name.startswith("agent."):
                sys.modules.pop(name, None)
        sys.path = original_path
        sys.modules.update(saved_modules)
    local_specialist.name = NAME
    return local_specialist


order_ops_agent = None
if os.getenv("LOCAL_MODE") == "true":
    logger.info("LOCAL_MODE: running the order operations specialist in-process.")
    order_ops_agent = _load_local_specialist()
else:
    order_ops_agent = a2a.remote_agent(NAME, url=A2A_AGENT_URL, description=DESCRIPTION)
