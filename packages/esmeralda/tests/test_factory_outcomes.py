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

"""Offline unit tests for ``esmeralda factory outcomes`` (GitHub parsing, BQ sync, CLI & scheduled mode)."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

import httpx
import pytest

from esmeralda import cli
from esmeralda.ops import factory_outcomes as fo

UPSTREAM = "example-org/esmeralda"
FORK = "example-fork/esmeralda"
FIXED_NOW = dt.datetime(2026, 12, 3, 7, 0, 0, tzinfo=dt.timezone.utc)


class FakeCredentials:
    token = "synthetic-bq-token"
    valid = True

    def refresh(self, _request: Any) -> None:
        return None


# ── issue reference & label extraction ────────────────────────────────────────────────────────


def test_extract_issue_references_handles_keywords_urls_branches_and_excludes_self() -> None:
    # Upstream PR referencing multiple issues via keywords, cross-repo URL, and branch name.
    refs = fo.extract_issue_references(
        title="feat: add SLO monitoring (#150)",
        body=(
            "Closes #150\n"
            "Refs example-org/esmeralda#151\n"
            "See https://github.com/example-org/esmeralda/issues/152\n"
            "Unrelated repo: other-org/other#999\n"
            "Depends on #318"
        ),
        head_ref="scion/esmeralda-builder-150",
        upstream_repo=UPSTREAM,
        same_repo=True,
        exclude_number=322,
    )
    assert refs == {150, 151, 152}
    # Self-number in title is excluded on same-repo PRs.
    assert fo.extract_issue_references(
        title="chore: bump deps (#322)",
        body="",
        upstream_repo=UPSTREAM,
        same_repo=True,
        exclude_number=322,
    ) == set()


def test_extract_issue_references_on_fork_pr() -> None:
    refs = fo.extract_issue_references(
        title="Draft: implement monitoring config",
        body="Fixes example-org/esmeralda#150 and addresses #155",
        head_ref="scion/builder-150-slice1",
        upstream_repo=UPSTREAM,
        same_repo=False,
    )
    assert refs == {150, 155}


def test_extract_issue_size_from_labels() -> None:
    assert fo.extract_issue_size([{"name": "enhancement"}, {"name": "size/M"}]) == "size/M"
    assert fo.extract_issue_size(["Size:L"]) == "size/L"
    assert fo.extract_issue_size([{"name": "bug"}]) is None


def test_validate_repo_slug() -> None:
    assert fo.validate_repo_slug(" google/esmeralda/ ") == "google/esmeralda"
    with pytest.raises(ValueError, match="owner/name"):
        fo.validate_repo_slug("not-a-repo")


# ── GitHub REST client & pagination ───────────────────────────────────────────────────────────


def test_github_client_paginates_and_never_leaks_token() -> None:
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization"))
        if str(request.url).endswith("page=2"):
            return httpx.Response(200, json=[{"number": 2, "title": "PR 2"}])
        return httpx.Response(
            200,
            json=[{"number": 1, "title": "PR 1"}],
            headers={"Link": f'<https://api.github.com/repos/{UPSTREAM}/pulls?page=2>; rel="next"'},
        )

    gh = fo.GitHubClient(token="synthetic-gh-secret", transport=httpx.MockTransport(handler))
    assert "synthetic-gh-secret" not in repr(gh)
    pulls = gh.list_pulls(UPSTREAM)
    assert [p["number"] for p in pulls] == [1, 2]
    assert seen_auth == ["Bearer synthetic-gh-secret", "Bearer synthetic-gh-secret"]


def test_github_client_handles_404_pr_as_issue_and_errors_without_token_leak() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/issues/999"):
            return httpx.Response(404, json={"message": "Not Found"})
        if path.endswith("/issues/322"):
            return httpx.Response(200, json={"number": 322, "title": "A PR", "pull_request": {}})
        return httpx.Response(403, json={"message": "API rate limit exceeded"})

    gh = fo.GitHubClient(token="synthetic-gh-secret", transport=httpx.MockTransport(handler))
    assert gh.fetch_issue(UPSTREAM, 999) is None
    assert gh.fetch_issue(UPSTREAM, 322) is None
    with pytest.raises(RuntimeError, match="API rate limit exceeded") as exc_info:
        gh.fetch_issue(UPSTREAM, 150)
    assert "synthetic-gh-secret" not in str(exc_info.value)


# ── outcome collection & attempt counting ─────────────────────────────────────────────────────


def test_collect_outcomes_combines_usage_fork_prs_and_upstream_prs() -> None:
    upstream_prs = [
        {
            "number": 322,
            "title": "feat: add entry-point SLO monitoring (#150)",
            "body": "Closes #150",
            "head": {"ref": "scion/builder-150"},
            "created_at": "2026-12-02T15:00:00Z",
            "merged_at": "2026-12-02T16:30:00Z",
            "labels": [],
        },
        {
            "number": 330,
            "title": "wip: draft for #201",
            "body": "Refs #201",
            "head": {"ref": "scion/builder-201"},
            "created_at": "2026-12-03T01:00:00Z",
            "merged_at": None,  # unmerged upstream PR must not mark issue resolved
            "labels": [],
        },
        {
            "number": 331,
            "title": "docs: unrelated human PR",
            "body": "Closes #400",
            "head": {"ref": "docs/typo"},
            "created_at": "2026-12-03T02:00:00Z",
            "merged_at": "2026-12-03T02:10:00Z",
            "labels": [],
        },
    ]
    fork_prs = [
        {
            "number": 1,
            "title": "feat: monitoring config for #150",
            "body": f"Closes {UPSTREAM}#150",
            "head": {"ref": "scion/builder-150"},
            "created_at": "2026-12-02T14:00:00Z",
        },
        {
            "number": 2,
            "title": "attempt 1 for #201",
            "body": f"Refs {UPSTREAM}#201",
            "head": {"ref": "scion/builder-201-a1"},
            "created_at": "2026-12-02T20:00:00Z",
        },
        {
            "number": 3,
            "title": "attempt 2 for #201",
            "body": f"Refs {UPSTREAM}#201",
            "head": {"ref": "scion/builder-201-a2"},
            "created_at": "2026-12-03T00:30:00Z",
        },
    ]
    issues = {
        150: {
            "number": 150,
            "title": "Add entry-point SLO monitoring",
            "state": "closed",
            "state_reason": "completed",
            "closed_at": "2026-12-02T16:31:00Z",
            "labels": [{"name": "size/M"}],
        },
        201: {
            "number": 201,
            "title": "Refactor retry helper",
            "state": "open",
            "labels": [{"name": "size/S"}],
        },
        202: {
            "number": 202,
            "title": "Duplicate request closed as not planned",
            "state": "closed",
            "state_reason": "not_planned",
            "closed_at": "2026-12-02T18:00:00Z",
            "labels": [],
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/repos/{UPSTREAM}/pulls":
            return httpx.Response(200, json=upstream_prs)
        if path == f"/repos/{FORK}/pulls":
            return httpx.Response(200, json=fork_prs)
        for num, payload in issues.items():
            if path == f"/repos/{UPSTREAM}/issues/{num}":
                return httpx.Response(200, json=payload)
        return httpx.Response(404, json={"message": "Not Found"})

    gh = fo.GitHubClient(transport=httpx.MockTransport(handler))
    usage = {
        150: {"team": "esmeralda-contributors", "root_runs": 2},  # 1 failed + 1 succeeded
        202: {"team": "esmeralda-contributors", "root_runs": 1},
    }
    outcomes = fo.collect_outcomes(
        UPSTREAM,
        github=gh,
        fork_repo=FORK,
        usage_issues=usage,
        default_team="platform",
        now=FIXED_NOW,
    )
    by_num = {o.issue_number: o for o in outcomes}
    assert set(by_num) == {150, 201, 202}  # unrelated human #400 excluded

    o150 = by_num[150]
    assert o150.resolved is True
    assert o150.resolved_at == "2026-12-02T16:30:00Z"  # merged_at wins over closed_at
    assert o150.first_pr_at == "2026-12-02T14:00:00Z"  # fork PR created earlier than upstream PR
    assert o150.fork_pr_numbers == (1,)
    assert o150.upstream_pr_numbers == (322,)
    assert o150.attempts == 2  # max(usage root_runs=2, len(fork_prs)=1)
    assert o150.team == "esmeralda-contributors"
    assert o150.issue_size == "size/M"
    assert o150.synced_at == "2026-12-03T07:00:00Z"

    o201 = by_num[201]
    assert o201.resolved is False
    assert o201.resolved_at is None
    assert o201.fork_pr_numbers == (2, 3)
    assert o201.upstream_pr_numbers == ()
    assert o201.attempts == 2  # 2 fork PRs
    assert o201.team == "platform"  # default_team fallback

    o202 = by_num[202]
    assert o202.issue_state == "closed"
    assert o202.resolved is False  # closed as not_planned without merged PR
    assert o202.attempts == 1


# ── BigQuery REST query & MERGE upsert ────────────────────────────────────────────────────────


def test_query_usage_issues_parses_bq_response() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "jobComplete": True,
                "schema": {
                    "fields": [
                        {"name": "issue_number"},
                        {"name": "team"},
                        {"name": "root_runs"},
                    ]
                },
                "rows": [
                    {"f": [{"v": "150"}, {"v": "esmeralda-contributors"}, {"v": "2"}]},
                    {"f": [{"v": "205"}, {"v": None}, {"v": "1"}]},
                ],
            },
        )

    res = fo.query_usage_issues(
        "gov-project",
        "esmeralda_telemetry_logs_dev",
        lookback_days=30,
        credentials=FakeCredentials(),
        transport=httpx.MockTransport(handler),
    )
    assert res == {
        150: {"team": "esmeralda-contributors", "root_runs": 2},
        205: {"team": None, "root_runs": 1},
    }
    assert captured[0]["queryParameters"][0]["parameterValue"]["value"] == "30"


def test_upsert_outcomes_sends_parameterized_merge_and_skips_empty() -> None:
    assert fo.upsert_outcomes("gov-project", "ds", [], credentials=FakeCredentials()) == {
        "written": 0,
        "skipped": True,
    }

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(200, json={"jobComplete": True, "numDmlAffectedRows": "1"})

    outcome = fo.IssueOutcome(
        repo=UPSTREAM,
        issue_number=150,
        issue_title='Title with "quotes" and `backticks`',
        issue_state="closed",
        fork_pr_numbers=(1,),
        upstream_pr_numbers=(322,),
        resolved=True,
        resolved_at="2026-12-02T16:30:00Z",
        first_pr_at="2026-12-02T14:00:00Z",
        issue_size="size/M",
        attempts=2,
        synced_at="2026-12-03T07:00:00Z",
        team="esmeralda-contributors",
        source="github_sync",
    )
    res = fo.upsert_outcomes(
        "gov-project",
        "esmeralda_telemetry_logs_dev",
        [outcome],
        credentials=FakeCredentials(),
        transport=httpx.MockTransport(handler),
    )
    assert res == {"written": 1, "skipped": False, "num_dml_affected_rows": 1}
    body = captured[0]
    assert "MERGE `gov-project.esmeralda_telemetry_logs_dev.factory_issue_outcomes`" in body["query"]
    assert body["parameterMode"] == "NAMED"
    rows_param = json.loads(body["queryParameters"][0]["parameterValue"]["value"])
    assert rows_param[0]["issue_number"] == 150
    assert rows_param[0]["upstream_pr_numbers"] == [322]


# ── scheduled mode & CLI ──────────────────────────────────────────────────────────────────────


def test_scheduled_config_validation() -> None:
    env = {
        fo.ENV_VAR: "dev",
        fo.GOVERNANCE_PROJECT_VAR: "gov-project",
        fo.REPO_VAR: UPSTREAM,
        fo.FORK_REPO_VAR: FORK,
        fo.LOOKBACK_DAYS_VAR: "45",
    }
    cfg = fo.scheduled_config(env)
    assert (cfg.env, cfg.governance_project, cfg.dataset, cfg.repo, cfg.fork_repo, cfg.lookback_days) == (
        "dev",
        "gov-project",
        "esmeralda_telemetry_logs_dev",
        UPSTREAM,
        FORK,
        45,
    )
    with pytest.raises(ValueError, match=fo.REPO_VAR):
        fo.scheduled_config({fo.ENV_VAR: "dev", fo.GOVERNANCE_PROJECT_VAR: "gov-project"})
    with pytest.raises(ValueError, match="positive integer"):
        fo.scheduled_config({**env, fo.LOOKBACK_DAYS_VAR: "0"})


def test_run_scheduled_logs_ok_and_failure() -> None:
    env = {
        fo.ENV_VAR: "dev",
        fo.GOVERNANCE_PROJECT_VAR: "gov-project",
        fo.REPO_VAR: UPSTREAM,
    }
    lines: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/issues/150"):
            return httpx.Response(
                200,
                json={"number": 150, "title": "SLO", "state": "closed", "closed_at": "2026-12-02T16:30:00Z"},
            )
        return httpx.Response(404)

    code, result = fo.run_scheduled(
        env,
        github_factory=lambda _tok: fo.GitHubClient(transport=httpx.MockTransport(handler)),
        query_usage=lambda *_a, **_k: {150: {"team": "esmeralda-contributors", "root_runs": 2}},
        upsert=lambda _p, _d, items: {"written": len(items), "skipped": False},
        emit=lines.append,
    )
    assert code == 0 and result is not None and result["written"] == 1
    entry = json.loads(lines[-1])
    assert entry["severity"] == "INFO" and entry["message"].startswith(fo.MARKER_OK)
    assert entry["issues"] == 1 and entry["resolved"] == 1

    # Failure emits one ERROR log line and exits 2.
    err_lines: list[str] = []

    def broken(*_a: Any, **_k: Any) -> dict:
        raise RuntimeError("BigQuery unavailable")

    code, result = fo.run_scheduled(env, query_usage=broken, emit=err_lines.append)
    assert (code, result) == (2, None)
    err_entry = json.loads(err_lines[-1])
    assert err_entry["severity"] == "ERROR" and err_entry["message"].startswith(fo.MARKER_FAILED)
    assert "BigQuery unavailable" in err_entry["error"]


def test_cli_outcomes_dry_run_and_scheduled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ESMERALDA_ENV_FILE", str(tmp_path / "absent"))
    monkeypatch.chdir(tmp_path)

    sample_outcome = fo.IssueOutcome(
        repo=UPSTREAM,
        issue_number=150,
        issue_title="Monitoring SLO",
        issue_state="closed",
        fork_pr_numbers=(1,),
        upstream_pr_numbers=(322,),
        resolved=True,
        resolved_at="2026-12-02T16:30:00Z",
        attempts=2,
        synced_at="2026-12-03T07:00:00Z",
        team="esmeralda-contributors",
    )
    monkeypatch.setattr(fo, "collect_outcomes", lambda *_a, **_k: [sample_outcome])

    # Dry-run with JSON works offline without Terraform state.
    code = cli.main(["factory", "outcomes", "--env", "dev", "--repo", UPSTREAM, "--dry-run", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True and payload["written"] == 0 and payload["resolved"] == 1
    assert payload["outcomes"][0]["issue_number"] == 150

    # Dry-run human table formatting.
    code = cli.main(["factory", "outcomes", "--env", "dev", "--repo", UPSTREAM, "--dry-run"])
    assert code == 0
    out = capsys.readouterr().out
    assert "#150" in out and "#322" in out and "dry run" in out

    # Scheduled mode needs no checkout.
    monkeypatch.setenv(fo.ENV_VAR, "dev")
    monkeypatch.setenv(fo.GOVERNANCE_PROJECT_VAR, "gov-project")
    monkeypatch.setenv(fo.REPO_VAR, UPSTREAM)
    monkeypatch.setattr(fo, "query_usage_issues", lambda *_a, **_k: {})
    monkeypatch.setattr(fo, "upsert_outcomes", lambda _p, _d, items: {"written": len(items), "skipped": False})
    code = cli.main(["factory", "outcomes", "--scheduled"])
    assert code == 0
    log_line = json.loads(capsys.readouterr().out.strip())
    assert log_line["severity"] == "INFO" and log_line["message"].startswith(fo.MARKER_OK)
