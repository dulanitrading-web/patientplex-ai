"""Renewable credentials for the GA4 Data API.

The GA4 Data API (runReport / batchRunReports / runRealtimeReport) needs an
OAuth 2.0 access token with the ``analytics.readonly`` scope. Access tokens
live ~1 hour, so pasting one into an environment variable can never work
durably. This module mints and caches tokens from a renewable source:

1. ``GA4_SERVICE_ACCOUNT_JSON`` (preferred) — a service account key, raw JSON
   or base64-encoded JSON. A signed JWT is exchanged at Google's token
   endpoint (RFC 7523 JWT bearer grant). The service account's email must be
   added as a Viewer on the GA4 property.
2. ``GA4_OAUTH_REFRESH_TOKEN`` + ``GOOGLE_CLIENT_ID`` / ``GOOGLE_CLIENT_SECRET``
   — exchanged at the token endpoint with ``grant_type=refresh_token``.
3. ``GA4_OAUTH_TOKEN`` — LEGACY last resort. A raw access token that expires
   and cannot be renewed here. Used only when nothing else is configured.

Tokens are cached in-process until shortly before expiry. Token values,
private keys and refresh tokens are never logged or returned to callers.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Callable

import httpx
import jwt

from app.core.config import settings

logger = logging.getLogger(__name__)

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GA4_SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"

# Renew this many seconds before the token's stated expiry.
EXPIRY_SKEW_SECONDS = 300
SA_ASSERTION_LIFETIME = 3600

SOURCE_SERVICE_ACCOUNT = "service_account"
SOURCE_REFRESH_TOKEN = "oauth_refresh_token"
SOURCE_LEGACY_ACCESS_TOKEN = "legacy_access_token"

# Truthful availability states shared with ga4_service / the UI.
STATE_NOT_CONFIGURED = "not_configured"
STATE_CREDENTIAL_INVALID = "credential_invalid"
STATE_CREDENTIAL_EXPIRED = "credential_expired"
STATE_PERMISSION_DENIED = "permission_denied"
STATE_PROVIDER_ERROR = "provider_error"

# Indirection so tests can control the clock.
now: Callable[[], float] = time.time


class GA4Error(Exception):
    """A classified GA4 failure. ``message`` must never contain secrets."""

    def __init__(
        self,
        state: str,
        message: str,
        *,
        reason: str | None = None,
        missing: list[str] | None = None,
        http_status: int | None = None,
    ):
        super().__init__(message)
        self.state = state
        self.message = message
        self.reason = reason
        self.missing = missing or []
        self.http_status = http_status


@dataclass
class _CachedToken:
    access_token: str
    expires_at: float  # epoch seconds; 0 = unknown


def _decode_service_account(raw: str) -> dict:
    """Parse GA4_SERVICE_ACCOUNT_JSON (raw JSON or base64 JSON)."""
    text = raw.strip()
    if not text.startswith("{"):
        try:
            padded = text + "=" * (-len(text) % 4)
            try:
                text = base64.b64decode(padded, validate=True).decode("utf-8")
            except (binascii.Error, ValueError):
                text = base64.urlsafe_b64decode(padded).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            raise GA4Error(
                STATE_CREDENTIAL_INVALID,
                "GA4_SERVICE_ACCOUNT_JSON is neither JSON nor base64-encoded JSON.",
                reason="service_account_unparseable",
            )
    try:
        info = json.loads(text)
    except ValueError:
        raise GA4Error(
            STATE_CREDENTIAL_INVALID,
            "GA4_SERVICE_ACCOUNT_JSON is not valid JSON.",
            reason="service_account_unparseable",
        )
    if not isinstance(info, dict):
        raise GA4Error(
            STATE_CREDENTIAL_INVALID,
            "GA4_SERVICE_ACCOUNT_JSON must be a JSON object (the downloaded key file).",
            reason="service_account_unparseable",
        )
    missing = [k for k in ("client_email", "private_key") if not info.get(k)]
    if missing or (info.get("type") and info.get("type") != "service_account"):
        raise GA4Error(
            STATE_CREDENTIAL_INVALID,
            "GA4_SERVICE_ACCOUNT_JSON is not a service account key "
            f"(missing or wrong fields: {', '.join(missing) or 'type'}).",
            reason="service_account_incomplete",
        )
    return info


def _fingerprint(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


class GA4CredentialProvider:
    """Resolves the configured credential source and returns access tokens."""

    def __init__(self, client_factory: Callable[[], httpx.AsyncClient] | None = None):
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=15))
        self._cache: _CachedToken | None = None
        self._cache_key: str | None = None
        self._lock = asyncio.Lock()

    # ─── Configuration ───

    @staticmethod
    def source() -> str | None:
        """Which credential source is configured, by priority. None if none."""
        if settings.GA4_SERVICE_ACCOUNT_JSON.strip():
            return SOURCE_SERVICE_ACCOUNT
        if settings.GA4_OAUTH_REFRESH_TOKEN.strip():
            return SOURCE_REFRESH_TOKEN
        if settings.GA4_OAUTH_TOKEN.strip():
            return SOURCE_LEGACY_ACCESS_TOKEN
        return None

    @classmethod
    def missing_config(cls) -> list[str]:
        """Names (never values) of settings needed before reporting can work."""
        missing: list[str] = []
        if not settings.GA4_PROPERTY_ID.strip():
            missing.append("GA4_PROPERTY_ID")
        src = cls.source()
        if src is None:
            missing.append("GA4_SERVICE_ACCOUNT_JSON")
        elif src == SOURCE_REFRESH_TOKEN:
            if not settings.GOOGLE_CLIENT_ID.strip():
                missing.append("GOOGLE_CLIENT_ID")
            if not settings.GOOGLE_CLIENT_SECRET.strip():
                missing.append("GOOGLE_CLIENT_SECRET")
        return missing

    def _current_key(self, src: str | None) -> str:
        return _fingerprint(
            src or "",
            settings.GA4_SERVICE_ACCOUNT_JSON,
            settings.GA4_OAUTH_REFRESH_TOKEN,
            settings.GA4_OAUTH_TOKEN,
            settings.GOOGLE_CLIENT_ID,
        )

    # ─── Tokens ───

    def invalidate(self) -> None:
        """Drop the cached token (e.g. after the Data API rejected it)."""
        self._cache = None

    async def get_access_token(self) -> tuple[str, str]:
        """Return ``(access_token, source)``; raises GA4Error on failure."""
        src = self.source()
        if src is None:
            raise GA4Error(
                STATE_NOT_CONFIGURED,
                "No GA4 Data API credential is configured.",
                missing=self.missing_config(),
            )

        if src == SOURCE_LEGACY_ACCESS_TOKEN:
            # Cannot be renewed; returned as-is. A 401 from Google is reported
            # as credential_expired by the caller.
            return settings.GA4_OAUTH_TOKEN.strip(), src

        async with self._lock:
            key = self._current_key(src)
            if key != self._cache_key:
                self._cache = None
                self._cache_key = key
            cached = self._cache
            if cached and cached.expires_at - EXPIRY_SKEW_SECONDS > now():
                return cached.access_token, src

            if src == SOURCE_SERVICE_ACCOUNT:
                token = await self._mint_service_account_token()
            else:
                token = await self._refresh_oauth_token()
            self._cache = token
            return token.access_token, src

    async def _mint_service_account_token(self) -> _CachedToken:
        info = _decode_service_account(settings.GA4_SERVICE_ACCOUNT_JSON)
        token_uri = info.get("token_uri") or GOOGLE_TOKEN_URL
        issued = int(now())
        claims = {
            "iss": info["client_email"],
            "scope": GA4_SCOPE,
            "aud": token_uri,
            "iat": issued,
            "exp": issued + SA_ASSERTION_LIFETIME,
        }
        headers = {"kid": info["private_key_id"]} if info.get("private_key_id") else None
        try:
            assertion = jwt.encode(claims, info["private_key"], algorithm="RS256", headers=headers)
        except Exception:
            raise GA4Error(
                STATE_CREDENTIAL_INVALID,
                "The private_key in GA4_SERVICE_ACCOUNT_JSON could not be used to sign a token.",
                reason="service_account_bad_key",
            )
        return await self._token_request(
            token_uri,
            {"grant_type": JWT_BEARER_GRANT, "assertion": assertion},
            SOURCE_SERVICE_ACCOUNT,
        )

    async def _refresh_oauth_token(self) -> _CachedToken:
        missing = [
            n for n in ("GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET")
            if not getattr(settings, n).strip()
        ]
        if missing:
            raise GA4Error(
                STATE_NOT_CONFIGURED,
                "GA4_OAUTH_REFRESH_TOKEN is set but the OAuth client is not.",
                missing=missing,
            )
        return await self._token_request(
            GOOGLE_TOKEN_URL,
            {
                "grant_type": "refresh_token",
                "refresh_token": settings.GA4_OAUTH_REFRESH_TOKEN.strip(),
                "client_id": settings.GOOGLE_CLIENT_ID.strip(),
                "client_secret": settings.GOOGLE_CLIENT_SECRET.strip(),
            },
            SOURCE_REFRESH_TOKEN,
        )

    async def _token_request(self, url: str, form: dict, src: str) -> _CachedToken:
        try:
            async with self._client_factory() as client:
                resp = await client.post(url, data=form)
        except httpx.HTTPError as exc:
            logger.warning("GA4 token exchange network error (%s): %s", src, type(exc).__name__)
            raise GA4Error(
                STATE_PROVIDER_ERROR,
                "Could not reach Google's token endpoint.",
                reason="token_endpoint_unreachable",
            )

        try:
            payload = resp.json()
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}

        if resp.status_code == 200 and payload.get("access_token"):
            expires_in = payload.get("expires_in")
            try:
                lifetime = float(expires_in) if expires_in is not None else 3600.0
            except (TypeError, ValueError):
                lifetime = 3600.0
            logger.info("GA4 access token renewed via %s (expires_in=%ss)", src, int(lifetime))
            return _CachedToken(payload["access_token"], now() + lifetime)

        error = str(payload.get("error") or "")
        logger.warning(
            "GA4 token exchange failed (%s): http=%s error=%s",
            src, resp.status_code, error or "unknown",
        )
        if resp.status_code >= 500 or resp.status_code == 429:
            raise GA4Error(
                STATE_PROVIDER_ERROR,
                f"Google's token endpoint returned HTTP {resp.status_code}.",
                reason="token_endpoint_error",
                http_status=resp.status_code,
            )
        if error == "invalid_grant" and src == SOURCE_REFRESH_TOKEN:
            raise GA4Error(
                STATE_CREDENTIAL_EXPIRED,
                "GA4_OAUTH_REFRESH_TOKEN was rejected by Google (expired or revoked).",
                reason="invalid_grant",
                http_status=resp.status_code,
            )
        if error == "invalid_grant":
            raise GA4Error(
                STATE_CREDENTIAL_INVALID,
                "Google rejected the service account key (deleted/disabled key, or server clock skew).",
                reason="invalid_grant",
                http_status=resp.status_code,
            )
        if error in ("invalid_client", "unauthorized_client"):
            raise GA4Error(
                STATE_CREDENTIAL_INVALID,
                "Google rejected the OAuth client credentials.",
                reason=error,
                http_status=resp.status_code,
            )
        raise GA4Error(
            STATE_CREDENTIAL_INVALID,
            f"Google's token endpoint rejected the credential (HTTP {resp.status_code}).",
            reason=error or "token_rejected",
            http_status=resp.status_code,
        )


ga4_credentials = GA4CredentialProvider()
