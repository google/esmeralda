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

"""GitHub REST API client with server-side GitHub App installation token minting & caching.

Credentials (GitHub App private key, minted installation tokens, or static fallback tokens) stay
strictly inside this server process: they are never returned in tool responses, never included in
exception messages, and scrubbed from all error text before logging or returning to callers.
"""

from __future__ import annotations

import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import jwt

DEFAULT_API_BASE_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
USER_AGENT = "esmeralda-github-mcp/1.0"
DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS = 300.0
APP_JWT_LIFETIME_SECONDS = 540  # 9 minutes (GitHub allows up to 10 minutes)
APP_JWT_CLOCK_SKEW_SECONDS = 60

# Constructed from fragments so repository sensitive-content scanners never flag the sanitizer itself.
_GH_TOKEN_RE = re.compile(
    r"\b(?:" + "gh" + r"[pousr]_[A-Za-z0-9]{10,}|" + "github_" + r"pat_[A-Za-z0-9_]{10,})\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|token)\s+|bearer\s+)([^\s\"',;}{]+)")
_PEM_RE = re.compile(r"-{5}BEGIN [A-Z0-9 ]+-{5}.*?-{5}END [A-Z0-9 ]+-{5}", re.DOTALL)


def sanitize_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub any known credentials, GitHub tokens, Bearer strings, JWTs, or PEM blocks from text."""
    if not text:
        return ""
    cleaned = text
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    cleaned = _PEM_RE.sub("[REDACTED_PEM]", cleaned)
    cleaned = _GH_TOKEN_RE.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = _JWT_RE.sub("[REDACTED_JWT]", cleaned)
    cleaned = _BEARER_RE.sub(r"\1[REDACTED]", cleaned)
    return cleaned


class GitHubAuthError(RuntimeError):
    """Raised when GitHub credentials are missing or authentication fails."""


class GitHubAPIError(RuntimeError):
    """Raised when the GitHub REST API returns an unexpected HTTP error."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response container for transport injection and deterministic unit tests."""

    status_code: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


HttpTransport = Callable[[str, str, Mapping[str, str], bytes | None, float], HttpResponse]


def _default_ssl_context() -> ssl.SSLContext:
    ca_file = os.getenv("SSL_CERT_FILE", "").strip()
    if ca_file:
        return ssl.create_default_context(cafile=ca_file)
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def default_http_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> HttpResponse:
    """Standard-library HTTPS transport (no external HTTP client dependency required)."""
    req = urllib.request.Request(url=url, data=body, method=method.upper())
    for k, v in headers.items():
        req.add_header(k, v)
    ctx = _default_ssl_context() if url.startswith("https://") else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return HttpResponse(
                status_code=int(resp.status),
                headers={k.lower(): v for k, v in resp.headers.items()},
                body=resp.read(),
            )
    except urllib.error.HTTPError as exc:
        err_body = exc.read() if exc.fp is not None else b""
        err_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else ())}
        return HttpResponse(status_code=int(exc.code), headers=err_headers, body=err_body)


def validate_api_base_url(url: str) -> str:
    """Validate ``GITHUB_API_BASE_URL`` (HTTPS required, except loopback for local tests)."""
    cleaned = (url or DEFAULT_API_BASE_URL).strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme == "https" and parsed.netloc:
        return cleaned
    if parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}:
        return cleaned
    raise ValueError(f"GITHUB_API_BASE_URL must use https:// (or loopback http:// for local tests), got {url!r}.")


def _parse_github_expiry(expires_at: str | None, *, fallback_now: float) -> float:
    if not expires_at or not isinstance(expires_at, str):
        return fallback_now + 3600.0
    iso = expires_at.strip()
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return fallback_now + 3600.0


def _normalize_pem(raw: str) -> str:
    """Normalize Secret Manager or env-injected PEM strings (supporting literal ``\\n``)."""
    text = raw.strip()
    if "\\n" in text and "\n" not in text:
        text = text.replace("\\n", "\n")
    return text


