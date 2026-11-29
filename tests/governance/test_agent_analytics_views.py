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

"""Layer 4 agent analytics views: the BigQuery Agent Analytics plugin's per-event-type views, in Terraform.

The agents run the plugin with create_views=False (no query jobs in the governance project), and
infrastructure/modules/4-governance/modules/8_agent_analytics_views creates the same views. These tests
keep the copy faithful to the installed google-adk and check the wiring.

After a google-adk upgrade that changes the views, refresh the copy with
`UPDATE_AGENT_ANALYTICS_VIEWS=1 uv run --frozen pytest tests/governance/test_agent_analytics_views.py`.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import types
from importlib import metadata

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
GOVERNANCE = REPO_ROOT / "infrastructure/modules/4-governance"
MODULE = GOVERNANCE / "modules/8_agent_analytics_views"
VIEWS_JSON = MODULE / "event_views.json"
TEMPLATE = GOVERNANCE / "sql/agent_analytics_event_view.sql.tpl"
PLUGIN_PY = REPO_ROOT / "apps/agents/ai-coe-mortgage-specialist/plugins/bq_analytics.py"
UNITS = [REPO_ROOT / f"infrastructure/live/{env}/layer-4-governance/terragrunt.hcl" for env in ("dev", "prd")]


PLUGIN_CONSTANTS = ("_VIEW_COMMON_COLUMNS", "_NODE_IDENTITY_VIEW_COLUMNS", "_EVENT_VIEW_DEFS", "_VIEW_SQL_TEMPLATE")


def _plugin() -> types.SimpleNamespace:
    """The plugin's view constants, read from its source without importing it.

    Importing the plugin needs google-cloud-bigquery, which the guards environment (the esmeralda
    package's dependencies only) doesn't install; google-adk itself is a dependency of esmeralda.
    """
    spec = importlib.util.find_spec("google.adk")
    if spec is None or not spec.submodule_search_locations:
        pytest.skip("google-adk is not installed: can't compare event_views.json with the plugin")
    source_path = pathlib.Path(next(iter(spec.submodule_search_locations))) / "plugins/bigquery_agent_analytics_plugin.py"
    assert source_path.is_file(), f"BigQuery Agent Analytics plugin not found at {source_path}"
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    values: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            name, value = node.target.id, node.value
        else:
            continue
        if name in PLUGIN_CONSTANTS:
            # Literals, plus *-unpacking of the constants defined above them (no calls, no imports).
            expr = compile(ast.Expression(value), str(source_path), "eval")
            values[name] = eval(expr, {"__builtins__": {}}, dict(values))  # noqa: S307
    missing = [n for n in PLUGIN_CONSTANTS if n not in values]
    assert not missing, f"{source_path}: {missing} not found; the plugin's view definitions moved"
    return types.SimpleNamespace(**values)


def _expected_definitions(plugin) -> dict:
    return {
        "source": (
            f"google-adk {metadata.version('google-adk')}, google/adk/plugins/bigquery_agent_analytics_plugin.py "
            "(_VIEW_COMMON_COLUMNS, _EVENT_VIEW_DEFS, _VIEW_SQL_TEMPLATE). Copyright Google LLC, Apache License 2.0."
        ),
        "common_columns": list(plugin._VIEW_COMMON_COLUMNS),
        "event_views": {k: list(v) for k, v in plugin._EVENT_VIEW_DEFS.items()},
    }


def _tf_binary() -> str | None:
    if os.environ.get("TF_BIN") and shutil.which(os.environ["TF_BIN"]):
        return shutil.which(os.environ["TF_BIN"])
    for candidate in (os.fspath(pathlib.Path.home() / ".terraform/bin/terraform"), "terraform", "tofu"):
        if found := shutil.which(candidate):
            return found
    return None


def test_view_definitions_match_the_installed_plugin():
    expected = _expected_definitions(_plugin())
    if os.environ.get("UPDATE_AGENT_ANALYTICS_VIEWS") == "1":
        VIEWS_JSON.write_text(json.dumps(expected, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    current = json.loads(VIEWS_JSON.read_text(encoding="utf-8"))
    assert current["common_columns"] == expected["common_columns"]
    assert current["event_views"] == expected["event_views"], (
        "google-adk defines different analytics views than event_views.json: refresh it "
        "(UPDATE_AGENT_ANALYTICS_VIEWS=1, see the module docstring) and re-apply layer-4-governance."
    )


def test_template_renders_the_plugin_select(tmp_path):
    """The rendered view query is the plugin's own CREATE OR REPLACE VIEW body, for every event type."""
    plugin = _plugin()
    tf = _tf_binary()
    if tf is None:
        pytest.skip("terraform not available")
    definitions = json.loads(VIEWS_JSON.read_text(encoding="utf-8"))
    # One console call renders every event type (as JSON) to keep the test fast.
    expr = (
        "jsonencode({ for et, cols in jsondecode(file(\"%s\")).event_views : et => templatefile(\"%s\", {"
        " view_name = \"v_x_${lower(et)}\", event_type = et, project = \"p\", dataset = \"d\", table = \"t\","
        " columns = concat(jsondecode(file(\"%s\")).common_columns, cols) }) })"
    ) % (VIEWS_JSON, TEMPLATE, VIEWS_JSON)
    res = subprocess.run([tf, f"-chdir={tmp_path}", "console"], input=expr, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    rendered = json.loads(json.loads(res.stdout))
    assert set(rendered) == set(definitions["event_views"])
    for event_type, extra in plugin._EVENT_VIEW_DEFS.items():
        ddl = plugin._VIEW_SQL_TEMPLATE.format(
            project="p",
            dataset="d",
            view_name=f"v_x_{event_type.lower()}",
            columns=",\n  ".join(list(plugin._VIEW_COMMON_COLUMNS) + list(extra)),
            table="t",
            event_type=event_type,
        )
        plugin_select = ddl.split(" AS\n", 1)[1]
        body = "\n".join(line for line in rendered[event_type].splitlines() if not line.startswith("--")) + "\n"
        assert body == plugin_select, event_type


def test_module_terraform_test():
    """modules/8_agent_analytics_views/tests: views per existing events table, none before the table exists."""
    tf = _tf_binary()
    if tf is None:
        pytest.skip("terraform not available")
    env = {**os.environ, "TF_IN_AUTOMATION": "1"}
    init = subprocess.run([tf, f"-chdir={MODULE}", "init", "-backend=false", "-input=false", "-no-color"],
                          capture_output=True, text=True, env=env)
    assert init.returncode == 0, init.stdout + init.stderr
    res = subprocess.run([tf, f"-chdir={MODULE}", "test", "-no-color"], capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert "0 failed" in res.stdout, res.stdout


def test_governance_module_wires_the_views():
    main = (GOVERNANCE / "main.tf").read_text(encoding="utf-8")
    block = main[main.index('module "agent_analytics_views"') :]
    block = block[: block.index("\n}\n")]
    assert 'source                = "./modules/8_agent_analytics_views"' in block
    assert "event_tables          = var.agent_event_tables" in block
    # A literal dataset id (not a resource attribute): the module lists the tables at plan time.
    assert 'dataset_id            = "esmeralda_telemetry_logs_${var.environment}"' in block


@pytest.mark.parametrize("unit", UNITS, ids=lambda p: p.parts[-3])
def test_every_agent_that_streams_events_gets_views(unit):
    """Each agent whose plugin skips view creation is listed in agent_event_tables (dev and prd)."""
    hcl = unit.read_text(encoding="utf-8")
    m = re.search(r"^\s*agent_event_tables\s*=\s*\[([^\]]*)\]", hcl, re.M)
    assert m, f"{unit}: agent_event_tables missing"
    tables = re.findall(r'"([^"]+)"', m.group(1))
    agents_with_plugin = sorted(
        p.parents[1].name
        for p in (REPO_ROOT / "apps/agents").glob("*/plugins/bq_analytics.py")
    )
    assert agents_with_plugin, "no agent runs the BigQuery Agent Analytics plugin"
    # EVENTS_TABLE_ID in the agent modules: <agent name with underscores>_events.
    assert sorted(tables) == sorted(f"{a.replace('-', '_')}_events" for a in agents_with_plugin)


def test_agents_never_create_views_at_startup():
    """Plugin set-ups pass create_views=False (view DDL needs bigquery.jobs.create in the governance project)."""
    for path in (REPO_ROOT / "apps/agents").glob("*/plugins/bq_analytics.py"):
        source = path.read_text(encoding="utf-8")
        assert "create_views=False" in source, path
        assert "create_eval_views=True" not in source, path
