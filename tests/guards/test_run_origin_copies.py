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

"""The agent factory's two in-container proxies send the same run origin: one shared code block."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
MCP_PROXY = REPO / "integrations/scion/mcp/mcp_oidc_proxy.py"
LLM_PROXY = REPO / "apps/harnesses/scion-gemini-cli/llm_gateway_proxy.py"
PROXIES = (MCP_PROXY, LLM_PROXY)
BLOCK = re.compile(r"^# ---- BEGIN run origin \(shared\).*?^# ---- END run origin \(shared\)[^\n]*$", re.M | re.S)
# What the block uses from its module's imports.
BLOCK_IMPORTS = {"base64", "hashlib", "json", "logging", "os", "re"}
BLOCK_FROM_IMPORTS = {("collections.abc", "Mapping"), ("dataclasses", "dataclass")}


def _block(path: Path) -> str:
    found = BLOCK.findall(path.read_text(encoding="utf-8"))
    assert len(found) == 1, f"{path.relative_to(REPO)}: expected one shared run origin block, found {len(found)}"
    return found[0]


def test_run_origin_block_is_identical_in_both_proxies():
    """Model calls (harness image) and MCP calls must carry the same run headers and trace."""
    assert _block(LLM_PROXY) == _block(MCP_PROXY), (
        f"the run origin block of {LLM_PROXY.relative_to(REPO)} differs from {MCP_PROXY.relative_to(REPO)}: "
        "copy the edited block over the other one"
    )


@pytest.mark.parametrize("path", PROXIES, ids=lambda p: p.name)
def test_proxies_import_what_the_block_uses(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imports: set[str] = set()
    from_imports: set[tuple[str, str]] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imports |= {alias.name for alias in node.names if alias.asname is None}
        elif isinstance(node, ast.ImportFrom) and node.module:
            from_imports |= {(node.module, alias.name) for alias in node.names if alias.asname is None}
    assert BLOCK_IMPORTS <= imports, sorted(BLOCK_IMPORTS - imports)
    assert BLOCK_FROM_IMPORTS <= from_imports, sorted(BLOCK_FROM_IMPORTS - from_imports)


@pytest.mark.parametrize("path", PROXIES, ids=lambda p: p.name)
def test_proxies_use_the_standard_library_only(path: Path):
    """Both run inside the agent container with the system Python: no third-party imports."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}, sorted(roots - set(sys.stdlib_module_names))


def test_the_lead_passes_its_run_to_every_child():
    """Children inherit the payer, origin, initiator, root run and issue only if the lead passes them.

    The lead writes the child config once into a temp file it names itself and feeds that file to every
    ``scion start`` on stdin: re-running the helper per child makes gemini-cli pause on untrusted flags.
    """
    playbook = (REPO / "apps/factory/agents/esmeralda-lead/agents.md").read_text(encoding="utf-8")
    helper = [line for line in playbook.splitlines() if "llm_gateway_proxy.py --print-child-config" in line]
    assert helper == ["python3 /usr/local/bin/llm_gateway_proxy.py --print-child-config > /tmp/<your-file>.json"]
    assert "once per run" in playbook
    starts = [line for line in playbook.splitlines() if re.search(r"\bscion start \S+ -t ", line)]
    assert starts, "no scion start command in the lead playbook"
    for line in starts:
        assert "--print-child-config" not in line, line
        assert "--config -" in line, line
    commands = playbook.split("```bash")[1:]
    assert commands
    for block in commands:
        block = block.split("```")[0]
        if "scion start" in block:
            assert block.rstrip().endswith("< /tmp/<your-file>.json"), block


def test_every_factory_template_names_its_agent():
    """X-Esmeralda-Agent comes from the template env; the llm-gateway checks it against the caller's workload."""
    agents = REPO / "apps/factory/agents"
    templates = sorted(p for p in agents.glob("*/scion-agent.yaml"))
    assert templates
    for template in templates:
        text = template.read_text(encoding="utf-8")
        assert re.search(rf'^  ESMERALDA_AGENT: "{re.escape(template.parent.name)}"$', text, re.M), (
            f"{template.relative_to(REPO)}: env must set ESMERALDA_AGENT: \"{template.parent.name}\""
        )
