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

"""``esmeralda factory outcomes``: sync GitHub issue resolution outcomes into BigQuery.

Joins GitHub issue and pull request state (upstream repository + optional fork repository) with
historical agent factory runs in ``usage_events`` (``run_issue`` / ``run_root``) and idempotently
upserts one row per ``(repo, issue_number)`` into ``factory_issue_outcomes`` so
``vw_factory_cost_per_issue`` and ``vw_factory_cost_per_issue_monthly`` can report total cost across
all attempts (including failed attempts) and cost per resolved issue.

Authentication:
* GitHub: optional ``GITHUB_TOKEN`` (or ``GH_TOKEN``) environment variable; public repositories work
  unauthenticated (subject to GitHub's anonymous rate limits). Tokens are never logged or printed.
* BigQuery: Application Default Credentials via BigQuery REST ``jobs.query`` (read-only for
  ``--dry-run``, read/write for ``MERGE`` into ``factory_issue_outcomes``).

Scheduled run (``--scheduled``, the daily Cloud Run job of layer-5 unit ``factories/scion-outcomes``):
no checkout and no Terraform state. Configuration comes from ``ESMERALDA_*`` environment variables
(:func:`scheduled_config`), and the run emits one structured JSON log line on stdout: ``INFO`` with
:data:`MARKER_OK` on success (exit 0), or ``ERROR`` with :data:`MARKER_FAILED` on failure (exit 2).
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

DEFAULT_REPO = "google/esmeralda"
DEFAULT_LOOKBACK_DAYS = 90
GITHUB_API_BASE = "https://api.github.com"

# Log markers matched by layer-5 alert policies (factories/scion-outcomes); keep them in sync.
MARKER_OK = "ESMERALDA_FACTORY_OUTCOMES_OK"
MARKER_FAILED = "ESMERALDA_FACTORY_OUTCOMES_FAILED"

ENV_VAR = "ESMERALDA_ENV"
GOVERNANCE_PROJECT_VAR = "ESMERALDA_GOVERNANCE_PROJECT"
DATASET_VAR = "ESMERALDA_USAGE_DATASET"
REPO_VAR = "ESMERALDA_OUTCOMES_REPO"
FORK_REPO_VAR = "ESMERALDA_OUTCOMES_FORK_REPO"
TEAM_VAR = "ESMERALDA_OUTCOMES_TEAM"
LOOKBACK_DAYS_VAR = "ESMERALDA_OUTCOMES_LOOKBACK_DAYS"
GITHUB_TOKEN_VARS = ("GITHUB_TOKEN", "GH_TOKEN")

REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')
SIZE_LABEL_RE = re.compile(r"^size[/:](.+)$", re.IGNORECASE)
BRANCH_ISSUE_RE = re.compile(r"(?:^|/)scion/[a-z0-9-]+-(\d+)(?:$|[-/])|(?:^|/)issue-(\d+)(?:$|[-/])", re.IGNORECASE)
TITLE_HASH_RE = re.compile(r"(?<![A-Za-z0-9_/-])#(\d+)\b")
KEYWORD_REF_RE = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|ref(?:erence)?s?|issue|addresses|part\s+of)\s*:?\s*"
    r"(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)\b",
    re.IGNORECASE,
)

FACTORY_LABELS = frozenset({"scion", "agent-factory", "factory"})

USAGE_ISSUES_SQL = """
SELECT
  SAFE_CAST(REGEXP_EXTRACT(run_issue, r'([0-9]+)$') AS INT64) AS issue_number,
  ARRAY_AGG(
    DISTINCT NULLIF(billing_team, '') IGNORE NULLS
    ORDER BY NULLIF(billing_team, '') LIMIT 1
  )[SAFE_OFFSET(0)] AS team,
  COUNT(DISTINCT COALESCE(NULLIF(run_root, ''), NULLIF(run_id, ''), record_id)) AS root_runs
FROM `{project}.{dataset}.usage_events`
WHERE timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @lookback_days DAY)
  AND event = 'llm.call'
  AND run_issue IS NOT NULL
  AND REGEXP_CONTAINS(run_issue, r'[0-9]+$')
