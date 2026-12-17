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

"""Check the private entry point from the test VM and report a binary health metric."""

import http.client
import json
import ssl
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def probe(hostname: str, expected_ip: str, ca_file: str) -> None:
    """Use normal DNS, verify TLS with the internal CA, and check the responding IP."""
    context = ssl.create_default_context(cafile=ca_file)
    with closing(http.client.HTTPSConnection(hostname, context=context, timeout=10)) as connection:
        connection.connect()
        address = connection.sock.getpeername()[0]
        if address != expected_ip:
            raise RuntimeError("Private DNS did not resolve to the expected entry point IP")


def get_access_token() -> str:
    with closing(http.client.HTTPConnection("metadata.google.internal", timeout=5)) as connection:
        connection.request(
            "GET",
            "/computeMetadata/v1/instance/service-accounts/default/token",
            headers={"Metadata-Flavor": "Google"},
        )
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"VM metadata returned HTTP {response.status}")
        return json.load(response)["access_token"]


def publish(project_id: str, metric_type: str, healthy: bool) -> None:
    point = {
        "metric": {"type": metric_type},
        "resource": {"type": "global", "labels": {"project_id": project_id}},
        "points": [
            {
                "interval": {"endTime": datetime.now(timezone.utc).isoformat()},
                "value": {"int64Value": "1" if healthy else "0"},
            }
        ],
    }
    token = get_access_token()
    with closing(http.client.HTTPSConnection("monitoring.googleapis.com", timeout=10)) as connection:
        connection.request(
            "POST",
            f"/v3/projects/{project_id}/timeSeries",
            body=json.dumps({"timeSeries": [point]}),
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        status = connection.getresponse().status
        if not 200 <= status < 300:
            raise RuntimeError(f"Cloud Monitoring returned HTTP {status}")


def main(config_path: str, ca_file: str) -> int:
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    healthy = True
    try:
        for hostname in config["hostnames"]:
            probe(hostname, config["expected_ip"], ca_file)
    except (OSError, RuntimeError) as error:
        print(f"Entry point probe failed for {hostname}: {error}", file=sys.stderr)
        healthy = False

    publish(config["project_id"], config["metric_type"], healthy)
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
