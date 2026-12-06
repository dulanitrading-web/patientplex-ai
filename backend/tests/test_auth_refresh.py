"""Tests for refresh token rotation and short-lived access tokens."""

import uuid
from datetime import timedelta

import pytest

from app.core.security import create_access_token, create_refresh_token, verify_token


@pytest.mark.asyncio
async def test_login_returns_both_tokens(client):
    """Login should return both access_token and refresh_token."""
    await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Refresh",
        "email": "refresh@test.com",
        "phone": "+919876543210",
        "password": "Pass123!",
    })
    resp = await client.post("/api/v1/auth/login", json={
        "email": "refresh@test.com",
        "password": "Pass123!",
    })
    assert resp.status_code == 200
    data = resp.json()
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["token_type"] == "bearer"
    # Verify token types
    access_payload = verify_token(data["access_token"])
    assert access_payload.get("type") == "access"
    refresh_payload = verify_token(data["refresh_token"])
    assert refresh_payload.get("type") == "refresh"
    assert "jti" in refresh_payload


@pytest.mark.asyncio
async def test_signup_returns_both_tokens(client):
    """Signup should return both access_token and refresh_token."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Signup Refresh",
        "email": "signup-refresh@test.com",
        "phone": "+919876543211",
        "password": "Pass123!",
    })
    assert resp.status_code == 201
    data = resp.json()
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["token_type"] == "bearer"


@pytest.mark.asyncio
async def test_refresh_endpoint_issues_new_tokens(client):
    """The /auth/refresh endpoint should issue a new access + refresh token pair."""
    # Signup to get initial tokens
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Rotation",
        "email": "rotation@test.com",
        "phone": "+919876543212",
        "password": "Pass123!",
    })
    assert resp.status_code == 201
    initial = resp.json()

    # Use refresh token to get new pair
    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": initial["refresh_token"],
    })
    assert resp.status_code == 200
    refreshed = resp.json()
    assert "access_token" in refreshed
    assert "refresh_token" in refreshed
    # Refresh tokens have unique jti, so they must always differ
    assert refreshed["refresh_token"] != initial["refresh_token"]
    # Verify the new refresh token also has a different jti
    old_payload = verify_token(initial["refresh_token"])
    new_payload = verify_token(refreshed["refresh_token"])
    assert old_payload["jti"] != new_payload["jti"]


@pytest.mark.asyncio
async def test_refresh_endpoint_does_not_require_auth_header(client):
    """The /auth/refresh endpoint should NOT require an Authorization header."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. No Header",
        "email": "noheader@test.com",
        "phone": "+919876543213",
        "password": "Pass123!",
    })
    initial = resp.json()

    # Call refresh WITHOUT an Authorization header — only body
    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": initial["refresh_token"],
    })
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_refresh_rejects_access_token(client):
    """An access token used as a refresh token should be rejected."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Wrong Type",
        "email": "wrongtype@test.com",
        "phone": "+919876543214",
        "password": "Pass123!",
    })
    initial = resp.json()

    # Try to use the access token as a refresh token
    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": initial["access_token"],
    })
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_refresh_rejects_expired_token(client):
    """An expired refresh token should be rejected."""
    # Create a refresh token that is already expired
    expired_token = create_refresh_token({"sub": str(uuid.uuid4())})
    # Manually create an expired one
    import jwt
    from app.core.config import settings
    from datetime import datetime, timezone
    payload = {
        "sub": str(uuid.uuid4()),
        "type": "refresh",
        "jti": uuid.uuid4().hex,
        "exp": datetime.now(timezone.utc) - timedelta(hours=1),
    }
    expired = jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.ALGORITHM)

    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": expired,
    })
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_refresh_rejects_garbage_token(client):
    """A garbage string as refresh token should be rejected."""
    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": "this.is.not.a.valid.jwt",
    })
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_new_access_token_works_for_authenticated_routes(client):
    """An access token obtained via refresh should authenticate /auth/me."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Works",
        "email": "works@test.com",
        "phone": "+919876543215",
        "password": "Pass123!",
    })
    initial = resp.json()

    # Refresh
    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": initial["refresh_token"],
    })
    refreshed = resp.json()

    # Use the new access token
    resp = await client.get("/api/v1/auth/me", headers={
        "Authorization": f"Bearer {refreshed['access_token']}",
    })
    assert resp.status_code == 200
    assert resp.json()["email"] == "works@test.com"


@pytest.mark.asyncio
async def test_refresh_token_cannot_authenticate_api(client):
    """A refresh token should NOT work as an Authorization bearer for /auth/me."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. No Auth",
        "email": "noauth@test.com",
        "phone": "+919876543216",
        "password": "Pass123!",
    })
    initial = resp.json()

    # Try to use the refresh token for authenticated API calls
    resp = await client.get("/api/v1/auth/me", headers={
        "Authorization": f"Bearer {initial['refresh_token']}",
    })
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_refresh_for_nonexistent_doctor_fails(client):
    """A refresh token for a deleted/nonexistent doctor should fail."""
    # Create a refresh token for a fake doctor_id
    fake_token = create_refresh_token({"sub": str(uuid.uuid4())})
    resp = await client.post("/api/v1/auth/refresh", json={
        "refresh_token": fake_token,
    })
    assert resp.status_code == 401