GROUP BY issue_number
HAVING issue_number IS NOT NULL
ORDER BY issue_number
"""

UPSERT_OUTCOMES_SQL = """
MERGE `{project}.{dataset}.factory_issue_outcomes` AS t
USING (
  SELECT
    JSON_VALUE(r, '$.repo') AS repo,
    CAST(JSON_VALUE(r, '$.issue_number') AS INT64) AS issue_number,
    JSON_VALUE(r, '$.issue_title') AS issue_title,
    JSON_VALUE(r, '$.issue_state') AS issue_state,
    ARRAY(
      SELECT CAST(x AS INT64) FROM UNNEST(JSON_VALUE_ARRAY(r, '$.fork_pr_numbers')) AS x
    ) AS fork_pr_numbers,
    ARRAY(
      SELECT CAST(x AS INT64) FROM UNNEST(JSON_VALUE_ARRAY(r, '$.upstream_pr_numbers')) AS x
    ) AS upstream_pr_numbers,
    CAST(JSON_VALUE(r, '$.resolved') AS BOOL) AS resolved,
    SAFE_CAST(JSON_VALUE(r, '$.resolved_at') AS TIMESTAMP) AS resolved_at,
    SAFE_CAST(JSON_VALUE(r, '$.first_pr_at') AS TIMESTAMP) AS first_pr_at,
    JSON_VALUE(r, '$.issue_size') AS issue_size,
    CAST(JSON_VALUE(r, '$.attempts') AS INT64) AS attempts,
    CAST(JSON_VALUE(r, '$.synced_at') AS TIMESTAMP) AS synced_at,
    JSON_VALUE(r, '$.team') AS team,
    JSON_VALUE(r, '$.source') AS source
  FROM UNNEST(JSON_QUERY_ARRAY(PARSE_JSON(@rows_json))) AS r
) AS s
ON t.repo = s.repo AND t.issue_number = s.issue_number
WHEN MATCHED THEN UPDATE SET
  issue_title = s.issue_title,
  issue_state = s.issue_state,
  fork_pr_numbers = s.fork_pr_numbers,
  upstream_pr_numbers = s.upstream_pr_numbers,
  resolved = s.resolved,
  resolved_at = s.resolved_at,
  first_pr_at = s.first_pr_at,
  issue_size = s.issue_size,
  attempts = s.attempts,
  synced_at = s.synced_at,
  team = COALESCE(s.team, t.team),
  source = s.source
