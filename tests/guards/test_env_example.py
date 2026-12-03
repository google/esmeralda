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

"""``infrastructure/esmeralda.env.example`` documents every operator ``ESMERALDA_*`` variable.

The example is the single source of truth for the variables a human or an agent must set on the
workstation: every ``get_env("ESMERALDA_...")`` in ``infrastructure/live/`` and every
``ESMERALDA_*`` name the operations CLI (``esmeralda.cli`` and ``esmeralda.ops`` /
``esmeralda.catalog``) reads must appear in it, with placeholders only.
"""

from __future__ import annotations

import pathlib
import re

from test_repo_guards import (
    BILLING_ACCOUNT_ID_RE,
    GOOGLE_EMAIL_RE,
    REAL_PROJECT_ID_RE,
    RESTRICTED_ADDRESS_RE,
)

from esmeralda.ops import envfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
EXAMPLE = REPO_ROOT / envfile.EXAMPLE_FILE
LIVE = REPO_ROOT / "infrastructure/live"
PKG = REPO_ROOT / "packages/esmeralda/src/esmeralda"
CLI_SOURCES = [PKG / "cli.py", *sorted((PKG / "ops").rglob("*.py")), *sorted((PKG / "catalog").rglob("*.py"))]

GET_ENV_RE = re.compile(r'get_env\(\s*"(ESMERALDA_[A-Z0-9_]+)"')
LITERAL_RE = re.compile(r"""["'](ESMERALDA_[A-Z0-9_]+)["']""")
# `KEY=VALUE` lines of the example, commented out (`# KEY=VALUE`) or not.
ENTRY_RE = re.compile(r"^(#\s*)?(ESMERALDA_[A-Z0-9_]+)=(\S*)", re.MULTILINE)

# Names in the CLI sources that operators never set: runtime variables Terraform puts on the
# scheduled Cloud Run jobs, values the factory writes onto hub projects and runs, and log markers.
NOT_OPERATOR_VARS = {
    # factory reconcile / outcomes jobs (set by the factory Terraform units on the Cloud Run jobs)
    "ESMERALDA_ENV": "scheduled job env",
    "ESMERALDA_FACTORY_HUB_URL": "scheduled job env",
    "ESMERALDA_FACTORY_PROJECTS": "scheduled job env",
    "ESMERALDA_GOVERNANCE_PROJECT": "scheduled job env",
    "ESMERALDA_USAGE_DATASET": "scheduled job env",
    "ESMERALDA_OUTCOMES_REPO": "scheduled job env",
    "ESMERALDA_OUTCOMES_FORK_REPO": "scheduled job env",
    "ESMERALDA_OUTCOMES_TEAM": "scheduled job env",
    "ESMERALDA_OUTCOMES_LOOKBACK_DAYS": "scheduled job env",
    # structured log markers, not variables
    "ESMERALDA_FACTORY_RECONCILE_OK": "log marker",
    "ESMERALDA_FACTORY_RECONCILE_DISCREPANCIES": "log marker",
    "ESMERALDA_FACTORY_RECONCILE_FAILED": "log marker",
    "ESMERALDA_FACTORY_OUTCOMES_OK": "log marker",
    "ESMERALDA_FACTORY_OUTCOMES_FAILED": "log marker",
    # written by `esmeralda factory sync/start` onto hub projects and agent runs
    "ESMERALDA_BILLED_TEAM": "hub project env",
    "ESMERALDA_BILLED_COST_CENTER": "hub project env",
    "ESMERALDA_ORIGIN": "agent run label",
    "ESMERALDA_ISSUE": "agent run label",
}

# Documented in the example before the code that reads them lands on main (feature branches).
PENDING_VARS = {
    "ESMERALDA_STATE_BUCKET": "remote GCS Terraform state (root.hcl)",
    "ESMERALDA_UI_IAP_ACCESSORS": "Esmeralda console unit (frontends/esmeralda-ui)",
}

