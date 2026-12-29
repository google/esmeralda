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

"""Verify Google end-user credentials independently of the workload's caller identity.

ID tokens are signature-checked with cached Google certificates (or an offline certificate
file). Optional OAuth access-token introspection is disabled by default. Neither decoded
payloads, opaque credentials nor AUTHZ_MOCK_USER establish an authenticated user.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from google.auth import jwt

USER_TOKEN_HEADER = "X-User-Token"
LEGACY_USER_TOKEN_HEADER = "User-Auth-Token"
USER_TOKEN_HEADER_ENV = "USER_CREDENTIAL_HEADER"
SPIFFE_ID_HEADER = "X-Agent-Spiffe-Id"
ENFORCE_ENV = "MCP_ENFORCE_USER_AUTH"
ALLOWED_DOMAINS_ENV = "MCP_ALLOWED_USER_DOMAINS"
ALLOWED_AUDIENCES_ENV = "MCP_ALLOWED_USER_AUDIENCES"
CERTS_FILE_ENV = "MCP_USER_TOKEN_CERTS_FILE"
CERTS_JSON_ENV = "MCP_USER_TOKEN_CERTS_JSON"
ALLOW_ACCESS_TOKENS_ENV = "MCP_ALLOW_ACCESS_TOKENS"
GCLOUD_AUDIENCE = "32555940559.apps.googleusercontent.com"
GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v1/certs"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
ISSUERS = ("accounts.google.com", "https://accounts.google.com")
MAX_TOKEN_BYTES = 16384


class AuthorizationError(PermissionError):
    """A credential-free rejection suitable for returning to the caller."""

    def __init__(self, reason: str, *, status_code: int = 403) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status_code = status_code


@dataclass(frozen=True)
class VerifiedCaller:
    user_identity: str | None = None
    email: str | None = None
    # This header is a declaration only; CallerGuard authenticates the workload separately.
    agent_spiffe_id: str | None = None
    claims: Mapping[str, Any] = field(default_factory=dict, repr=False)
    enforced: bool = False


def is_service_account_email(value: str | None) -> bool:
    return isinstance(value, str) and value.strip().lower().endswith("gserviceaccount.com")


def user_token_headers() -> list[str]:
    configured = os.environ.get(USER_TOKEN_HEADER_ENV, "").strip() or USER_TOKEN_HEADER
    return list(dict.fromkeys([configured, USER_TOKEN_HEADER, LEGACY_USER_TOKEN_HEADER]))


def _read_token(headers: Mapping[str, str] | Iterable[tuple[str, str]] | None) -> str:
    names = {n.lower() for n in user_token_headers()}
    items = headers.items() if isinstance(headers, Mapping) else headers or ()
    values = [v.strip() for k, v in items if k.lower() in names and v.strip()]
    values = [v[7:].strip() if v[:7].lower() == "bearer " else v for v in values]
    if len(set(values)) > 1:
        raise AuthorizationError("Conflicting user credential headers", status_code=401)
    return values[0] if values else ""


def _csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip() for v in value.split(",") if v.strip())


class UserTokenVerifier:
    """A process-local verifier. Certificate and introspection caches never store raw tokens.

    ``certs``, ``certs_file`` and ``certs_json`` are mutually exclusive sources for a kid -> PEM
    certificate/public-key mapping. Offline keys are operator-controlled and must be refreshed
    when Google rotates them; restart the service after replacing a file. An offline source never
    falls back to a network fetch.
    """

    def __init__(
        self, *, allowed_audiences: Iterable[str], allowed_domains: Iterable[str],
        certs: Mapping[str, str] | None = None, certs_file: str = "", certs_json: str = "",
        allow_access_tokens: bool = False,
    ) -> None:
        self.audiences = tuple(a.strip() for a in allowed_audiences if a.strip())
        domains = {d.strip().lower().lstrip("@") for d in allowed_domains if d.strip()}
        self.domains = frozenset(d for d in domains if re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", d))
        self.allow_access_tokens = allow_access_tokens
        if sum((certs is not None, bool(certs_file), bool(certs_json))) > 1:
            raise ValueError("Configure only one offline certificate source")
        self._certs = dict(certs) if certs is not None else None
        self._static = certs is not None or bool(certs_file) or bool(certs_json)
        if certs_file:
            self._certs = json.loads(Path(certs_file).read_text())
        elif certs_json:
            self._certs = json.loads(certs_json)
        self._certs_until = 0.0
        self._keys_retry_after = 0.0
        self._access: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = threading.RLock()

    def _keys(self) -> Mapping[str, str]:
        with self._lock:
            if self._static:
                if not isinstance(self._certs, dict) or not self._certs:
                    raise AuthorizationError("User token signing keys not configured", status_code=503)
                return self._certs
            if self._certs and time.monotonic() < self._certs_until:
                return self._certs
            if time.monotonic() < self._keys_retry_after:
                raise AuthorizationError("User token signing keys unavailable", status_code=503)
            try:
                with urlopen(GOOGLE_CERTS_URL, timeout=5) as response:
                    keys = json.loads(response.read(262145))
                    cache_control = response.headers.get("Cache-Control", "")
                if not isinstance(keys, dict) or not keys or not all(isinstance(v, str) for v in keys.values()):
                    raise ValueError("Invalid certificates")
                age = re.search(r"(?:^|[,\s])max-age=(\d+)", cache_control)
                ttl = min(int(age.group(1)), 86400) if age else 300
                self._certs, self._certs_until = keys, time.monotonic() + ttl
                return keys
            except Exception:
                # Fail closed without queuing one outbound timeout per concurrent request.
                self._keys_retry_after = time.monotonic() + 5
                raise AuthorizationError("User token signing keys unavailable", status_code=503) from None

    def _access_claims(self, token: str) -> dict[str, Any]:
        if not self.allow_access_tokens:
            raise AuthorizationError("OAuth access tokens are disabled", status_code=401)
        key = hashlib.sha256(token.encode()).hexdigest()
        with self._lock:
            cached = self._access.get(key)
            if cached and cached[0] > time.time():
                self._access.move_to_end(key)
                return dict(cached[1])
        try:
            request = Request(TOKENINFO_URL, data=urlencode({"access_token": token}).encode(), method="POST")
            with urlopen(request, timeout=5) as response:
                raw = json.loads(response.read(65537))
            remaining = int(raw["expires_in"])
            if remaining <= 0:
                raise ValueError("Expired")
            verified_email = raw.get("email_verified", raw.get("verified_email"))
            claims = {
                **raw, "iss": "https://accounts.google.com", "exp": time.time() + remaining,
                "iat": time.time() - 1, "aud": raw.get("aud") or raw.get("audience"),
                "sub": raw.get("sub") or raw.get("user_id"),
                "email_verified": verified_email is True or verified_email == "true",
            }
            self._check_claims(claims)
        except AuthorizationError:
            raise
        except Exception:
            raise AuthorizationError("User access token validation failed", status_code=401) from None
        with self._lock:
            self._access[key] = (claims["exp"], claims)
            self._access.move_to_end(key)
            while len(self._access) > 256:
                self._access.popitem(last=False)
        return dict(claims)

    def _check_claims(self, claims: Mapping[str, Any]) -> None:
        now = time.time()
        exp, issued = claims.get("exp"), claims.get("iat")
        if (type(exp) not in (int, float) or not math.isfinite(exp) or exp <= now
                or type(issued) not in (int, float) or not math.isfinite(issued) or issued > now):
            raise AuthorizationError("Invalid or expired user token", status_code=401)
        not_before = claims.get("nbf", issued)
        if type(not_before) not in (int, float) or not math.isfinite(not_before) or not_before > now:
            raise AuthorizationError("User token is not yet valid", status_code=401)
        if claims.get("iss") not in ISSUERS or claims.get("aud") not in self.audiences:
            raise AuthorizationError("Invalid user token issuer or audience", status_code=401)
        email, subject = claims.get("email"), claims.get("sub")
        if (not isinstance(subject, str) or not subject or not isinstance(email, str)
                or email.count("@") != 1 or not email.partition("@")[0]):
            raise AuthorizationError("User token requires a subject and email", status_code=401)
        if is_service_account_email(email) or is_service_account_email(subject):
            raise AuthorizationError("Service account tokens cannot represent end users", status_code=403)
        if claims.get("email_verified") is not True:
            raise AuthorizationError("User email is not verified", status_code=403)
        domain = email.rpartition("@")[2].lower()
        if domain not in self.domains:
            raise AuthorizationError("User domain is not allowed", status_code=403)

    def verify(self, token: str) -> dict[str, Any]:
        if not self.domains or not self.audiences:
            raise AuthorizationError("User token domains and audiences must be configured", status_code=403)
        if len(token) > MAX_TOKEN_BYTES:
            raise AuthorizationError("User token is too large", status_code=401)
        if token.count(".") != 2:
            claims = self._access_claims(token)
        else:
            try:
                # Never honor token-supplied jku/x5u or accept symmetric/unsigned algorithms.
                header = jwt.decode_header(token)
                if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
                    raise ValueError("Unsupported token")
                keys = self._keys()
                if header["kid"] not in keys:
                    raise ValueError("Unknown signing key")
                claims = jwt.decode(token, certs=keys, audience=list(self.audiences))
            except AuthorizationError:
                raise
            except Exception:
                raise AuthorizationError("Invalid user token signature or claims", status_code=401) from None
        self._check_claims(claims)
        return claims


@lru_cache(maxsize=16)
def _verifier(
    audiences: tuple[str, ...], domains: tuple[str, ...], certs_file: str, certs_json: str, access: bool,
) -> UserTokenVerifier:
    return UserTokenVerifier(allowed_audiences=audiences, allowed_domains=domains,
                             certs_file=certs_file, certs_json=certs_json, allow_access_tokens=access)


def verify_request(
    headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None, *, enforce: bool | None = None,
    allowed_domains: Iterable[str] | None = None, allowed_audiences: Iterable[str] | None = None,
    verifier: UserTokenVerifier | None = None,
) -> VerifiedCaller:
    """Require a valid token when enforced; validate any credential present even in optional mode."""
    required = enforce if enforce is not None else os.environ.get(ENFORCE_ENV, "").strip().lower() in (
        "1", "true", "yes", "on"
    )
    token = _read_token(headers)
    if not token:
        if required:
            raise AuthorizationError("Missing required user credential", status_code=401)
        return VerifiedCaller(enforced=False)
    if verifier is None:
        audiences = tuple(allowed_audiences) if allowed_audiences is not None else _csv(
            os.environ.get(ALLOWED_AUDIENCES_ENV, ""))
        domains = tuple(allowed_domains) if allowed_domains is not None else _csv(
            os.environ.get(ALLOWED_DOMAINS_ENV, ""))
        try:
            verifier = _verifier(audiences, domains, os.environ.get(CERTS_FILE_ENV, ""),
                                 os.environ.get(CERTS_JSON_ENV, ""),
                                 os.environ.get(ALLOW_ACCESS_TOKENS_ENV, "").lower() == "true")
        except (OSError, ValueError):
            raise AuthorizationError("User token verifier configuration is unavailable", status_code=503) from None
    claims = verifier.verify(token)
    return VerifiedCaller(user_identity=claims["sub"], email=claims["email"], claims=claims, enforced=required)
