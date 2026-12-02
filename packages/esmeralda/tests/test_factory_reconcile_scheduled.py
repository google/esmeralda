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

"""Scheduled ``factory reconcile`` (the daily Cloud Run job) and IAP access as a service account (offline)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import factory, scion_hub
from esmeralda.ops import factory_reconcile as rec

SA = "sa-factory-reconcile-dev@gov-project.iam.gserviceaccount.com"
HUB_URL = "https://scion-hub-iac-iap-proxy-123456789.us-central1.run.app"
PROJECT_ID = "proj-ec"
AGENTS_API = [
    {"id": "root-1", "projectId": PROJECT_ID, "ancestry": ["user-1"],
     "appliedConfig": {"creatorName": "camila.rocha@example.com"}},
    {"id": "child-1", "projectId": PROJECT_ID, "ancestry": ["user-1", "root-1"]},
]
ENVIRON = {
    rec.ENV_VAR: "dev",
    rec.HUB_URL_VAR: HUB_URL,
    rec.GOVERNANCE_PROJECT_VAR: "gov-project",
    rec.PROJECTS_VAR: json.dumps({"esmeralda-contributors": "esmeralda-contributors"}),
    scion_hub.SA_VAR: SA,
}


def usage_row(**overrides: Any) -> dict[str, Any]:
    base = {"billing_team": "esmeralda-contributors", "billing_status": "catalog_checked", "run_origin": "ui",
            "run_initiated_by": "camila.rocha@example.com", "run_root": "root-1", "run_id": "launch-1",
            "run_parent": "", "run_agent": "esmeralda-lead", "run_scion_project": PROJECT_ID, "records": 2}
    base.update(overrides)
    return base


class FakeHub:
    def __init__(self, visible: bool = True) -> None:
        self.visible = visible

    def find_project(self, slug: str) -> dict[str, Any] | None:
        return {"id": PROJECT_ID, "slug": slug} if self.visible else None

    def request(self, method: str, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert (method, path) == ("GET", "/api/v1/agents")
        return {"agents": AGENTS_API if self.visible else []}


def fake_connect(hub: FakeHub, seen: dict[str, Any] | None = None) -> Any:
    @contextmanager
    def connect(hub_url: str, environ: Any) -> Any:
        if seen is not None:
            seen["hub_url"] = hub_url
        yield hub
    return connect


# -- configuration -----------------------------------------------------------------------------


def test_scheduled_config_from_the_environment() -> None:
    cfg = rec.scheduled_config(ENVIRON)
    assert (cfg.env, cfg.hub_url, cfg.governance_project) == ("dev", HUB_URL, "gov-project")
    assert cfg.dataset == "esmeralda_telemetry_logs_dev"
    assert cfg.projects == {"esmeralda-contributors": {"team": "esmeralda-contributors"}}
    assert rec.scheduled_config({**ENVIRON, rec.DATASET_VAR: "other"}).dataset == "other"


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({rec.HUB_URL_VAR: ""}, rec.HUB_URL_VAR),
        ({rec.PROJECTS_VAR: "not json"}, "not JSON"),
        ({rec.PROJECTS_VAR: "{}"}, "non-empty"),
        ({rec.PROJECTS_VAR: json.dumps({"x": ""})}, "non-empty"),
    ],
)
def test_scheduled_config_rejects_missing_or_bad_values(override: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        rec.scheduled_config({**ENVIRON, **override})


# -- run ---------------------------------------------------------------------------------------


def run(hub: FakeHub, rows: list[dict[str, Any]], environ: dict[str, str] | None = None) -> tuple[int, dict, list]:
    lines: list[str] = []
    seen: dict[str, Any] = {}

    def query(project: str, dataset: str, day: str) -> list[dict[str, Any]]:
        seen["query"] = (project, dataset, day)
        return rows

    code, _ = rec.run_scheduled(environ or ENVIRON, "2026-12-01", connect=fake_connect(hub, seen), query=query,
                                emit=lines.append)
    assert len(lines) == 1, "exactly one log line per run"
    return code, seen, [json.loads(line) for line in lines]


def test_a_clean_day_logs_ok_at_info() -> None:
    code, seen, (entry,) = run(FakeHub(), [usage_row()])
    assert code == 0
    assert seen == {"query": ("gov-project", "esmeralda_telemetry_logs_dev", "2026-12-01"), "hub_url": HUB_URL}
    assert entry["severity"] == "INFO" and entry["message"].startswith(rec.MARKER_OK)
    assert entry["usage_records"] == 2 and entry["hub_agents"] == 2


def test_discrepancies_log_a_warning_and_still_exit_zero() -> None:
    rows = [usage_row(run_root="ghost"), usage_row(run_root="ghost", run_id="launch-2"), usage_row(billing_team="cx")]
    code, _, (entry,) = run(FakeHub(), rows)
    assert code == 0  # the check ran; the WARNING entry is the alert (no Cloud Run retry)
    assert entry["severity"] == "WARNING"
    assert entry["message"].startswith(f"{rec.MARKER_DISCREPANCIES} env=dev day=2026-12-01 count=3 ")
    assert entry["checks"] == {"payer_mismatch": 1, "root_unknown": 2}
    assert "checks=payer_mismatch:1,root_unknown:2" in entry["message"]
    assert len(entry["discrepancies"]) == 3 and entry["truncated"] is False


def test_the_logged_discrepancy_list_is_capped() -> None:
    rows = [usage_row(run_root=f"ghost-{i}") for i in range(rec.LOG_DISCREPANCY_LIMIT + 5)]
    _, _, (entry,) = run(FakeHub(), rows)
    assert entry["count"] == rec.LOG_DISCREPANCY_LIMIT + 5
    assert len(entry["discrepancies"]) == rec.LOG_DISCREPANCY_LIMIT and entry["truncated"] is True


def test_projects_the_reconciler_cannot_see_fail_the_run() -> None:
    code, _, (entry,) = run(FakeHub(visible=False), [usage_row()])
    assert code == 2
    assert entry["severity"] == "ERROR" and entry["message"].startswith(rec.MARKER_FAILED)
    assert "esmeralda-contributors" in entry["error"] and "manual steps" in entry["error"]


def test_a_query_or_config_error_fails_the_run_with_one_error_entry() -> None:
    def broken(*_: Any) -> list:
        raise RuntimeError("BigQuery says no")

    lines: list[str] = []
    code, data = rec.run_scheduled(ENVIRON, "2026-12-01", connect=fake_connect(FakeHub()), query=broken,
                                   emit=lines.append)
    assert (code, data) == (2, None)
    (entry,) = [json.loads(line) for line in lines]
    assert entry["severity"] == "ERROR" and "BigQuery says no" in entry["error"]

    code, _ = rec.run_scheduled({rec.ENV_VAR: "dev"}, "2026-12-01", connect=fake_connect(FakeHub()),
                                query=broken, emit=lines.append)
    assert code == 2 and rec.HUB_URL_VAR in json.loads(lines[-1])["error"]


def test_cli_scheduled_needs_no_checkout(monkeypatch: pytest.MonkeyPatch, tmp_path: Any,
                                         capsys: pytest.CaptureFixture[str]) -> None:
    for key, value in ENVIRON.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("ESMERALDA_ENV_FILE", str(tmp_path / "absent"))
    monkeypatch.chdir(tmp_path)  # not a checkout
    monkeypatch.setattr(rec, "query_usage", lambda *a, **k: [usage_row(billing_team="cx")])
    used: dict[str, Any] = {}

    @contextmanager
    def connect(ctx: Any, auth: str, **kwargs: Any) -> Any:
        used.update(auth=auth, hub_url=ctx.hub_url, sa=kwargs["environ"][scion_hub.SA_VAR])
        yield FakeHub()

    monkeypatch.setattr(factory, "connect", connect)
    assert cli.main(["factory", "reconcile", "--scheduled", "--day", "2026-12-01"]) == 0
    entry = json.loads(capsys.readouterr().out.strip())
    assert entry["severity"] == "WARNING" and entry["checks"] == {"payer_mismatch": 1}
    assert used == {"auth": "sa", "hub_url": HUB_URL, "sa": SA}


# -- IAP as a service account ------------------------------------------------------------------


class FakeCredentials:
    token = "synthetic-access-token"
    valid = True


def test_service_account_jwt_is_signed_by_iam_credentials_and_cached() -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append({"url": str(request.url), "auth": request.headers["authorization"],
                      "claims": json.loads(json.loads(request.content)["payload"])})
        return httpx.Response(200, json={"keyId": "k", "signedJwt": "synthetic.signed.jwt"})

    auth = scion_hub.ServiceAccountIapAuth(SA, scion_hub.iap_jwt_audience(HUB_URL), credentials=FakeCredentials(),
                                           http=httpx.Client(transport=httpx.MockTransport(handler)))
    assert auth.headers() == {"Proxy-Authorization": "Bearer synthetic.signed.jwt"}
    assert auth.headers() == {"Proxy-Authorization": "Bearer synthetic.signed.jwt"}
    assert len(calls) == 1, "cached until shortly before it expires"
    (call,) = calls
    assert call["url"] == f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{SA}:signJwt"
    assert call["auth"] == "Bearer synthetic-access-token"
    claims = call["claims"]
    assert claims["iss"] == claims["sub"] == SA
    assert claims["aud"] == f"{HUB_URL}/*"
    assert 0 < claims["exp"] - claims["iat"] <= 3600
    assert "synthetic.signed.jwt" not in repr(auth)


def test_service_account_jwt_errors_never_show_tokens() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "Permission iam.serviceAccounts.signJwt denied"}})

    auth = scion_hub.ServiceAccountIapAuth(SA, f"{HUB_URL}/*", credentials=FakeCredentials(),
                                           http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(scion_hub.HubError, match="signJwt denied") as info:
        auth.headers()
    assert "synthetic-access-token" not in str(info.value)


def test_iap_jwt_audience_covers_every_path_of_the_https_origin() -> None:
    assert scion_hub.iap_jwt_audience(f"{HUB_URL}/") == f"{HUB_URL}/*"
    with pytest.raises(scion_hub.HubError):
        scion_hub.iap_jwt_audience("http://127.0.0.1:8080")


def test_auth_sa_is_chosen_and_connects_to_the_hub_url() -> None:
    assert factory.choose_auth("auto", {scion_hub.SA_VAR: SA}) == "sa"
    assert factory.choose_auth("auto", {scion_hub.SA_VAR: SA, scion_hub.TOKEN_VAR: "t"}) == "tunnel"
    with factory.connect(factory.Context(env="dev", hub_url=HUB_URL), "sa", environ={scion_hub.SA_VAR: SA}) as c:
        assert c.base_url == HUB_URL
        assert isinstance(c._auth, scion_hub.ServiceAccountIapAuth)
        assert c._auth.audience == f"{HUB_URL}/*"
    with pytest.raises(Exception, match=scion_hub.SA_VAR):
        with factory.connect(factory.Context(env="dev", hub_url=HUB_URL), "sa", environ={}):
            pass
