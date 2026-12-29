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

import importlib.util
import json
import socket
import ssl
from pathlib import Path
from unittest.mock import Mock, call

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "entrypoint_probe", ROOT / "infrastructure/modules/5-workloads/test-vm/entrypoint_probe.py"
)
entrypoint_probe = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(entrypoint_probe)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "hostnames": ["entrypoint.example.test", "entrypoint-probe.entrypoint.example.test"],
                "expected_ip": "192.0.2.10",
                "project_id": "test-project",
                "metric_type": "custom.googleapis.com/esmeralda/entrypoint_probe_success",
            }
        )
    )
    return path


@pytest.mark.parametrize("address", ["192.0.2.10", "192.0.2.11"])
def test_probe_checks_peer_and_verifies_tls(monkeypatch, address):
    ca_context = Mock()
    make_context = Mock(return_value=ca_context)
    connection = Mock()
    connection.sock.getpeername.return_value = (address, 443)
    connect = Mock(return_value=connection)
    monkeypatch.setattr(entrypoint_probe.ssl, "create_default_context", make_context)
    monkeypatch.setattr(entrypoint_probe.http.client, "HTTPSConnection", connect)

    if address == "192.0.2.10":
        entrypoint_probe.probe("entrypoint.example.test", "192.0.2.10", "ca.pem")
    else:
        with pytest.raises(RuntimeError, match="expected entry point IP"):
            entrypoint_probe.probe("entrypoint.example.test", "192.0.2.10", "ca.pem")

    make_context.assert_called_once_with(cafile="ca.pem")
    connect.assert_called_once_with("entrypoint.example.test", context=ca_context, timeout=10)
    connection.connect.assert_called_once()
    connection.request.assert_not_called()
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "error", [None, socket.gaierror("DNS failure"), ssl.SSLCertVerificationError("bad certificate")]
)
def test_run_reports_health_without_application_requests(monkeypatch, config, error):
    report = Mock()
    check = Mock(side_effect=error)
    monkeypatch.setattr(entrypoint_probe, "probe", check)
    monkeypatch.setattr(entrypoint_probe, "publish", report)

    assert entrypoint_probe.main(str(config), "ca.pem") == (0 if error is None else 1)
    report.assert_called_once_with(
        "test-project", "custom.googleapis.com/esmeralda/entrypoint_probe_success", error is None
    )
    expected_calls = [call("entrypoint.example.test", "192.0.2.10", "ca.pem")]
    if error is None:
        expected_calls.append(call("entrypoint-probe.entrypoint.example.test", "192.0.2.10", "ca.pem"))
    assert check.call_args_list == expected_calls


def test_publish_writes_a_gauge_point(monkeypatch):
    connection = Mock()
    connection.getresponse.return_value.status = 200
    monkeypatch.setattr(entrypoint_probe, "get_access_token", lambda: "test-token")
    monkeypatch.setattr(entrypoint_probe.http.client, "HTTPSConnection", Mock(return_value=connection))

    metric_type = "custom.googleapis.com/esmeralda/entrypoint_probe_success"
    entrypoint_probe.publish("test-project", metric_type, False)

    args, kwargs = connection.request.call_args
    assert args == ("POST", "/v3/projects/test-project/timeSeries")
    (metric,) = json.loads(kwargs["body"])["timeSeries"]
    assert metric["metric"] == {"type": metric_type}
    assert metric["resource"] == {"type": "global", "labels": {"project_id": "test-project"}}
    assert metric["points"][0]["value"] == {"int64Value": "0"}