WHEN NOT MATCHED THEN INSERT (
  repo, issue_number, issue_title, issue_state, fork_pr_numbers, upstream_pr_numbers,
  resolved, resolved_at, first_pr_at, issue_size, attempts, synced_at, team, source
) VALUES (
  s.repo, s.issue_number, s.issue_title, s.issue_state, s.fork_pr_numbers, s.upstream_pr_numbers,
  s.resolved, s.resolved_at, s.first_pr_at, s.issue_size, s.attempts, s.synced_at, s.team, s.source
)
"""


@dataclass(frozen=True)
class IssueOutcome:
    """One row of BigQuery ``factory_issue_outcomes``."""

    repo: str
    issue_number: int
    issue_title: str | None
    issue_state: str
    fork_pr_numbers: tuple[int, ...] = ()
    upstream_pr_numbers: tuple[int, ...] = ()
    resolved: bool = False
    resolved_at: str | None = None
    first_pr_at: str | None = None
    issue_size: str | None = None
    attempts: int = 0
    synced_at: str = ""
    team: str | None = None
    source: str = "github_sync"

    def to_row(self) -> dict[str, Any]:
        row = asdict(self)
        row["fork_pr_numbers"] = list(self.fork_pr_numbers)
        row["upstream_pr_numbers"] = list(self.upstream_pr_numbers)
        return row


def validate_repo_slug(slug: str) -> str:
    cleaned = slug.strip().strip("/")
    if not REPO_SLUG_RE.fullmatch(cleaned):
        raise ValueError(f"invalid GitHub repository {slug!r}: expected 'owner/name'")
    return cleaned


def github_token(environ: Mapping[str, str] | None = None) -> str | None:
    if environ is None:
        return None
    for name in GITHUB_TOKEN_VARS:
        value = environ.get(name, "").strip()
        if value:
            return value
    return None


def utc_now_iso(now: dt.datetime | None = None) -> str:
    ts = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    return ts.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def extract_issue_size(labels: Iterable[Any]) -> str | None:
    """Return a normalized size label (e.g. ``size/M``) from GitHub issue labels, or None."""
    for label in labels or ():
        name = label.get("name", "") if isinstance(label, Mapping) else str(label)
        match = SIZE_LABEL_RE.match(name.strip())
        if match:
            return f"size/{match.group(1).strip()}"
    return None


def extract_issue_references(
    *,
    title: str = "",
    body: str = "",
    head_ref: str = "",
    upstream_repo: str = "",
    same_repo: bool = True,
    exclude_number: int | None = None,
) -> set[int]:
    """Extract referenced upstream issue numbers from a pull request's title, body and head branch."""
    found: set[int] = set()
    combined = f"{title or ''}\n{body or ''}"
    repo_norm = upstream_repo.strip().lower()

    if repo_norm:
        escaped = re.escape(repo_norm)
        for pattern in (
            rf"https?://github\.com/{escaped}/issues/(\d+)\b",
            rf"(?<![A-Za-z0-9_.-]){escaped}#(\d+)\b",
        ):
            for match in re.finditer(pattern, combined, re.IGNORECASE):
                found.add(int(match.group(1)))

    for match in KEYWORD_REF_RE.finditer(combined):
        explicit_repo = (match.group(1) or "").lower()
        if explicit_repo and repo_norm and explicit_repo != repo_norm:
            continue
        found.add(int(match.group(2)))

    if same_repo and title:
        for match in TITLE_HASH_RE.finditer(title):
            found.add(int(match.group(1)))

    if head_ref:
        for match in BRANCH_ISSUE_RE.finditer(head_ref):
            num = match.group(1) or match.group(2)
            if num:
                found.add(int(num))

    if exclude_number is not None and same_repo:
        found.discard(exclude_number)
    return {n for n in found if n > 0}


def _is_factory_pr(pr: Mapping[str, Any]) -> bool:
    head_ref = str((pr.get("head") or {}).get("ref") or "")
    if head_ref.lower().startswith("scion/"):
        return True
    labels = {
        (lbl.get("name", "") if isinstance(lbl, Mapping) else str(lbl)).strip().lower()
        for lbl in (pr.get("labels") or ())
    }
    return bool(labels & FACTORY_LABELS)


def _earliest_timestamp(values: Iterable[str | None]) -> str | None:
    cleaned = sorted(v.strip() for v in values if isinstance(v, str) and v.strip())
    return cleaned[0] if cleaned else None


# ------------------------------------------------------------------------------------------
# GitHub REST client
# ------------------------------------------------------------------------------------------