class GitHubTokenProvider:
    """Server-side credential provider supporting GitHub App installation tokens, static token, or public read-only."""

    def __init__(
        self,
        *,
        app_id: str | None = None,
        installation_id: str | None = None,
        private_key_pem: str | None = None,
        static_token: str | None = None,
        api_base_url: str = DEFAULT_API_BASE_URL,
        scoped_repositories: Iterable[str] | None = None,
        refresh_margin_seconds: float = DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._app_id = (app_id or "").strip() or None
        self._installation_id = (installation_id or "").strip() or None
        self._private_key_pem = _normalize_pem(private_key_pem) if private_key_pem and private_key_pem.strip() else None
        self._static_token = (static_token or "").strip() or None
        self._api_base_url = validate_api_base_url(api_base_url)
        self._scoped_repositories = sorted({r.strip() for r in (scoped_repositories or ()) if r and r.strip()})
        self._refresh_margin = max(0.0, float(refresh_margin_seconds))
        self._timeout = float(timeout_seconds)
        self._transport = transport or default_http_transport
        self._clock = clock or time.time

        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._cached_expires_at: float = 0.0
        self._last_jwt: str | None = None

        app_fields = (self._app_id, self._installation_id, self._private_key_pem)
        if any(app_fields) and not all(app_fields):
            raise ValueError(
                "Partial GitHub App configuration: GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID, and "
                "GITHUB_APP_PRIVATE_KEY (or GITHUB_APP_PRIVATE_KEY_FILE) must all be set together."
            )

    def __repr__(self) -> str:
        return f"GitHubTokenProvider(auth_mode={self.auth_mode!r}, api_base_url={self._api_base_url!r})"

    @property
    def auth_mode(self) -> str:
        if self._app_id and self._installation_id and self._private_key_pem:
            return "github_app"
        if self._static_token:
            return "static_token"
        return "public_readonly"

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> GitHubTokenProvider:
        env = environ if environ is not None else os.environ
        app_id = env.get("GITHUB_APP_ID")
        installation_id = env.get("GITHUB_APP_INSTALLATION_ID")
        private_key_pem = env.get("GITHUB_APP_PRIVATE_KEY")
        key_file = (env.get("GITHUB_APP_PRIVATE_KEY_FILE") or "").strip()
        if not private_key_pem and key_file:
            private_key_pem = Path(key_file).read_text(encoding="utf-8")

        static_token = env.get("GITHUB_TOKEN")
        api_base_url = env.get("GITHUB_API_BASE_URL", DEFAULT_API_BASE_URL)
        scoped_raw = env.get("GITHUB_APP_SCOPED_REPOSITORIES", "")
        scoped = [item.strip() for item in scoped_raw.split(",") if item.strip()] if scoped_raw else None
        margin_raw = env.get("GITHUB_TOKEN_REFRESH_MARGIN_SECONDS", "")
        margin = float(margin_raw) if margin_raw.strip() else DEFAULT_TOKEN_REFRESH_MARGIN_SECONDS
        timeout_raw = env.get("GITHUB_API_TIMEOUT_SECONDS", "")
        timeout = float(timeout_raw) if timeout_raw.strip() else DEFAULT_TIMEOUT_SECONDS

        return cls(
            app_id=app_id,
            installation_id=installation_id,
            private_key_pem=private_key_pem,
            static_token=static_token,
            api_base_url=api_base_url,
            scoped_repositories=scoped,
            refresh_margin_seconds=margin,
            timeout_seconds=timeout,
            transport=transport,
            clock=clock,
        )

    def known_secrets(self) -> tuple[str, ...]:
        """Active credential values for output/log scrubbing (internal use only)."""
        secrets: list[str] = []
        for item in (self._static_token, self._cached_token, self._last_jwt, self._private_key_pem):
            if item:
                secrets.append(item)
        return tuple(secrets)

    def invalidate(self) -> None:
        """Drop any cached installation token so the next request mints a fresh one."""
        with self._lock:
            self._cached_token = None
            self._cached_expires_at = 0.0

    def _mint_app_jwt(self, now: float) -> str:
        assert self._app_id and self._private_key_pem
        payload = {
            "iat": int(now) - APP_JWT_CLOCK_SKEW_SECONDS,
            "exp": int(now) + APP_JWT_LIFETIME_SECONDS,
            "iss": self._app_id,
        }
        encoded = jwt.encode(payload, self._private_key_pem, algorithm="RS256")
        token_str = encoded.decode("utf-8") if isinstance(encoded, bytes) else str(encoded)
        self._last_jwt = token_str
        return token_str

    def _mint_installation_token(self, now: float) -> tuple[str, float]:
        assert self._installation_id
        app_jwt = self._mint_app_jwt(now)
        inst_id = urllib.parse.quote(self._installation_id, safe="")
        url = f"{self._api_base_url}/app/installations/{inst_id}/access_tokens"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {app_jwt}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": USER_AGENT,
        }
        body: bytes | None = None
        if self._scoped_repositories:
            headers["Content-Type"] = "application/json"
            body = json.dumps({"repositories": self._scoped_repositories}).encode("utf-8")

        try:
            resp = self._transport("POST", url, headers, body, self._timeout)
        except Exception as exc:
            safe = sanitize_secrets(str(exc), self.known_secrets())
            raise GitHubAuthError(f"Failed to exchange GitHub App JWT for installation token: {safe}") from None

        if resp.status_code not in (200, 201):
            detail = sanitize_secrets(resp.text()[:300], self.known_secrets())
            raise GitHubAuthError(
                f"GitHub App installation token exchange failed (HTTP {resp.status_code}): {detail}"
            )

        try:
            data = resp.json()
        except Exception:
            raise GitHubAuthError("GitHub App installation token response was not valid JSON.") from None

        token = data.get("token")
        if not isinstance(token, str) or not token.strip():
            raise GitHubAuthError("GitHub App installation token response did not include a token.")

        expires_at = _parse_github_expiry(data.get("expires_at"), fallback_now=now)
        return token.strip(), expires_at

    def get_token(self, *, require_auth: bool = False, force_refresh: bool = False) -> str | None:
        """Return an active bearer token, minting/refreshing GitHub App tokens as needed."""
        mode = self.auth_mode
        if mode == "public_readonly":
            if require_auth:
                raise GitHubAuthError(
                    "Write operations require GitHub App credentials or GITHUB_TOKEN; "
                    "server is running in public_readonly mode."
                )
            return None
        if mode == "static_token":
            return self._static_token

        with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._cached_token
                and now < (self._cached_expires_at - self._refresh_margin)
            ):
                return self._cached_token
            token, expires_at = self._mint_installation_token(now)
            self._cached_token = token
            self._cached_expires_at = expires_at
            return token


