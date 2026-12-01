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

"""Direct MCP toolsets for the Solara Market support assistant.

Only ``knowledge-base`` is connected directly so FAQ and policy questions resolve in one hop.
Order, customer, refund, and notification operations are delegated to ``order-ops-specialist``.
"""

import os

from esmeralda import mcp

knowledge_base_url = os.environ.get("KNOWLEDGE_BASE_MCP_URL", "https://knowledge-base.esmeralda.internal/mcp")

knowledge_base_toolset = mcp.toolset(knowledge_base_url, prefix="kb")
