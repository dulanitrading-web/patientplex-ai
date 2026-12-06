"""Structured logging, request-ID middleware, credential checks and health probe.

All tests use the in-memory SQLite database from conftest.py.
"""

import logging
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.config import settings


# ============================================================ Request-ID middleware


async def test_request_id_header_added_to_response(client):
    """Every response must carry an X-Request-ID header."""
    resp = await client.get("/api/v1/cron/keep-alive")
    assert resp.status_code == 200
    rid = resp.headers.get("x-request-id")
    assert rid, "X-Request-ID header missing from response"
    assert len(rid) == 32  # uuid4 hex


async def test_client_request_id_echoed_back(client):
    """When the client sends X-Request-ID, the same value is returned."""
    custom_id = "my-trace-abc-123"
    resp = await client.get("/api/v1/cron/keep-alive", headers={"X-Request-ID": custom_id})
    assert resp.status_code == 200
    assert resp.headers.get("x-request-id") == custom_id


async def test_different_requests_get_different_ids(client):
    """Two requests without a client ID get distinct server-generated IDs."""
    r1 = await client.get("/api/v1/cron/keep-alive")
    r2 = await client.get("/api/v1/cron/keep-alive")
    assert r1.headers["x-request-id"] != r2.headers["x-request-id"]


# ============================================================ Credential checks


async def test_credential_check_warns_missing_ai_keys(caplog, monkeypatch):
    """When neither ANTHROPIC_API_KEY nor CLAUDE_API_KEY is set, warn."""
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", "")

    from app.core.credential_check import check_credentials

    with caplog.at_level(logging.WARNING, logger="patientplex.credentials"):
        await check_credentials()

    assert any("ANTHROPIC_API_KEY" in r.message for r in caplog.records)


async def test_credential_check_warns_resend_missing(caplog, monkeypatch):
    """When EMAIL_PROVIDER=resend but RESEND_API_KEY is empty, warn."""
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "resend")
    monkeypatch.setattr(settings, "RESEND_API_KEY", "")
    # Suppress other warnings to keep assertions clean
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")

    from app.core.credential_check import check_credentials

    with caplog.at_level(logging.WARNING, logger="patientplex.credentials"):
        await check_credentials()

    assert any("RESEND_API_KEY" in r.message for r in caplog.records)


async def test_credential_check_warns_smtp_missing(caplog, monkeypatch):
    """When EMAIL_PROVIDER=smtp but SMTP_HOST is empty, warn."""
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "SMTP_HOST", "")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")

    from app.core.credential_check import check_credentials

    with caplog.at_level(logging.WARNING, logger="patientplex.credentials"):
        await check_credentials()

    assert any("SMTP_HOST" in r.message for r in caplog.records)


async def test_credential_check_warns_whatsapp_missing(caplog, monkeypatch):
    """When WHATSAPP_API_TOKEN is not set, warn."""
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "SMTP_HOST", "localhost")

    from app.core.credential_check import check_credentials

    with caplog.at_level(logging.WARNING, logger="patientplex.credentials"):
        await check_credentials()

    assert any("WHATSAPP_API_TOKEN" in r.message for r in caplog.records)


async def test_credential_check_whatsapp_expired_token(caplog, monkeypatch):
    """When the WhatsApp token is expired, log CRITICAL."""
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "expired-token")
    monkeypatch.setattr(settings, "META_APP_ID", "123456")
    monkeypatch.setattr(settings, "META_APP_SECRET", "abcdef")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "SMTP_HOST", "localhost")

    expired_response = httpx.Response(
        200,
        json={
            "data": {
                "is_valid": True,
                "expires_at": int(time.time()) - 86400,  # Expired yesterday
            }
        },
    )

    from app.core.credential_check import check_credentials

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=expired_response):
        with caplog.at_level(logging.CRITICAL, logger="patientplex.credentials"):
            await check_credentials()

    assert any("EXPIRED" in r.message and r.levelno == logging.CRITICAL for r in caplog.records)


async def test_credential_check_whatsapp_invalid_token(caplog, monkeypatch):
    """When the WhatsApp token is marked invalid by Meta, log CRITICAL."""
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "invalid-token")
    monkeypatch.setattr(settings, "META_APP_ID", "123456")
    monkeypatch.setattr(settings, "META_APP_SECRET", "abcdef")
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "SMTP_HOST", "localhost")

    invalid_response = httpx.Response(
        200,
        json={
            "data": {
                "is_valid": False,
                "expires_at": 0,
            }
        },
    )

    from app.core.credential_check import check_credentials

    with patch("httpx.AsyncClient.get", new_callable=AsyncMock, return_value=invalid_response):
        with caplog.at_level(logging.CRITICAL, logger="patientplex.credentials"):
            await check_credentials()

    assert any("INVALID" in r.message and r.levelno == logging.CRITICAL for r in caplog.records)


async def test_credential_check_no_secrets_logged(caplog, monkeypatch):
    """Credential checks must never log actual secret values."""
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", "")
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "super-secret-token-xyz")
    monkeypatch.setattr(settings, "META_APP_ID", "")
    monkeypatch.setattr(settings, "META_APP_SECRET", "")
    monkeypatch.setattr(settings, "EMAIL_PROVIDER", "smtp")
    monkeypatch.setattr(settings, "SMTP_HOST", "localhost")

    from app.core.credential_check import check_credentials

    with caplog.at_level(logging.DEBUG, logger="patientplex.credentials"):
        await check_credentials()

    full_log = caplog.text
    assert "super-secret-token-xyz" not in full_log


# ============================================================ Health check with unreachable DB


async def test_health_check_degraded_when_db_unreachable(client, monkeypatch):
    """The root health check should return 'degraded' when DB is down."""
    from app.db import session as db_session_module

    class BrokenFactory:
        def __call__(self):
            raise OSError("connection refused")

    monkeypatch.setattr(db_session_module, "async_session_factory", BrokenFactory())
    resp = await client.get("/")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["database"] == "unreachable"