class GitHubClient:
    """Minimal read-only GitHub REST API client using ``httpx`` (never logs or exposes tokens)."""

    def __init__(
        self,
        *,
        token: str | None = None,
        api_base: str = GITHUB_API_BASE,
        transport: Any = None,
        timeout: float = 30.0,
    ) -> None:
        self._token = token.strip() if token else None
        self._api_base = api_base.rstrip("/")
        self._transport = transport
        self._timeout = timeout

    def __repr__(self) -> str:
        auth = "token=<redacted>" if self._token else "unauthenticated"
        return f"GitHubClient(api_base={self._api_base!r}, {auth})"

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "esmeralda-factory-outcomes",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _get(self, url: str, params: Mapping[str, Any] | None = None) -> tuple[int, Any, str | None]:
        import httpx

        with httpx.Client(transport=self._transport, timeout=self._timeout) as client:
            resp = client.get(url, params=params, headers=self._headers())
        if resp.status_code == 404:
            return 404, None, None
        if resp.status_code >= 400:
            detail = ""
            try:
                body = resp.json()
                if isinstance(body, Mapping):
                    detail = str(body.get("message") or "")
            except ValueError:
                detail = resp.text[:200]
            raise RuntimeError(f"GitHub API HTTP {resp.status_code} for {url}: {detail}".strip())
        next_match = NEXT_LINK_RE.search(resp.headers.get("link", ""))
        next_url = next_match.group(1) if next_match else None
        return resp.status_code, resp.json(), next_url

    def fetch_issue(self, repo: str, issue_number: int) -> dict[str, Any] | None:
        slug = validate_repo_slug(repo)
        status, data, _ = self._get(f"{self._api_base}/repos/{slug}/issues/{issue_number}")
        if status == 404 or not isinstance(data, dict):
            return None
        if "pull_request" in data:
            return None
        return data

    def list_pulls(self, repo: str, *, state: str = "all", max_pages: int = 5) -> list[dict[str, Any]]:
        slug = validate_repo_slug(repo)
        pulls: list[dict[str, Any]] = []
        url: str | None = f"{self._api_base}/repos/{slug}/pulls"
        params: dict[str, Any] | None = {
            "state": state,
            "sort": "updated",
            "direction": "desc",
            "per_page": 100,
        }
        for _ in range(max_pages):
            if not url:
                break
            status, page, next_url = self._get(url, params=params)
            if status == 404 or not isinstance(page, list):
                break
            pulls.extend(item for item in page if isinstance(item, dict))
            url = next_url
            params = None  # next_url already carries query parameters
        return pulls


# ------------------------------------------------------------------------------------------
# BigQuery helpers (REST jobs.query, ADC credentials)
# ------------------------------------------------------------------------------------------


def _bq_query(
    project: str,
    sql: str,
    *,
    parameters: Sequence[dict[str, Any]] = (),
    scope: str = "https://www.googleapis.com/auth/bigquery.readonly",
    credentials: Any = None,
    transport: Any = None,
) -> dict[str, Any]:
    import google.auth
    import google.auth.transport.requests
    import httpx

    if credentials is None:
        credentials, _ = google.auth.default(scopes=[scope])
    credentials.refresh(google.auth.transport.requests.Request())
    body: dict[str, Any] = {
        "query": sql,
        "useLegacySql": False,
        "timeoutMs": 60000,
    }
    if parameters:
        body["parameterMode"] = "NAMED"
        body["queryParameters"] = list(parameters)
    url = f"https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries"
    with httpx.Client(transport=transport, timeout=90) as client:
        response = client.post(url, json=body, headers={"Authorization": f"Bearer {credentials.token}"})
        response.raise_for_status()
        data = response.json()
    if not data.get("jobComplete", True):
        raise RuntimeError("BigQuery query did not complete within 60 s; retry")
    return data


def query_usage_issues(
    project: str,
    dataset: str,
    *,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    credentials: Any = None,
    transport: Any = None,
) -> dict[int, dict[str, Any]]:
    """Historical issue numbers, paying teams and root-run counts from ``usage_events``."""
    data = _bq_query(
        project,
        USAGE_ISSUES_SQL.format(project=project, dataset=dataset),
        parameters=[
            {
                "name": "lookback_days",
                "parameterType": {"type": "INT64"},
                "parameterValue": {"value": str(int(lookback_days))},
            }
        ],
        scope="https://www.googleapis.com/auth/bigquery.readonly",
        credentials=credentials,
        transport=transport,
    )
    names = [f["name"] for f in data.get("schema", {}).get("fields", [])]
    result: dict[int, dict[str, Any]] = {}
    for row in data.get("rows", []):
        mapped = {name: cell.get("v") for name, cell in zip(names, row.get("f", []))}
        if mapped.get("issue_number") is None:
            continue
        num = int(mapped["issue_number"])
        result[num] = {
            "team": mapped.get("team") or None,
            "root_runs": int(mapped.get("root_runs") or 0),
        }
    return result


