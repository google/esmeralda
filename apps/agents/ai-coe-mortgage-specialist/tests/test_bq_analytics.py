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

"""The BigQuery Agent Analytics plugin only writes rows: no view DDL (query jobs) at startup."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from plugins import bq_analytics


class _Config:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _Plugin:
    def __init__(self, **kwargs):
        self.kwargs = kwargs


@pytest.fixture
def plugin_env(monkeypatch):
    monkeypatch.setattr(bq_analytics, "BigQueryLoggerConfig", _Config)
    monkeypatch.setattr(bq_analytics, "BigQueryAgentAnalyticsPlugin", _Plugin)
    monkeypatch.setattr(bq_analytics.google.auth, "default", MagicMock(return_value=(None, "agent-project")))
    monkeypatch.setenv("EVENTS_PROJECT_ID", "governance-project")
    monkeypatch.setenv("EVENTS_DATASET_ID", "esmeralda_telemetry_logs_test")
    monkeypatch.setenv("EVENTS_TABLE_ID", "ai_coe_mortgage_specialist_events")


def test_plugin_is_created_without_analytics_views(plugin_env):
    plugin = bq_analytics.create_bq_plugin()

    assert isinstance(plugin, _Plugin)
    # The views are created by layer 4 Terraform; creating them here needs bigquery.jobs.create.
    assert plugin.kwargs["config"].kwargs["create_views"] is False
    assert plugin.kwargs["config"].kwargs.get("create_eval_views", False) is False
    assert plugin.kwargs["project_id"] == "governance-project"
    assert plugin.kwargs["dataset_id"] == "esmeralda_telemetry_logs_test"
    assert plugin.kwargs["table_id"] == "ai_coe_mortgage_specialist_events"


def test_no_plugin_without_events_table(plugin_env, monkeypatch):
    monkeypatch.delenv("EVENTS_TABLE_ID")
    assert bq_analytics.create_bq_plugin() is None