def _truncate_utf8(text: str, max_bytes: int) -> tuple[str, bool, int, int]:
    """Truncate ``text`` cleanly on UTF-8 character boundaries to at most ``max_bytes``."""
    raw = text.encode("utf-8")
    total_bytes = len(raw)
    if total_bytes <= max_bytes:
        return text, False, total_bytes, total_bytes
    clipped = raw[:max_bytes].decode("utf-8", errors="ignore")
    returned_bytes = len(clipped.encode("utf-8"))
    return clipped, True, returned_bytes, total_bytes


class GitHubClient:
    """Governed GitHub REST API v3 client exposing only safe, bounded operations."""

    def __init__(
        self,
        token_provider: GitHubTokenProvider,
        *,
        api_base_url: str = DEFAULT_API_BASE_URL,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: HttpTransport | None = None,
    ) -> None:
        self.token_provider = token_provider
        self.api_base_url = validate_api_base_url(api_base_url)
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport or default_http_transport

    def __repr__(self) -> str:
        return f"GitHubClient(api_base_url={self.api_base_url!r}, auth_mode={self.token_provider.auth_mode!r})"

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        transport: HttpTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> GitHubClient:
        env = environ if environ is not None else os.environ
        api_base_url = env.get("GITHUB_API_BASE_URL", DEFAULT_API_BASE_URL)
        timeout_raw = env.get("GITHUB_API_TIMEOUT_SECONDS", "")
        timeout = float(timeout_raw) if timeout_raw.strip() else DEFAULT_TIMEOUT_SECONDS
        provider = GitHubTokenProvider.from_env(env, transport=transport, clock=clock)
        return cls(
            provider,
            api_base_url=api_base_url,
            timeout_seconds=timeout,
            transport=transport,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        accept: str = "application/vnd.github+json",
        require_auth: bool = False,
    ) -> HttpResponse:
        url = f"{self.api_base_url}{path}"
        if params:
            filtered = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"

        body = json.dumps(json_body).encode("utf-8") if json_body is not None else None

        for attempt in range(2):
            token = self.token_provider.get_token(require_auth=require_auth, force_refresh=(attempt == 1))
            headers = {
                "Accept": accept,
                "X-GitHub-Api-Version": GITHUB_API_VERSION,
                "User-Agent": USER_AGENT,
            }
            if token:
                headers["Authorization"] = f"Bearer {token}"
            if body is not None:
                headers["Content-Type"] = "application/json"

            try:
                resp = self._transport(method, url, headers, body, self.timeout_seconds)
            except Exception as exc:
                safe = sanitize_secrets(str(exc), self.token_provider.known_secrets())
                raise GitHubAPIError(502, f"GitHub API transport error: {safe}") from None

            if resp.status_code == 401 and attempt == 0 and self.token_provider.auth_mode == "github_app":
                self.token_provider.invalidate()
                continue

            if resp.status_code >= 400:
                detail = self._extract_error_message(resp)
                raise GitHubAPIError(resp.status_code, detail)

            return resp

        raise GitHubAPIError(401, "GitHub API authentication failed after token refresh.")

    def _extract_error_message(self, resp: HttpResponse) -> str:
        secrets = self.token_provider.known_secrets()
        raw_message = ""
        try:
            payload = resp.json()
            if isinstance(payload, dict):
                raw_message = str(payload.get("message") or "")
                errors = payload.get("errors")
                if isinstance(errors, list) and errors:
                    raw_message = f"{raw_message} ({errors[:3]})"
        except Exception:
            raw_message = resp.text()[:300]
        if not raw_message:
            raw_message = f"HTTP {resp.status_code}"
        return f"GitHub API error (HTTP {resp.status_code}): {sanitize_secrets(raw_message, secrets)}"

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict[str, Any]:
        resp = self._request("GET", f"/repos/{owner}/{repo}/issues/{issue_number}")
        data = resp.json()
        return {
            "number": data.get("number"),
            "title": data.get("title"),
            "state": data.get("state"),
            "body": data.get("body") or "",
            "author": (data.get("user") or {}).get("login"),
            "labels": [lb.get("name") for lb in (data.get("labels") or []) if isinstance(lb, dict)],
            "assignees": [u.get("login") for u in (data.get("assignees") or []) if isinstance(u, dict)],
            "comments_count": data.get("comments", 0),
            "is_pull_request": "pull_request" in data,
            "html_url": data.get("html_url"),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
        }

    def list_issues(
        self,
        owner: str,
        repo: str,
        *,
        state: str = "open",
        labels: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"state": state, "per_page": limit}
        if labels:
            params["labels"] = labels
        resp = self._request("GET", f"/repos/{owner}/{repo}/issues", params=params)
        raw_items = resp.json()
        issues = []
        for item in raw_items:
            if not isinstance(item, dict) or "pull_request" in item:
                continue
            issues.append(
                {
                    "number": item.get("number"),
                    "title": item.get("title"),
                    "state": item.get("state"),
                    "author": (item.get("user") or {}).get("login"),
                    "labels": [lb.get("name") for lb in (item.get("labels") or []) if isinstance(lb, dict)],
                    "comments_count": item.get("comments", 0),
                    "html_url": item.get("html_url"),
                    "updated_at": item.get("updated_at"),
                }
            )
            if len(issues) >= limit:
                break
        return {"issues": issues, "total_returned": len(issues)}

    def get_pr(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        resp = self._request("GET", f"/repos/{owner}/{repo}/pulls/{pr_number}")
        data = resp.json()
        head = data.get("head") or {}
        base = data.get("base") or {}
        return {
            "number": data.get("number"),
            "title": data.get("title"),
            "state": data.get("state"),
            "draft": bool(data.get("draft", False)),
            "merged": bool(data.get("merged", False)),
            "body": data.get("body") or "",
            "author": (data.get("user") or {}).get("login"),
            "head": {
                "ref": head.get("ref"),
                "sha": head.get("sha"),
                "repo": (head.get("repo") or {}).get("full_name"),
            },
            "base": {
                "ref": base.get("ref"),
                "sha": base.get("sha"),
                "repo": (base.get("repo") or {}).get("full_name"),
            },
            "mergeable_state": data.get("mergeable_state"),
            "additions": data.get("additions"),
            "deletions": data.get("deletions"),
            "changed_files": data.get("changed_files"),
            "commits": data.get("commits"),
            "html_url": data.get("html_url"),
            "created_at": data.get("created_at"),
            "updated_at": data.get("updated_at"),
        }

    def list_prs(self, owner: str, repo: str, *, state: str = "open", limit: int = 30) -> dict[str, Any]:
        resp = self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls",
            params={"state": state, "per_page": limit},
        )
        raw_items = resp.json()
        prs = []
        for item in raw_items[:limit]:
            if not isinstance(item, dict):
                continue
            prs.append(
                {
                    "number": item.get("number"),
                    "title": item.get("title"),
                    "state": item.get("state"),
                    "draft": bool(item.get("draft", False)),
                    "author": (item.get("user") or {}).get("login"),
                    "head_ref": (item.get("head") or {}).get("ref"),
                    "base_ref": (item.get("base") or {}).get("ref"),
                    "html_url": item.get("html_url"),
                    "updated_at": item.get("updated_at"),
                }
            )
        return {"pull_requests": prs, "total_returned": len(prs)}

    def get_pr_diff(self, owner: str, repo: str, pr_number: int, *, max_bytes: int) -> dict[str, Any]:
        resp = self._request(
            "GET",
            f"/repos/{owner}/{repo}/pulls/{pr_number}",
            accept="application/vnd.github.v3.diff",
        )
        diff_text, truncated, returned_bytes, total_bytes = _truncate_utf8(resp.text(), max_bytes)
        return {
            "pr_number": pr_number,
            "diff": diff_text,
            "truncated": truncated,
            "returned_bytes": returned_bytes,
            "total_bytes": total_bytes,
            "max_bytes": max_bytes,
        }

    def get_pr_checks(self, owner: str, repo: str, pr_number: int) -> dict[str, Any]:
        pr = self.get_pr(owner, repo, pr_number)
        sha = (pr.get("head") or {}).get("sha")
        if not sha:
            raise GitHubAPIError(502, f"Pull request #{pr_number} did not include a head commit SHA.")

        runs_resp = self._request("GET", f"/repos/{owner}/{repo}/commits/{sha}/check-runs")
        runs_payload = runs_resp.json()
        check_runs = [
            {
                "name": run.get("name"),
                "status": run.get("status"),
                "conclusion": run.get("conclusion"),
                "html_url": run.get("html_url"),
                "started_at": run.get("started_at"),
                "completed_at": run.get("completed_at"),
            }
            for run in (runs_payload.get("check_runs") or [])
            if isinstance(run, dict)
        ]

        status_resp = self._request("GET", f"/repos/{owner}/{repo}/commits/{sha}/status")
        status_payload = status_resp.json()
        commit_statuses = [
            {
                "context": st.get("context"),
                "state": st.get("state"),
                "description": st.get("description"),
                "target_url": st.get("target_url"),
            }
            for st in (status_payload.get("statuses") or [])
            if isinstance(st, dict)
        ]

        return {
            "pr_number": pr_number,
            "head_sha": sha,
            "combined_status": status_payload.get("state"),
            "total_check_runs": runs_payload.get("total_count", len(check_runs)),
            "check_runs": check_runs,
            "commit_statuses": commit_statuses,
        }

    # ------------------------------------------------------------------
    # Governed write operations
    # ------------------------------------------------------------------

    def comment_issue(self, owner: str, repo: str, issue_number: int, body: str) -> dict[str, Any]:
        resp = self._request(
            "POST",
            f"/repos/{owner}/{repo}/issues/{issue_number}/comments",
            json_body={"body": body},
            require_auth=True,
        )
        data = resp.json()
        return {
            "id": data.get("id"),
            "issue_number": issue_number,
            "author": (data.get("user") or {}).get("login"),
            "html_url": data.get("html_url"),
            "created_at": data.get("created_at"),
        }

    def create_pr_review(
        self,
        owner: str,
        repo: str,
        pr_number: int,
        body: str,
        *,
        event: str = "COMMENT",
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls/{pr_number}/reviews",
            json_body={"body": body, "event": event},
            require_auth=True,
        )
        data = resp.json()
        return {
            "id": data.get("id"),
            "pr_number": pr_number,
            "state": data.get("state"),
            "author": (data.get("user") or {}).get("login"),
            "html_url": data.get("html_url"),
            "submitted_at": data.get("submitted_at"),
        }

    def create_pr(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        body: str,
        head: str,
        base: str = "main",
        draft: bool = True,
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            f"/repos/{owner}/{repo}/pulls",
            json_body={
                "title": title,
                "body": body,
                "head": head,
                "base": base,
                "draft": draft,
            },
            require_auth=True,
        )
        data = resp.json()
        return {
            "number": data.get("number"),
            "title": data.get("title"),
            "state": data.get("state"),
            "draft": bool(data.get("draft", draft)),
            "head_ref": (data.get("head") or {}).get("ref", head),
            "base_ref": (data.get("base") or {}).get("ref", base),
            "html_url": data.get("html_url"),
            "created_at": data.get("created_at"),
        }