def upsert_outcomes(
    project: str,
    dataset: str,
    outcomes: Sequence[IssueOutcome],
    *,
    credentials: Any = None,
    transport: Any = None,
) -> dict[str, Any]:
    """Idempotently MERGE ``outcomes`` into ``{project}.{dataset}.factory_issue_outcomes``."""
    if not outcomes:
        return {"written": 0, "skipped": True}
    rows_json = json.dumps([item.to_row() for item in outcomes], sort_keys=True)
    data = _bq_query(
        project,
        UPSERT_OUTCOMES_SQL.format(project=project, dataset=dataset),
        parameters=[
            {
                "name": "rows_json",
                "parameterType": {"type": "STRING"},
                "parameterValue": {"value": rows_json},
            }
        ],
        scope="https://www.googleapis.com/auth/bigquery",
        credentials=credentials,
        transport=transport,
    )
    affected = data.get("numDmlAffectedRows")
    return {
        "written": len(outcomes),
        "skipped": False,
        "num_dml_affected_rows": int(affected) if affected is not None else len(outcomes),
    }


# ------------------------------------------------------------------------------------------
# Outcome collection and formatting
# ------------------------------------------------------------------------------------------


def collect_outcomes(
    repo: str,
    *,
    github: GitHubClient,
    fork_repo: str | None = None,
    usage_issues: Mapping[int, Mapping[str, Any]] | None = None,
    issues: Sequence[int] | None = None,
    default_team: str | None = None,
    source: str = "github_sync",
    max_pages: int = 5,
    now: dt.datetime | None = None,
) -> list[IssueOutcome]:
    """Build :class:`IssueOutcome` rows from GitHub upstream/fork PRs + ``usage_events`` runs."""
    upstream_slug = validate_repo_slug(repo)
    fork_slug = validate_repo_slug(fork_repo) if fork_repo else None
    usage_map = usage_issues or {}
    synced_at = utc_now_iso(now)

    upstream_pulls = github.list_pulls(upstream_slug, state="all", max_pages=max_pages)
    fork_pulls = github.list_pulls(fork_slug, state="all", max_pages=max_pages) if fork_slug else []

    # Map upstream issue number -> matching fork PRs and upstream PRs.
    fork_prs_by_issue: dict[int, list[dict[str, Any]]] = {}
    for pr in fork_pulls:
        refs = extract_issue_references(
            title=str(pr.get("title") or ""),
            body=str(pr.get("body") or ""),
            head_ref=str((pr.get("head") or {}).get("ref") or ""),
            upstream_repo=upstream_slug,
            same_repo=False,
        )
        for num in refs:
            fork_prs_by_issue.setdefault(num, []).append(pr)

    upstream_prs_by_issue: dict[int, list[dict[str, Any]]] = {}
    factory_upstream_issues: set[int] = set()
    for pr in upstream_pulls:
        pr_num = int(pr["number"]) if pr.get("number") is not None else None
        refs = extract_issue_references(
            title=str(pr.get("title") or ""),
            body=str(pr.get("body") or ""),
            head_ref=str((pr.get("head") or {}).get("ref") or ""),
            upstream_repo=upstream_slug,
            same_repo=True,
            exclude_number=pr_num,
        )
        is_factory = _is_factory_pr(pr)
        for num in refs:
            upstream_prs_by_issue.setdefault(num, []).append(pr)
            if is_factory:
                factory_upstream_issues.add(num)

    if issues:
        candidate_issues = sorted({int(n) for n in issues if int(n) > 0})
    else:
        candidate_issues = sorted(
            set(usage_map.keys()) | set(fork_prs_by_issue.keys()) | factory_upstream_issues
        )

    outcomes: list[IssueOutcome] = []
    for num in candidate_issues:
        issue_data = github.fetch_issue(upstream_slug, num)
        matched_fork_prs = fork_prs_by_issue.get(num, [])
        matched_upstream_prs = upstream_prs_by_issue.get(num, [])

        # Skip if GitHub doesn't know this issue (e.g. a PR number was referenced) and no usage exists.
        if issue_data is None and num not in usage_map:
            continue

        fork_nums = tuple(sorted({int(p["number"]) for p in matched_fork_prs if p.get("number") is not None}))
        merged_upstream = [p for p in matched_upstream_prs if p.get("merged_at")]
        upstream_nums = tuple(sorted({int(p["number"]) for p in merged_upstream if p.get("number") is not None}))

        issue_state = str(issue_data.get("state") or "unknown").lower() if issue_data else "unknown"
        state_reason = str(issue_data.get("state_reason") or "").lower() if issue_data else ""
        resolved = bool(upstream_nums) or (issue_state == "closed" and state_reason != "not_planned")

        resolved_at: str | None = None
        if resolved:
            resolved_at = _earliest_timestamp(p.get("merged_at") for p in merged_upstream)
            if not resolved_at and issue_data:
                resolved_at = issue_data.get("closed_at") or None

        first_pr_at = _earliest_timestamp(
            p.get("created_at") for p in (*matched_fork_prs, *matched_upstream_prs)
        )
        issue_size = extract_issue_size(issue_data.get("labels") or ()) if issue_data else None
        usage_info = usage_map.get(num) or {}
        usage_runs = int(usage_info.get("root_runs") or 0)
        attempts = max(usage_runs, len(fork_nums), 1 if (upstream_nums or usage_runs) else 0)
        team = usage_info.get("team") or default_team or None

        outcomes.append(
            IssueOutcome(
                repo=upstream_slug,
                issue_number=num,
                issue_title=str(issue_data.get("title")) if issue_data and issue_data.get("title") else None,
                issue_state=issue_state,
                fork_pr_numbers=fork_nums,
                upstream_pr_numbers=upstream_nums,
                resolved=resolved,
                resolved_at=resolved_at,
                first_pr_at=first_pr_at,
                issue_size=issue_size,
                attempts=attempts,
                synced_at=synced_at,
                team=team,
                source=source,
            )
        )
    return outcomes