# Literal values allowed in the example besides `<placeholder>` values.
ALLOWED_LITERALS = {"1"}


def _terragrunt_vars() -> set[str]:
    found: set[str] = set()
    for path in LIVE.rglob("*"):
        if ".terragrunt-cache" in path.parts or ".local_states" in path.parts:
            continue
        if path.is_file() and (path.suffix == ".hcl" or path.name == "env.yaml"):
            found.update(GET_ENV_RE.findall(path.read_text(errors="ignore")))
    return found


def _cli_vars() -> set[str]:
    found: set[str] = set()
    for path in CLI_SOURCES:
        found.update(LITERAL_RE.findall(path.read_text(errors="ignore")))
    return found - set(NOT_OPERATOR_VARS)


def _entries() -> dict[str, tuple[bool, str]]:
    """``{name: (commented_out, value)}`` for every ``KEY=VALUE`` line of the example."""
    text = EXAMPLE.read_text()
    return {m.group(2): (bool(m.group(1)), m.group(3)) for m in ENTRY_RE.finditer(text)}


def test_example_exists_where_the_cli_points():
    assert EXAMPLE.is_file(), f"{envfile.EXAMPLE_FILE} is missing (envfile.EXAMPLE_FILE points to it)"


def test_every_terragrunt_variable_is_in_the_example():
    tg = _terragrunt_vars()
    assert "ESMERALDA_BILLING_ACCOUNT" in tg, "parser found no get_env calls"
    missing = sorted(tg - set(_entries()))
    assert not missing, f"get_env() variables missing from {envfile.EXAMPLE_FILE}: {missing}"


def test_every_cli_variable_is_in_the_example():
    cli = _cli_vars()
    assert "ESMERALDA_SCION_HUB_TOKEN" in cli, "parser found no CLI variables"
    missing = sorted(cli - set(_entries()))
    assert not missing, (
        f"ESMERALDA_* variables read by the esmeralda CLI missing from {envfile.EXAMPLE_FILE}: {missing} "
        "(add them, or to NOT_OPERATOR_VARS if operators never set them)"
    )


def test_example_lists_no_unknown_variables():
    known = _terragrunt_vars() | _cli_vars() | set(PENDING_VARS)
    stale = sorted(set(_entries()) - known)
    assert not stale, f"{envfile.EXAMPLE_FILE} lists variables nothing reads: {stale}"


def test_only_the_required_variable_is_active():
    active = sorted(name for name, (commented, _) in _entries().items() if not commented)
    assert active == ["ESMERALDA_BILLING_ACCOUNT"], (
        f"only required variables stay uncommented in the example, found {active}"
    )


def test_example_parses_cleanly_for_the_cli_and_make():
    values, quoted, ignored = envfile.scan(EXAMPLE.read_text())
    assert not quoted, f"quoted values (make keeps the quotes): {quoted}"
    assert not ignored, f"non-ESMERALDA_* keys: {ignored}"
    assert set(values) == {"ESMERALDA_BILLING_ACCOUNT"}


def test_example_holds_placeholders_only():
    text = EXAMPLE.read_text()
    for label, pattern in (
        ("billing account ID", BILLING_ACCOUNT_ID_RE),
        ("suffixed project ID", REAL_PROJECT_ID_RE),
        ("restricted domain/address", RESTRICTED_ADDRESS_RE),
        ("Google email address", GOOGLE_EMAIL_RE),
    ):
        match = pattern.search(text)
        assert not match, f"{envfile.EXAMPLE_FILE}: {label} {match.group(0)!r}"
    assert not re.search(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]", text), "real-looking email address"
    for name, (_, value) in _entries().items():
        assert value in ALLOWED_LITERALS or "<" in value, f"{name}={value!r}: use a <placeholder> value"
        assert not re.fullmatch(r"[0-9-]{6,}", value), f"{name}: real-looking numeric ID"
