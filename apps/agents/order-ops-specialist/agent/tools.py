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

"""MCP tool servers of the order operations specialist, reached through the gateway.

esmeralda.mcp.toolset adds the ID token for each server, the user's token (only for hosts listed in
ESMERALDA_USER_CREDENTIAL_TARGETS), and the gateway API key. Local runs point the URLs at localhost
(agent.yaml local_env).
"""

import os

from esmeralda import mcp

orders_url = os.environ.get("ORDERS_MCP_URL", "https://orders.esmeralda.internal/mcp")
customers_url = os.environ.get("CUSTOMERS_MCP_URL", "https://customers.esmeralda.internal/mcp")
refunds_url = os.environ.get("REFUNDS_MCP_URL", "https://refunds.esmeralda.internal/mcp")
notifications_url = os.environ.get("NOTIFICATIONS_MCP_URL", "https://notifications.esmeralda.internal/mcp")

orders_toolset = mcp.toolset(orders_url, prefix="orders")
customers_toolset = mcp.toolset(customers_url, prefix="customers")
refunds_toolset = mcp.toolset(refunds_url, prefix="refunds")
notifications_toolset = mcp.toolset(notifications_url, prefix="notify")
