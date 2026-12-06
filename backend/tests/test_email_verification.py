"""Tests for email verification on signup."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.doctor import Doctor
from sqlalchemy import select


@pytest.mark.asyncio
async def test_signup_creates_unverified_doctor(client, db_session):
    """Signup should create a doctor with email_verified=False and a verification token."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Unverified",
        "email": "unverified@test.com",
        "phone": "+919876543210",
        "password": "Pass123!",
    })
    assert resp.status_code == 201

    # Check database
    result = await db_session.execute(select(Doctor).where(Doctor.email == "unverified@test.com"))
    doctor = result.scalar_one()
    assert doctor.email_verified is False
    assert doctor.verification_token is not None
    assert doctor.verification_token_expires is not None
    # SQLite returns naive datetimes, so compare without timezone
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    expires = doctor.verification_token_expires.replace(tzinfo=None) if doctor.verification_token_expires.tzinfo else doctor.verification_token_expires
    assert expires > now


@pytest.mark.asyncio
async def test_verify_email_success(client, db_session):
    """A valid verification token should mark the email as verified."""
    # Signup
    await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Verify",
        "email": "verify@test.com",
        "phone": "+919876543211",
        "password": "Pass123!",
    })

    # Get the verification token from DB
    result = await db_session.execute(select(Doctor).where(Doctor.email == "verify@test.com"))
    doctor = result.scalar_one()
    token = doctor.verification_token
    assert token is not None

    # Verify
    resp = await client.post("/api/v1/auth/verify-email", json={"token": token})
    assert resp.status_code == 200
    assert "verified" in resp.json()["message"].lower()

    # Check DB
    await db_session.refresh(doctor)
    assert doctor.email_verified is True
    assert doctor.verification_token is None


@pytest.mark.asyncio
async def test_verify_email_invalid_token(client):
    """An invalid verification token should be rejected."""
    resp = await client.post("/api/v1/auth/verify-email", json={"token": "bogus-token"})
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_verify_email_expired_token(client, db_session):
    """An expired verification token should be rejected."""
    # Signup
    await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Expired",
        "email": "expired-verify@test.com",
        "phone": "+919876543212",
        "password": "Pass123!",
    })

    # Expire the token manually
    result = await db_session.execute(select(Doctor).where(Doctor.email == "expired-verify@test.com"))
    doctor = result.scalar_one()
    token = doctor.verification_token
    doctor.verification_token_expires = datetime.now(timezone.utc) - timedelta(hours=1)
    await db_session.commit()

    # Attempt to verify
    resp = await client.post("/api/v1/auth/verify-email", json={"token": token})
    assert resp.status_code == 400
    assert "expired" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_resend_verification(client, db_session):
    """Resend verification should generate a new token."""
    # Signup
    await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Resend",
        "email": "resend@test.com",
        "phone": "+919876543213",
        "password": "Pass123!",
    })

    # Get original token
    result = await db_session.execute(select(Doctor).where(Doctor.email == "resend@test.com"))
    doctor = result.scalar_one()
    original_token = doctor.verification_token

    # Resend
    resp = await client.post("/api/v1/auth/resend-verification", json={"email": "resend@test.com"})
    assert resp.status_code == 200

    # Check that a new token was generated
    await db_session.refresh(doctor)
    assert doctor.verification_token is not None
    assert doctor.verification_token != original_token


@pytest.mark.asyncio
async def test_resend_verification_nonexistent_email(client):
    """Resend verification for a non-existent email should still return 200 (no enumeration)."""
    resp = await client.post("/api/v1/auth/resend-verification", json={
        "email": "doesnotexist@test.com",
    })
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_resend_verification_already_verified(client, db_session):
    """Resend verification for an already-verified email should still return 200 but not change the state."""
    # Signup
    await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Already",
        "email": "already@test.com",
        "phone": "+919876543214",
        "password": "Pass123!",
    })

    # Manually mark as verified
    result = await db_session.execute(select(Doctor).where(Doctor.email == "already@test.com"))
    doctor = result.scalar_one()
    doctor.email_verified = True
    doctor.verification_token = None
    await db_session.commit()

    # Resend — should not regenerate because already verified
    resp = await client.post("/api/v1/auth/resend-verification", json={"email": "already@test.com"})
    assert resp.status_code == 200

    # Confirm no new token was set
    await db_session.refresh(doctor)
    assert doctor.email_verified is True
    assert doctor.verification_token is None


@pytest.mark.asyncio
async def test_doctor_response_includes_email_verified(client):
    """The /auth/me endpoint should include the email_verified field."""
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Response",
        "email": "response@test.com",
        "phone": "+919876543215",
        "password": "Pass123!",
    })
    token = resp.json()["access_token"]

    resp = await client.get("/api/v1/auth/me", headers={
        "Authorization": f"Bearer {token}",
    })
    assert resp.status_code == 200
    assert "email_verified" in resp.json()
    assert resp.json()["email_verified"] is False
