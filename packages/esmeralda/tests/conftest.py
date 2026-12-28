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

"""Shared fixtures: ESMERALDA_* isolation and the usage contract (``contracts/usage-event.schema.json``)."""

import json
import os
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from esmeralda.ops import envfile

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = REPO_ROOT / "contracts"
USAGE_SCHEMA_PATH = CONTRACTS / "usage-event.schema.json"


@pytest.fixture(autouse=True)
def _isolate_esmeralda_env(tmp_path, monkeypatch):
    """Never read the developer's ``ESMERALDA_*`` variables or their ~/.config/esmeralda/env.

    ``esmeralda build agents`` runs ``make test`` with the env-file values exported, and an
    ``ESMERALDA_STATE_BUCKET`` would switch every unit to the GCS backend. Tests that need a
    variable set it themselves.
    """
    for name in [n for n in os.environ if n.startswith("ESMERALDA_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv(envfile.ENV_FILE_VAR, str(tmp_path / "no-such-env-file"))


@pytest.fixture(scope="session")
def usage_schema():
    return json.loads(USAGE_SCHEMA_PATH.read_text())


@pytest.fixture(scope="session")
def usage_validator(usage_schema):
    return Draft202012Validator(usage_schema)


@pytest.fixture(scope="session")
def assert_valid_usage(usage_validator):
    """Asserts that a record follows the usage contract, listing every violation."""

    def check(record):
        errors = sorted(usage_validator.iter_errors(record), key=lambda e: list(e.absolute_path))
        assert not errors, "\n".join(f"{list(e.absolute_path)}: {e.message}" for e in errors)
        return record

    return check


@pytest.fixture
def offline_vertex(monkeypatch):
    """A fake Vertex AI project, location and credentials, so no test looks for real ones.

    ``esmeralda serve``'s A2A server builds Vertex AI's ``A2aAgent`` template, which reads the
    default project from ``google.cloud.aiplatform``. Without this the lookup falls back to
    ``google.auth.default()``: it finds a project on a workstation (gcloud config, ADC, a GCE
    metadata server) and fails on a clean CI runner.
    """
    from google.auth.credentials import AnonymousCredentials
    from google.cloud.aiplatform import initializer

    config = initializer.global_config
    monkeypatch.setattr(config, "_project", "test-project")
    monkeypatch.setattr(config, "_location", "us-central1")
    monkeypatch.setattr(config, "_credentials", AnonymousCredentials())
    return config