def format_outcomes(data: Mapping[str, Any]) -> str:
    mode = " (dry run, nothing written)" if data.get("dry_run") else ""
    fork_suffix = f", fork={data['fork_repo']}" if data.get("fork_repo") else ""
    rows = data.get("outcomes") or []
    lines = [
        f"📊 Factory issue outcomes for {data.get('repo')}{fork_suffix}{mode}: "
        f"{len(rows)} issue(s) ({sum(1 for r in rows if r.get('resolved'))} resolved)."
    ]
    if not rows:
        lines.append("  (no factory issues found)")
        return "\n".join(lines)
    header = (
        f"  {'ISSUE':<7} {'STATE':<8} {'RES':<4} {'ATT':<4} "
        f"{'FORK PRS':<12} {'UPSTREAM PRS':<14} {'TEAM':<22} TITLE"
    )
    lines.append(header)
    for r in rows:
        badge = "✅" if r.get("resolved") else "⏳"
        fork_str = ",".join(f"#{n}" for n in (r.get("fork_pr_numbers") or [])) or "-"
        up_str = ",".join(f"#{n}" for n in (r.get("upstream_pr_numbers") or [])) or "-"
        team = str(r.get("team") or "-")
        title = str(r.get("issue_title") or "")[:60]
        lines.append(
            f"  #{r['issue_number']:<6} {str(r.get('issue_state') or '-'):<8} {badge:<4} "
            f"{int(r.get('attempts') or 0):<4} {fork_str:<12} {up_str:<14} {team:<22} {title}"
        )
    if not data.get("dry_run"):
        target = f"{data.get('governance_project')}.{data.get('dataset')}.factory_issue_outcomes"
        lines.append(f"✅ Upserted {data.get('written', 0)} row(s) into {target}.")
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------
# Scheduled run (Cloud Run job)
# ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ScheduledOutcomesConfig:
    """Configuration for ``esmeralda factory outcomes --scheduled`` from environment variables."""

    env: str
    governance_project: str
    dataset: str
    repo: str
    fork_repo: str | None = None
    team: str | None = None
    lookback_days: int = DEFAULT_LOOKBACK_DAYS
    github_token: str | None = None


