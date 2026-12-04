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

"""Minimal Scion Hub REST client for ``esmeralda factory`` (no ``scion`` CLI needed).

The hub runs behind a Cloud Run service with IAP turned on (layer-5 unit ``factories/scion-hub``).
Three ways in, chosen by ``--auth`` (``auto`` picks the first one that is configured):

``iap``
    As the human user, with no Scion token: an OIDC ID token for an OAuth client that the proxy's
    IAP settings allow as a programmatic client, sent in ``Proxy-Authorization`` (IAP strips it and
    hands the hub a signed assertion with the user's email; the hub never reads
    ``Proxy-Authorization``, and any ``Authorization: Bearer`` would win over the assertion). Works
    either via ``gcloud auth print-identity-token --audiences=<client_id>`` using ``--iap-audience``
    / ``ESMERALDA_FACTORY_IAP_CLIENT_ID`` / ``ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID``, or via a
    desktop OAuth PKCE loopback login using ``ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_ID`` /
    ``..._CLIENT_SECRET`` in the user-local env file.
``tunnel``
    An SSH port forward through IAP TCP forwarding to the hub VM's ``127.0.0.1:8080`` (only
    ``tcp:22`` is open to IAP), plus a Scion User Access Token (``scion_pat_...``) from
    ``ESMERALDA_SCION_HUB_TOKEN`` in ``Authorization``.
``token``
    ``Authorization: Bearer <UAT>`` straight to ``--hub-url`` (a hub reachable without IAP, such as
    ``http://127.0.0.1:8080`` on the VM itself).
``sa``
    As a service account, with no Scion token and no key: a JWT signed by the IAM Credentials API for
    the account in ``ESMERALDA_FACTORY_HUB_SA`` (audience ``<hub URL>/*``), in ``Proxy-Authorization``.
    The scheduled ``factory reconcile`` job uses it (its own Cloud Run service account, an IAP member
    of the proxy); the hub provisions the account as a user on its first request.

Tokens are never printed, logged, or put in error messages.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import socket
import stat
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

TOKEN_VAR = "ESMERALDA_SCION_HUB_TOKEN"
SA_VAR = "ESMERALDA_FACTORY_HUB_SA"
IAP_CLIENT_ID_VAR = "ESMERALDA_FACTORY_IAP_CLIENT_ID"
BROKER_IAP_CLIENT_ID_VAR = "ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID"
IAP_IMPERSONATE_SA_VAR = "ESMERALDA_FACTORY_IAP_IMPERSONATE_SA"
OAUTH_CLIENT_ID_VAR = "ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_ID"
OAUTH_CLIENT_SECRET_VAR = "ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_SECRET"
OAUTH_CACHE = Path("~/.config/esmeralda/factory-hub-oauth.json")
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
HUB_PORT = 8080
AUTH_MODES = ("auto", "iap", "tunnel", "token", "sa")


class HubError(Exception):
    """A Hub call failed; ``status`` is the HTTP status (0: no response)."""

    def __init__(
        self,
        message: str,
        *,
        status: int = 0,
        code: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.details: dict[str, Any] = dict(details) if isinstance(details, Mapping) else {}


def _error_info(response: httpx.Response, limit: int = 300) -> tuple[str, str, dict[str, Any]]:
    try:
        data = response.json()
    except ValueError:
        text = response.text.strip().replace("\n", " ")
        return text[:limit], "", {}
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            code = str(err.get("code") or "")
            raw_details = err.get("details")
            details = dict(raw_details) if isinstance(raw_details, dict) else {}
            return str(err.get("message") or code or err)[:limit], code, details
        return str(err or data.get("message") or data)[:limit], "", {}
    return str(data)[:limit], "", {}


def _detail(response: httpx.Response, limit: int = 300) -> str:
    return _error_info(response, limit=limit)[0]


# ------------------------------------------------------------------------------------------
# authentication
# ------------------------------------------------------------------------------------------


@dataclass
class UatAuth:
    """``Authorization: Bearer scion_pat_...`` (the value never shows in repr)."""

    token: str = field(repr=False)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}


@dataclass
class IapUserAuth:
    """IAP programmatic access as the signed-in user (desktop OAuth client, PKCE loopback login).

    The refresh token is cached in ``~/.config/esmeralda/factory-hub-oauth.json`` (mode 0600, outside
    the repository); each call exchanges it for a fresh ID token whose audience is the client id.
    """

    client_id: str
    client_secret: str = field(repr=False)
    cache_path: Path = field(default_factory=lambda: OAUTH_CACHE.expanduser())
    interactive: bool = True
    http: httpx.Client | None = None
    _id_token: str = field(default="", repr=False)
    _expires: float = 0.0

    def headers(self) -> dict[str, str]:
        return {"Proxy-Authorization": f"Bearer {self.id_token()}"}

    def id_token(self) -> str:
        if self._id_token and time.time() < self._expires - 60:
            return self._id_token
        refresh = self._cached_refresh_token()
        if not refresh:
            if not self.interactive:
                raise HubError(
                    f"no cached IAP login for the factory hub ({self.cache_path}); run the command once "
                    "in an interactive terminal to sign in"
                )
            refresh = self._login()
        data = self._token_request({"grant_type": "refresh_token", "refresh_token": refresh})
        token = data.get("id_token")
        if not token:
            raise HubError("the OAuth token endpoint returned no ID token (is the 'openid email' scope granted?)")
        self._id_token = token
        self._expires = time.time() + float(data.get("expires_in") or 3000)
        return token

    def _cached_refresh_token(self) -> str:
        try:
            data = json.loads(self.cache_path.read_text())
        except (OSError, ValueError):
            return ""
        if data.get("client_id") != self.client_id:
            return ""
        return str(data.get("refresh_token") or "")

    def _store(self, refresh_token: str) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
        with os.fdopen(fd, "w") as handle:
            json.dump({"client_id": self.client_id, "refresh_token": refresh_token}, handle)

    def _token_request(self, form: dict[str, str]) -> dict[str, Any]:
        client = self.http or httpx.Client(timeout=30)
        body = {"client_id": self.client_id, "client_secret": self.client_secret, **form}
        try:
            response = client.post(GOOGLE_TOKEN_URL, data=body)
        except httpx.HTTPError as exc:
            raise HubError(f"OAuth token request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise HubError(f"OAuth token request failed (HTTP {response.status_code}): {_detail(response)}",
                           status=response.status_code)
        return response.json()

    def _login(self) -> str:
        """Authorization-code flow with PKCE on a 127.0.0.1 loopback redirect."""
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(24)
        result: dict[str, str] = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (http.server API)
                query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                result.update({k: v[0] for k, v in query.items()})
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Signed in to the factory hub. You can close this tab.\n")

            def log_message(self, *args: Any) -> None:
                return

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        redirect = f"http://127.0.0.1:{server.server_port}"
        url = GOOGLE_AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": self.client_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": "openid email",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "access_type": "offline",
            "prompt": "consent",
        })
        print(f"Sign in to the factory hub (IAP) in your browser:\n  {url}")
        webbrowser.open(url, new=1, autoraise=False)
        thread = threading.Thread(target=server.handle_request, daemon=True)
        thread.start()
        thread.join(timeout=300)
        server.server_close()
        if result.get("state") != state or not result.get("code"):
            raise HubError("IAP sign-in did not complete (no authorization code, or a state mismatch)")
        data = self._token_request({
            "grant_type": "authorization_code",
            "code": result["code"],
            "code_verifier": verifier,
            "redirect_uri": redirect,
        })
        refresh = data.get("refresh_token")
        if not refresh:
            raise HubError("the OAuth token endpoint returned no refresh token")
        self._store(refresh)
        return refresh


def resolve_iap_audience(environ: Mapping[str, str], iap_audience: str | None = None) -> str:
    """Resolve the programmatic IAP OAuth Client ID audience from flag or environment.

    Order: explicit ``--iap-audience`` > ``ESMERALDA_FACTORY_IAP_CLIENT_ID`` >
    ``ESMERALDA_FACTORY_BROKER_IAP_CLIENT_ID`` > ``ESMERALDA_FACTORY_HUB_OAUTH_CLIENT_ID``.
    """
    for candidate in (
        iap_audience,
        environ.get(IAP_CLIENT_ID_VAR),
        environ.get(BROKER_IAP_CLIENT_ID_VAR),
        environ.get(OAUTH_CLIENT_ID_VAR),
    ):
        value = str(candidate or "").strip()
        if value:
            return value
    return ""


def _jwt_expiry(token: str, default_ttl: float = 2700.0) -> float:
    """Read the unverified ``exp`` claim of a JWT for local cache lifetime only."""
    parts = token.split(".")
    if len(parts) == 3:
        try:
            padded = parts[1] + "=" * (-len(parts[1]) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            exp = payload.get("exp")
            if isinstance(exp, (int, float)) and exp > 0:
                return float(exp)
        except (ValueError, UnicodeDecodeError):
            pass
    return time.time() + default_ttl


@dataclass
class IapGcloudAuth:
    """IAP programmatic access via ``gcloud auth print-identity-token --audiences=<client_id>``.

    Sends the OIDC ID token in ``Proxy-Authorization: Bearer <token>`` (never ``Authorization``)
    so Cloud Run IAP verifies it, strips ``Proxy-Authorization``, and forwards
    ``X-Goog-IAP-JWT-Assertion`` to Scion Hub, which authenticates the caller as an interactive
    web session (full admin privileges, no Scion UAT restrictions).

    Note: ``gcloud auth print-identity-token --audiences=...`` requires a service account (active
    gcloud SA or ``--impersonate-service-account``); human operators should use Desktop OAuth PKCE
    (:class:`IapUserAuth`) or headless ``--auth sa`` (:class:`ServiceAccountIapAuth`).
    """

    audience: str
    impersonate_service_account: str = ""
    env: Mapping[str, str] | None = None
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None
    _id_token: str = field(default="", repr=False)
    _expires: float = 0.0

    def headers(self) -> dict[str, str]:
        return {"Proxy-Authorization": f"Bearer {self.id_token()}"}

    def id_token(self) -> str:
        if self._id_token and time.time() < self._expires - 120:
            return self._id_token
        cmd = ["gcloud", "auth", "print-identity-token", f"--audiences={self.audience}"]
        if self.impersonate_service_account:
            cmd.append(f"--impersonate-service-account={self.impersonate_service_account}")
        try:
            if self.runner is not None:
                proc = self.runner(cmd)
            else:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    env=dict(self.env) if self.env is not None else None,
                    check=False,
                )
        except FileNotFoundError as exc:
            raise HubError(
                "gcloud CLI not found: install gcloud or configure desktop OAuth "
                f"({OAUTH_CLIENT_ID_VAR} + {OAUTH_CLIENT_SECRET_VAR})"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise HubError("gcloud auth print-identity-token timed out after 30s") from exc
        if proc.returncode != 0:
            stderr_text = (proc.stderr or "").strip()
            detail = " ".join(stderr_text.splitlines()[-2:])[:240]
            lower = stderr_text.lower()
            if "invalid account type" in lower or "requires valid service account" in lower:
                raise HubError(
                    "gcloud auth print-identity-token --audiences requires a service account (user accounts are "
                    "rejected by gcloud). For human operators, configure Desktop OAuth PKCE "
                    f"({OAUTH_CLIENT_ID_VAR} + {OAUTH_CLIENT_SECRET_VAR} in ~/.config/esmeralda/env); for "
                    f"headless automation/CI, use --auth sa ({SA_VAR}, signJwt with no OAuth client) or "
                    f"--auth iap --impersonate-sa <SA> ({IAP_IMPERSONATE_SA_VAR})."
                )
            raise HubError(
                f"gcloud auth print-identity-token failed (exit {proc.returncode}): {detail} "
                f"(run `gcloud auth login`, use --impersonate-sa <SA>, or set "
                f"{OAUTH_CLIENT_ID_VAR} + {OAUTH_CLIENT_SECRET_VAR} for desktop OAuth PKCE)"
            )
        token = (proc.stdout or "").strip()
        if not token:
            raise HubError("gcloud auth print-identity-token returned an empty token")
        self._id_token = token
        self._expires = _jwt_expiry(token)
        return token


@dataclass
class ServiceAccountIapAuth:
    """IAP programmatic access as a service account, with no Scion token and no stored key.

    Each JWT is signed by the IAM Credentials API (``signJwt``) for ``service_account`` with the
    caller's Application Default Credentials: on Cloud Run that is the job's own service account
    (it needs ``iam.serviceAccounts.signJwt`` on itself), locally an operator who may impersonate it.
    Claims: ``iss = sub = service_account``, ``aud = <hub URL>/*`` (IAP's service account JWT
    audience for every path of the resource), one hour at most. The JWT goes in
    ``Proxy-Authorization`` for the same reason as :class:`IapUserAuth`: IAP consumes it and hands
    the hub a signed assertion naming the service account, which the hub provisions as a user.
    """

    service_account: str
    audience: str
    credentials: Any = None
    http: httpx.Client | None = None
    lifetime: int = 3600
    _jwt: str = field(default="", repr=False)
    _expires: float = 0.0

    def headers(self) -> dict[str, str]:
        return {"Proxy-Authorization": f"Bearer {self.signed_jwt()}"}

    def signed_jwt(self) -> str:
        if self._jwt and time.time() < self._expires - 120:
            return self._jwt
        now = int(time.time())
        claims = {"iss": self.service_account, "sub": self.service_account,
                  "aud": self.audience, "iat": now, "exp": now + self.lifetime}
        url = ("https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
               f"{urllib.parse.quote(self.service_account, safe='@.')}:signJwt")
        client = self.http or httpx.Client(timeout=30)
        req_headers = {"Authorization": f"Bearer {self._access_token()}"}
        quota_project = getattr(self.credentials, "quota_project_id", None)
        if quota_project:
            req_headers["x-goog-user-project"] = str(quota_project)
        try:
            response = client.post(url, json={"payload": json.dumps(claims)}, headers=req_headers)
        except httpx.HTTPError as exc:
            raise HubError(f"signJwt for {self.service_account} failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise HubError(f"signJwt for {self.service_account} failed (HTTP {response.status_code}): "
                           f"{_detail(response)}", status=response.status_code)
        token = response.json().get("signedJwt") or ""
        if not token:
            raise HubError("signJwt returned no signedJwt")
        self._jwt, self._expires = token, float(claims["exp"])
        return token

    def _access_token(self) -> str:
        import google.auth
        import google.auth.transport.requests

        if self.credentials is None:
            self.credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not getattr(self.credentials, "valid", False) or not getattr(self.credentials, "token", None):
            self.credentials.refresh(google.auth.transport.requests.Request())
        return str(self.credentials.token)


def iap_jwt_audience(hub_url: str) -> str:
    """IAP's audience for a service account JWT covering every path of the hub: ``<origin>/*``."""
    parsed = urllib.parse.urlparse(hub_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise HubError(f"the hub URL must be the IAP proxy's https URL, got {hub_url!r}")
    return f"https://{parsed.netloc}/*"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tunnel_command(instance: str, zone: str, project: str, local_port: int) -> list[str]:
    """``gcloud compute ssh`` through IAP with a ``-L`` forward to the hub on the VM's loopback."""
    return [
        "gcloud", "compute", "ssh", instance,
        f"--zone={zone}", f"--project={project}", "--tunnel-through-iap", "--quiet",
        "--", "-N", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
        "-L", f"{local_port}:127.0.0.1:{HUB_PORT}",
    ]


@contextmanager
def iap_ssh_tunnel(
    instance: str,
    zone: str,
    project: str,
    *,
    env: Mapping[str, str] | None = None,
    timeout: float = 90.0,
    popen: Callable[..., Any] = subprocess.Popen,
) -> Iterator[str]:
    """Yields ``http://127.0.0.1:<port>`` forwarded to the hub VM, and stops the tunnel on exit."""
    port = _free_port()
    proc = popen(
        tunnel_command(instance, zone, project, port),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        env=dict(env) if env is not None else None,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + timeout
        while True:
            if proc.poll() is not None:
                err = (proc.stderr.read() if proc.stderr else "") or ""
                tail = " ".join(err.strip().splitlines()[-3:])
                raise HubError(f"IAP SSH tunnel to {instance} exited ({proc.returncode}): {tail[:300]}")
            try:
                if httpx.get(f"{base}/health", timeout=3).status_code < 500:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise HubError(f"IAP SSH tunnel to {instance} did not come up within {timeout:.0f}s")
            time.sleep(1)
        yield base
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()


# ------------------------------------------------------------------------------------------
# client
# ------------------------------------------------------------------------------------------


class HubClient:
    """JSON calls to ``/api/v1``. ``public_url`` is the hub's own external URL: upload URLs the hub
    hands out under it are rewritten to ``base_url`` (the tunnel), and only same-origin uploads carry
    the credentials."""

    def __init__(
        self,
        base_url: str,
        auth: Any,
        *,
        public_url: str = "",
        transport: httpx.BaseTransport | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.public_url = (public_url or base_url).rstrip("/")
        self._auth = auth
        self._http = httpx.Client(transport=transport, timeout=timeout, follow_redirects=False)

    def close(self) -> None:
        self._http.close()

    def _headers(self, extra: Mapping[str, str] | None = None) -> dict[str, str]:
        # JSON content type and no text/html Accept: the hub's browser-request (CSRF) checks skip us.
        headers = {"Accept": "application/json", "User-Agent": "esmeralda-factory"}
        headers.update(self._auth.headers() if self._auth else {})
        headers.update(extra or {})
        return headers

    def request(self, method: str, path: str, *, params: Mapping[str, Any] | None = None,
                body: Any = None, timeout: float | None = None) -> Any:
        url = f"{self.base_url}{path}"
        kwargs: dict[str, Any] = {"params": {k: v for k, v in (params or {}).items() if v not in (None, "")}}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if body is not None:
            kwargs["content"] = json.dumps(body)
            extra = {"Content-Type": "application/json"}
        else:
            extra = {}
        try:
            response = self._http.request(method, url, headers=self._headers(extra), **kwargs)
        except httpx.HTTPError as exc:
            raise HubError(f"Hub {method} {path}: {type(exc).__name__}: {str(exc)[:200]}") from exc
        if response.status_code >= 400:
            hint = ""
            if response.status_code in (401, 403) and "iap" in response.text.lower():
                hint = " (rejected by IAP: check --auth and your IAP access)"
            detail, code, details = _error_info(response)
            raise HubError(
                f"Hub {method} {path} failed (HTTP {response.status_code}){hint}: {detail}",
                status=response.status_code,
                code=code,
                details=details,
            )
        if not response.content.strip():
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise HubError(f"Hub {method} {path}: response is not JSON (is the URL the hub's?)") from exc

    def upload(self, url: str, method: str, headers: Mapping[str, str] | None, content: bytes) -> None:
        parsed_url = urllib.parse.urlparse(url)
        parsed_pub = urllib.parse.urlparse(self.public_url)
        if url.startswith(self.public_url):
            url = self.base_url + url[len(self.public_url):]
        elif (
            parsed_url.scheme == "http"
            and parsed_pub.scheme == "https"
            and parsed_url.netloc
            and parsed_url.netloc == parsed_pub.netloc
        ):
            # Scion's request-derived base URL ignores server.hub.public_url when minting
            # local-storage upload URLs. Behind an HTTPS reverse proxy whose internal backend
            # hop is plain HTTP (e.g. IAP proxy -> internal LB :8080), the hub emits
            # http://<same-host>/..., which the proxy redirects with 302. Upgrade same-host
            # http:// to self.base_url (never attaching credentials to external hosts).
            tail = parsed_url.path + (f"?{parsed_url.query}" if parsed_url.query else "")
            url = self.base_url + tail
        elif not url.startswith(("http://", "https://")):
            url = self.base_url + url
        same_origin = url.startswith(self.base_url)
        sent = dict(headers or {})
        if same_origin:
            sent = self._headers(sent)
        try:
            response = self._http.request(method or "PUT", url, headers=sent, content=content)
        except httpx.HTTPError as exc:
            raise HubError(f"upload {method} failed: {type(exc).__name__}") from exc
        if response.status_code >= 300:
            where = urllib.parse.urlparse(url).path
            raise HubError(f"upload {method} {where} failed (HTTP {response.status_code}): {_detail(response)}",
                           status=response.status_code)

    # -- reads --------------------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """``/health`` (unauthenticated on the hub; Cloud Run reserves ``/healthz``)."""
        try:
            data = self.request("GET", "/health")
        except HubError as exc:
            if exc.status:
                raise
            if "not JSON" not in str(exc):
                raise
            return {"status": "ok"}
        return data if isinstance(data, dict) else {"status": str(data)}

    def me(self) -> dict[str, Any]:
        data = self.request("GET", "/api/v1/auth/me")
        return data.get("user") if isinstance(data.get("user"), dict) else data

    def find_project(self, slug: str) -> dict[str, Any] | None:
        data = self.request("GET", "/api/v1/projects", params={"slug": slug})
        return next((p for p in data.get("projects") or [] if p.get("slug") == slug), None)

    def get_project_defaults(self) -> dict[str, Any]:
        """Hub-level project creation defaults (``GET /api/v1/admin/project-defaults``)."""
        data = self.request("GET", "/api/v1/admin/project-defaults")
        return data if isinstance(data, dict) else {}

    def get_project_github(self, project_id: str) -> dict[str, Any]:
        """Project GitHub App association status (``GET /api/v1/projects/{id}/github``)."""
        data = self.request("GET", f"/api/v1/projects/{_q(project_id)}/github")
        return data if isinstance(data, dict) else {}

    def list_env(self, project_id: str) -> dict[str, dict[str, Any]]:
        data = self.request("GET", "/api/v1/env", params={"scope": "project", "scopeId": project_id})
        return {e["key"]: e for e in data.get("envVars") or [] if e.get("key")}

    def list_secrets(self, project_id: str) -> list[str]:
        data = self.request("GET", "/api/v1/secrets", params={"scope": "project", "scopeId": project_id})
        return sorted(s.get("key", "") for s in data.get("secrets") or [] if s.get("key"))

    def list_service_accounts(self, project_id: str) -> list[dict[str, Any]]:
        data = self.request("GET", "/api/v1/gcp-service-accounts", params={"scope": "project", "scopeId": project_id})
        return [sa for sa in data.get("items") or [] if isinstance(sa, dict)]

    def list_gcp_service_accounts(self, project_id: str) -> list[dict[str, Any]]:
        """Alias for :meth:`list_service_accounts`."""
        return self.list_service_accounts(project_id)

    def list_users(self, *, search: str = "") -> list[dict[str, Any]]:
        """Users registered on the hub (``GET /api/v1/users``)."""
        data = self.request("GET", "/api/v1/users", params={"search": search or None, "limit": 200})
        return [u for u in data.get("users") or [] if isinstance(u, dict)]

    def find_user_by_email(self, email: str) -> dict[str, Any] | None:
        target = email.strip().lower()
        for user in self.list_users(search=email):
            if str(user.get("email") or "").strip().lower() == target:
                return user
        return None

    def list_roles(self) -> list[dict[str, Any]]:
        """Role definitions on the hub (``GET /api/v1/admin/roles``)."""
        data = self.request("GET", "/api/v1/admin/roles")
        return [r for r in data.get("items") or [] if isinstance(r, dict)]

    def find_role_id(self, name: str, *, scope_type: str = "project") -> str | None:
        for role in self.list_roles():
            if role.get("name") == name and (not scope_type or role.get("scopeType") == scope_type):
                return str(role.get("id") or "") or None
        return None

    def list_project_members(self, project_id: str, *, max_pages: int = 10) -> list[dict[str, Any]]:
        """Direct project membership bindings (``GET /api/v1/projects/{id}/members``)."""
        items: list[dict[str, Any]] = []
        offset = 0
        limit = 200
        for _ in range(max_pages):
            data = self.request(
                "GET",
                f"/api/v1/projects/{_q(project_id)}/members",
                params={"limit": limit, "offset": offset if offset else None},
            )
            page = [m for m in data.get("items") or [] if isinstance(m, dict)]
            items.extend(page)
            total = int(data.get("totalCount") or len(items))
            if not page or len(items) >= total:
                break
            offset += len(page)
        return items

    def get_settings(self, project_id: str) -> dict[str, Any]:
        data = self.request("GET", f"/api/v1/projects/{_q(project_id)}/settings")
        return data.get("settings") if isinstance(data.get("settings"), dict) else data

    def find_template(self, project_id: str, name: str) -> dict[str, Any] | None:
        data = self.request("GET", "/api/v1/templates",
                            params={"scope": "project", "projectId": project_id, "name": name})
        found = next((t for t in data.get("templates") or []
                      if t.get("name") == name and (t.get("scopeId") or t.get("projectId")) == project_id), None)
        if found and "files" not in found:
            full = self.request("GET", f"/api/v1/templates/{_q(found['id'])}")
            found = full.get("template") if isinstance(full.get("template"), dict) else full
        return found

    def find_skill(self, project_id: str, name: str) -> dict[str, Any] | None:
        data = self.request("GET", "/api/v1/skills", params={"scope": "project", "scopeId": project_id, "name": name})
        return next((s for s in data.get("skills") or []
                     if s.get("name") == name and s.get("scopeId") == project_id), None)

    def skill_versions(self, skill_id: str) -> list[dict[str, Any]]:
        data = self.request("GET", f"/api/v1/skills/{_q(skill_id)}/versions")
        return [v for v in data.get("items") or data.get("versions") or [] if isinstance(v, dict)]

    def injected_skills(self, project_id: str) -> list[dict[str, Any]]:
        data = self.request("GET", f"/api/v1/projects/{_q(project_id)}/injected-skills")
        return [e for e in data.get("entries") or [] if isinstance(e, dict)]

    def list_project_providers(self, project_id: str) -> list[dict[str, Any]]:
        """Runtime broker providers linked to a project (``GET /api/v1/projects/{id}/providers``)."""
        data = self.request("GET", f"/api/v1/projects/{_q(project_id)}/providers")
        if not isinstance(data, dict):
            return []
        raw = data.get("providers") or data.get("items") or []
        return [p for p in raw if isinstance(p, dict)]

    def list_runtime_brokers(
        self,
        project_id: str | None = None,
        *,
        name: str = "",
        status: str = "",
    ) -> list[dict[str, Any]]:
        """Registered runtime brokers (``GET /api/v1/runtime-brokers``)."""
        params = {
            "projectId": project_id or None,
            "name": name or None,
            "status": status or None,
        }
        data = self.request("GET", "/api/v1/runtime-brokers", params=params)
        if not isinstance(data, dict):
            return []
        raw = data.get("brokers") or data.get("runtimeBrokers") or data.get("items") or []
        return [b for b in raw if isinstance(b, dict)]

    # -- agent debugging (``agent_exec`` runs ``tmux capture-pane`` or operator-confirmed ``tmux send-keys``)

    def _agent_path(self, project_id: str, agent: str) -> str:
        return f"/api/v1/projects/{_q(project_id)}/agents/{_q(agent)}"

    def list_agents(self, project_id: str, *, max_pages: int = 20) -> list[dict[str, Any]]:
        """Every agent of a project (``GET /api/v1/projects/{id}/agents``, following ``nextCursor``)."""
        agents: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(max_pages):
            data = self.request("GET", f"/api/v1/projects/{_q(project_id)}/agents",
                                params={"limit": 200, "cursor": cursor})
            agents.extend(a for a in data.get("agents") or [] if isinstance(a, dict))
            cursor = str(data.get("nextCursor") or "")
            if not cursor:
                break
        return agents

    def get_agent(self, project_id: str, agent: str) -> dict[str, Any]:
        """One agent by slug or id (``GET /api/v1/projects/{id}/agents/{agent}``)."""
        data = self.request("GET", self._agent_path(project_id, agent))
        return data.get("agent") if isinstance(data.get("agent"), dict) else data

    def agent_logs(self, project_id: str, agent: str, tail: int = 0) -> str:
        """``agent.log`` relayed hub -> broker (``GET .../logs?tail=N``), as ``scion logs`` reads it."""
        data = self.request("GET", self._agent_path(project_id, agent) + "/logs",
                            params={"tail": tail if tail > 0 else None})
        return str(data.get("logs") or "") if isinstance(data, dict) else str(data)

    def agent_exec(self, project_id: str, agent: str, command: list[str], timeout: int = 10) -> dict[str, Any]:
        """``POST .../exec``: used for ``tmux capture-pane`` (``look``) and confirmed ``tmux send-keys`` (``keys``)."""
        return self.request("POST", self._agent_path(project_id, agent) + "/exec",
                            body={"command": command, "timeout": timeout})

    def agent_screen(self, project_id: str, agent: str) -> dict[str, Any]:
        """The terminal screen saved at the agent's last suspend (``GET .../screen``; 404 if none)."""
        return self.request("GET", self._agent_path(project_id, agent) + "/screen")

    def list_conversations(self, project_id: str, *, agent_id: str = "", limit: int = 0) -> list[dict[str, Any]]:
        """The caller's conversations plus the project's group conversations (``scion conversation list``)."""
        data = self.request("GET", "/api/v1/conversations", params={
            "include_project_groups": project_id, "agent_id": agent_id, "limit": limit or None})
        return [c for c in data.get("conversations") or [] if isinstance(c, dict)]

    def conversation_messages(self, conversation_id: str, limit: int = 0) -> list[dict[str, Any]]:
        data = self.request("GET", f"/api/v1/conversations/{_q(conversation_id)}/messages",
                            params={"limit": limit or None})
        return [m for m in data.get("items") or [] if isinstance(m, dict)]

    def list_messages(self, project_id: str, *, agent_id: str = "", limit: int = 0) -> list[dict[str, Any]]:
        """The caller's inbox (hub notifications such as state changes) for a project (``GET /api/v1/messages``)."""
        data = self.request("GET", "/api/v1/messages",
                            params={"project": project_id, "agent": agent_id, "limit": limit or None})
        return [m for m in data.get("items") or [] if isinstance(m, dict)]

    # -- writes -------------------------------------------------------------------------------

    def update_project_defaults(self, *, default_scratchpad: bool | None = None) -> dict[str, Any]:
        """Update hub-level project defaults (``PUT /api/v1/admin/project-defaults``)."""
        body: dict[str, Any] = {}
        if default_scratchpad is not None:
            body["default_scratchpad"] = default_scratchpad
        data = self.request("PUT", "/api/v1/admin/project-defaults", body=body)
        return data if isinstance(data, dict) else {}

    def create_project(
        self,
        name: str,
        *,
        slug: str = "",
        git_remote: str = "",
        workspace_mode: str = "",
        labels: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Create a project on the hub (``POST /api/v1/projects``)."""
        body: dict[str, Any] = {"name": name}
        if slug:
            body["slug"] = slug
        if git_remote:
            body["gitRemote"] = git_remote
        if workspace_mode:
            body["workspaceMode"] = workspace_mode
        if labels:
            body["labels"] = dict(labels)
        data = self.request("POST", "/api/v1/projects", body=body)
        return data.get("project") if isinstance(data.get("project"), dict) else data

    def update_project(self, project_id: str, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Patch mutable fields on a project (``PATCH /api/v1/projects/{id}``)."""
        data = self.request("PATCH", f"/api/v1/projects/{_q(project_id)}", body=dict(updates))
        return data.get("project") if isinstance(data.get("project"), dict) else data

    def set_env(self, project_id: str, key: str, value: str) -> None:
        self.request("PUT", f"/api/v1/env/{_q(key)}",
                     body={"value": value, "scope": "project", "scopeId": project_id, "injectionMode": "always"})

    def register_service_account(self, project_id: str, email: str, gcp_project: str, display_name: str) -> dict:
        data = self.request("POST", "/api/v1/gcp-service-accounts", params={"scope": "project", "scopeId": project_id},
                            body={"email": email, "projectId": gcp_project, "displayName": display_name})
        return data.get("serviceAccount") if isinstance(data.get("serviceAccount"), dict) else data

    def register_gcp_service_account(
        self, project_id: str, email: str, gcp_project: str, display_name: str
    ) -> dict[str, Any]:
        """Alias for :meth:`register_service_account`."""
        return self.register_service_account(project_id, email, gcp_project, display_name)

    def verify_service_account(self, project_id: str, sa_id: str) -> dict[str, Any]:
        return self.request("POST", f"/api/v1/projects/{_q(project_id)}/gcp-service-accounts/{_q(sa_id)}/verify")

    def verify_gcp_service_account(self, project_id: str, sa_id: str) -> dict[str, Any]:
        """Alias for :meth:`verify_service_account`."""
        return self.verify_service_account(project_id, sa_id)

    def add_project_member(
        self,
        project_id: str,
        *,
        role_definition_id: str,
        principal_type: str,
        principal_id: str,
    ) -> dict[str, Any]:
        """Grant a project membership role binding (``POST /api/v1/projects/{id}/members``)."""
        return self.request(
            "POST",
            f"/api/v1/projects/{_q(project_id)}/members",
            body={
                "roleDefinitionId": role_definition_id,
                "principalType": principal_type,
                "principalId": principal_id,
            },
        )

    def ensure_project_member_role(
        self,
        project_id: str,
        *,
        email: str,
        role_name: str = "project-viewer",
        user_id: str = "",
        role_definition_id: str = "",
    ) -> dict[str, Any]:
        """Ensure ``email`` holds ``role_name`` on ``project_id`` (idempotent).

        Returns ``{"status": "present" | "granted" | "user-missing", ...}``.
        """
        resolved_uid = user_id
        if not resolved_uid:
            user = self.find_user_by_email(email)
            if user is None:
                return {"status": "user-missing", "email": email, "role": role_name}
            resolved_uid = str(user.get("id") or "")
        role_id = role_definition_id or self.find_role_id(role_name, scope_type="project")
        if not role_id:
            raise HubError(f"role definition {role_name!r} not found on hub (/api/v1/admin/roles)")
        members = self.list_project_members(project_id)
        target_email = email.strip().lower()
        for member in members:
            if member.get("principalType") != "user":
                continue
            pid = str(member.get("principalId") or "")
            if pid != resolved_uid and pid.lower() != target_email:
                continue
            if member.get("roleName") == role_name or member.get("roleDefinitionId") == role_id:
                return {"status": "present", "email": email, "role": role_name, "bindingId": member.get("id") or ""}
        binding = self.add_project_member(
            project_id,
            role_definition_id=role_id,
            principal_type="user",
            principal_id=resolved_uid,
        )
        return {"status": "granted", "email": email, "role": role_name, "bindingId": binding.get("id") or ""}

    def add_project_provider(
        self, project_id: str, broker_id: str, *, local_path: str = ""
    ) -> dict[str, Any]:
        """Attach a runtime broker as a provider on ``project_id`` (``POST /api/v1/projects/{id}/providers``)."""
        body: dict[str, Any] = {"brokerId": broker_id}
        if local_path:
            body["localPath"] = local_path
        data = self.request("POST", f"/api/v1/projects/{_q(project_id)}/providers", body=body)
        return data.get("provider") if isinstance(data.get("provider"), dict) else data

    def set_project_default_broker(self, project_id: str, broker_id: str) -> dict[str, Any]:
        """Set a project's default runtime broker (``PATCH /api/v1/projects/{id}``)."""
        return self.update_project(project_id, {"defaultRuntimeBrokerId": broker_id})

    def put_settings(self, project_id: str, settings: Mapping[str, Any]) -> None:
        self.request("PUT", f"/api/v1/projects/{_q(project_id)}/settings", body=dict(settings))

    def create_template(self, project_id: str, name: str, harness: str) -> dict[str, Any]:
        data = self.request("POST", "/api/v1/templates",
                            body={"name": name, "harness": harness, "scope": "project", "projectId": project_id})
        return data.get("template") if isinstance(data.get("template"), dict) else data

    def upload_template(self, template_id: str, files: list[FileEntry]) -> dict[str, Any]:
        upload = self.request("POST", f"/api/v1/templates/{_q(template_id)}/upload",
                              body={"files": [{"path": f.path, "size": f.size} for f in files]})
        self._upload_files(upload.get("uploadUrls") or [], files)
        return self.request("POST", f"/api/v1/templates/{_q(template_id)}/finalize", body={
            "manifest": {"files": [f.manifest() for f in files]},
            "uploadId": upload.get("uploadId") or "",
        })

    def create_skill(self, project_id: str, name: str, description: str) -> dict[str, Any]:
        data = self.request("POST", "/api/v1/skills", body={
            "name": name, "description": description, "scope": "project", "scopeId": project_id})
        return data.get("skill") if isinstance(data.get("skill"), dict) else data

    def publish_skill(self, skill_id: str, version: str, files: list[FileEntry]) -> dict[str, Any]:
        pub = self.request("POST", f"/api/v1/skills/{_q(skill_id)}/versions",
                           body={"version": version, "files": [{"path": f.path, "size": f.size} for f in files]})
        self._upload_files(pub.get("uploadUrls") or [], files)
        return self.request("POST", f"/api/v1/skills/{_q(skill_id)}/finalize", body={
            "version": version, "manifest": {"files": [f.manifest() for f in files]}})

    def inject_skill(self, project_id: str, skill_uri: str) -> None:
        self.request("POST", f"/api/v1/projects/{_q(project_id)}/injected-skills", body={"skillUri": skill_uri})

    def create_agent(self, project_id: str, body: Mapping[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return self.request("POST", f"/api/v1/projects/{_q(project_id)}/agents", body=dict(body), timeout=timeout)

    def delete_agent(self, project_id: str, agent: str) -> dict[str, Any]:
        """Delete an agent by slug or id (``DELETE /api/v1/projects/{id}/agents/{agent}``)."""
        data = self.request("DELETE", self._agent_path(project_id, agent))
        return data if isinstance(data, dict) else {}

    def _upload_files(self, urls: list[dict[str, Any]], files: list[FileEntry]) -> None:
        by_path = {f.path: f for f in files}
        for info in urls:
            entry = by_path.get(info.get("path", ""))
            if entry is None:
                raise HubError(f"the hub asked for an unknown file {info.get('path')!r}")
            self.upload(info["url"], info.get("method") or "PUT", info.get("headers"), entry.data)


def _q(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


@dataclass(frozen=True)
class FileEntry:
    """One template or skill file: path relative to its directory, size, ``sha256:<hex>``, mode."""

    path: str
    size: int
    hash: str
    mode: str
    data: bytes = field(repr=False)

    def manifest(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "hash": self.hash, "mode": self.mode}


def collect_files(directory: Path, exclude_dirs: tuple[str, ...] = ()) -> list[FileEntry]:
    """Regular files under ``directory`` (no symlinks), sorted by path, minus top-level ``exclude_dirs``."""
    files: list[FileEntry] = []
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(directory).as_posix()
        if rel.split("/", 1)[0] in exclude_dirs or "__pycache__" in rel.split("/"):
            continue
        data = path.read_bytes()
        mode = "0755" if os.access(path, os.X_OK) else "0644"
        files.append(FileEntry(rel, len(data), "sha256:" + hashlib.sha256(data).hexdigest(), mode, data))
    return files


def manifest_differences(local: list[FileEntry], remote: list[dict[str, Any]] | None) -> list[str]:
    """Paths that differ between local files and a hub manifest (``files[].hash`` / ``mode``).

    The hub warns against comparing whole-content hashes (two hash versions exist), so files are
    compared one by one. ``remote=None`` (no manifest returned) counts as different.
    """
    if remote is None:
        return ["(no manifest on the hub)"]
    theirs = {f.get("path"): f for f in remote if isinstance(f, dict)}
    diffs = []
    for f in local:
        other = theirs.pop(f.path, None)
        if other is None:
            diffs.append(f"+{f.path}")
        elif other.get("hash") != f.hash or (other.get("mode") and other.get("mode") != f.mode):
            diffs.append(f"~{f.path}")
    diffs.extend(f"-{p}" for p in sorted(p for p in theirs if p))
    return diffs
