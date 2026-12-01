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

"""Starter MCP server template for Esmeralda workshops.

Copy this directory (`cp -r apps/services/_template apps/services/<your-service>`),
rename the FastMCP server and `OTEL_SERVICE_NAME` default, replace `_RECORDS` and
`get_sample_record` with your domain tools, and keep `tools.json` in sync.
"""

from __future__ import annotations

from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from caller_guard import CallerGuard
from otel_setup import init_telemetry, trace_tool

tracer = init_telemetry()

# ---------------------------------------------------------------------------
# Synthetic sample data (replace with your domain fixtures or backend client)
# ---------------------------------------------------------------------------

_RECORDS: dict[str, dict] = {
    "REC-1001": {
        "record_id": "REC-1001",
        "title": "Sample Solara Market Record",
        "status": "active",
        "tier": "gold",
        "points": 2400,
    },
    "REC-1002": {
        "record_id": "REC-1002",
        "title": "Secondary Sample Record",
        "status": "active",
        "tier": "standard",
        "points": 350,
    },
}


def _get_sample_record(record_id: str) -> dict:
    """Look up a synthetic sample record by ID."""
    normalized = record_id.strip().upper()
    record = _RECORDS.get(normalized)
    if record is None:
        return {
            "status": "not_found",
            "record_id": normalized,
            "message": f"No sample record found for ID {normalized}.",
        }
    return {"status": "ok", "record": dict(record)}


# ---------------------------------------------------------------------------
# FastMCP server (update name and add @mcp.tool() functions here)
# ---------------------------------------------------------------------------

mcp = FastMCP(name="example-mcp")


@mcp.tool()
def get_sample_record(record_id: str) -> dict:
    """Fetch a synthetic sample record by ID.

    Args:
        record_id: Sample record identifier (for example, REC-1001).

    Returns:
        Dictionary containing status and the matching sample record when found.
    """
    with trace_tool(tracer, "get_sample_record"):
        return _get_sample_record(record_id)


# ---------------------------------------------------------------------------
# Starlette app with /health + FastMCP mounted at /mcp, wrapped in CallerGuard
# ---------------------------------------------------------------------------


async def health(request):
    return JSONResponse({"status": "ok"})


_mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True, host_origin_protection=False)

_starlette = Starlette(
    routes=[
        Route("/health", health),
        Mount("/", app=_mcp_app),
    ],
    lifespan=_mcp_app.lifespan,
)

# Catalog caller guard: only callers compiled from the catalog (ESMERALDA_CALLER_ALLOWLIST,
# set by the Terraform unit) get through, each attributed to its team. Off when the variable is unset.
app = CallerGuard(_starlette)