def scheduled_config(environ: Mapping[str, str]) -> ScheduledOutcomesConfig:
    """Parse ``ESMERALDA_*`` environment variables set by ``factories/scion-outcomes``."""
    missing = [name for name in (ENV_VAR, GOVERNANCE_PROJECT_VAR, REPO_VAR) if not environ.get(name, "").strip()]
    if missing:
        raise ValueError(f"the scheduled run needs {', '.join(missing)} in its environment")
    env = environ[ENV_VAR].strip()
    repo = validate_repo_slug(environ[REPO_VAR])
    fork_raw = environ.get(FORK_REPO_VAR, "").strip()
    fork_repo = validate_repo_slug(fork_raw) if fork_raw else None
    lookback_raw = environ.get(LOOKBACK_DAYS_VAR, "").strip()
    try:
        lookback_days = int(lookback_raw) if lookback_raw else DEFAULT_LOOKBACK_DAYS
    except ValueError:
        raise ValueError(f"{LOOKBACK_DAYS_VAR} must be a positive integer: {lookback_raw!r}") from None
    if lookback_days <= 0:
        raise ValueError(f"{LOOKBACK_DAYS_VAR} must be a positive integer: {lookback_days}")
    return ScheduledOutcomesConfig(
        env=env,
        governance_project=environ[GOVERNANCE_PROJECT_VAR].strip(),
        dataset=environ.get(DATASET_VAR, "").strip() or f"esmeralda_telemetry_logs_{env}",
        repo=repo,
        fork_repo=fork_repo,
        team=environ.get(TEAM_VAR, "").strip() or None,
        lookback_days=lookback_days,
        github_token=github_token(environ),
    )


def log_entry(severity: str, marker: str, text: str, **fields: Any) -> str:
    return json.dumps({"severity": severity, "message": f"{marker} {text}", **fields}, sort_keys=True)


def run_scheduled(
    environ: Mapping[str, str],
    *,
    github_factory: Any = None,
    query_usage: Any = None,
    upsert: Any = None,
    emit: Any = print,
    dry_run: bool = False,
) -> tuple[int, dict[str, Any] | None]:
    """Run the scheduled outcomes sync; emits exactly one structured JSON log line."""
    env = environ.get(ENV_VAR, "") or "?"
    try:
        cfg = scheduled_config(environ)
        env = cfg.env
        usage_map = (query_usage or query_usage_issues)(
            cfg.governance_project, cfg.dataset, lookback_days=cfg.lookback_days
        )
        gh = github_factory(cfg.github_token) if github_factory else GitHubClient(token=cfg.github_token)
        outcomes = collect_outcomes(
            cfg.repo,
            github=gh,
            fork_repo=cfg.fork_repo,
            usage_issues=usage_map,
            default_team=cfg.team,
            source="scheduled",
        )
        write_res = (
            {"written": 0, "skipped": True}
            if dry_run
            else (upsert or upsert_outcomes)(cfg.governance_project, cfg.dataset, outcomes)
        )
    except Exception as exc:  # noqa: BLE001 - every failure becomes one alertable log entry
        emit(log_entry("ERROR", MARKER_FAILED, f"env={env}: {type(exc).__name__}: {str(exc)[:500]}", env=env,
                       error=f"{type(exc).__name__}: {str(exc)[:500]}"))
        return 2, None

    resolved_count = sum(1 for item in outcomes if item.resolved)
    result = {
        "env": env,
        "repo": cfg.repo,
        "fork_repo": cfg.fork_repo,
        "governance_project": cfg.governance_project,
        "dataset": cfg.dataset,
        "dry_run": dry_run,
        "issues": len(outcomes),
        "resolved": resolved_count,
        "written": int(write_res.get("written") or 0),
        "outcomes": [item.to_row() for item in outcomes],
    }
    emit(
        log_entry(
            "INFO",
            MARKER_OK,
            f"env={env} repo={cfg.repo} issues={len(outcomes)} resolved={resolved_count} written={result['written']}",
            env=env,
            repo=cfg.repo,
            fork_repo=cfg.fork_repo,
            issues=len(outcomes),
            resolved=resolved_count,
            written=result["written"],
            dry_run=dry_run,
        )
    )
    return 0, result
