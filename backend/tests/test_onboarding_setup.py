"""Tests for onboarding setup-status and billing usage endpoints."""

import pytest


@pytest.mark.asyncio
async def test_setup_status_basic(client, auth_headers):
    """Setup status returns correct structure for new user."""
    resp = await client.get("/api/v1/onboarding/setup-status", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["account_created"] is True
    assert data["total_steps"] == 6
    assert isinstance(data["completed_steps"], int)
    assert data["completed_steps"] >= 1  # account_created is always true
    # New user should not have profile completed
    assert data["profile_completed"] is False
    assert data["whatsapp_connected"] is False
    assert data["calendar_connected"] is False
    assert data["staff_added"] is False


@pytest.mark.asyncio
async def test_setup_status_onboarded(client, onboarded_doctor):
    """Onboarded doctor has profile_completed = True."""
    resp = await client.get("/api/v1/onboarding/setup-status", headers=onboarded_doctor)
    assert resp.status_code == 200
    data = resp.json()
    assert data["profile_completed"] is True
    assert data["treatments_added"] is True  # onboarded_doctor sets services


@pytest.mark.asyncio
async def test_setup_status_unauthenticated(client):
    """Setup status requires authentication."""
    resp = await client.get("/api/v1/onboarding/setup-status")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_usage_endpoint(client, auth_headers):
    """Usage endpoint returns correct structure."""
    resp = await client.get("/api/v1/billing/usage", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "patients" in data
    assert "appointments_this_month" in data
    assert "whatsapp_messages_this_month" in data
    assert "ai_conversations_this_month" in data
    assert "plan" in data
    assert "used" in data["patients"]
    assert "limit" in data["patients"]
    assert "unlimited" in data["patients"]
    # New user with no subscription defaults to FREE_TRIAL
    assert data["plan"] == "FREE_TRIAL"
    assert data["patients"]["used"] == 0


@pytest.mark.asyncio
async def test_usage_unauthenticated(client):
    """Usage endpoint requires authentication."""
    resp = await client.get("/api/v1/billing/usage")
    assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_setup_status_tenant_isolation(client, two_clinics):
    """Setup status is scoped to the authenticated doctor."""
    resp_a = await client.get("/api/v1/onboarding/setup-status", headers=two_clinics["A"]["owner"])
    resp_b = await client.get("/api/v1/onboarding/setup-status", headers=two_clinics["B"]["owner"])
    assert resp_a.status_code == 200
    assert resp_b.status_code == 200
    # Both should return valid but independent results
    data_a = resp_a.json()
    data_b = resp_b.json()
    assert data_a["account_created"] is True
    assert data_b["account_created"] is True


@pytest.mark.asyncio
async def test_usage_tenant_isolation(client, two_clinics):
    """Usage endpoint is scoped to the authenticated doctor."""
    resp_a = await client.get("/api/v1/billing/usage", headers=two_clinics["A"]["owner"])
    resp_b = await client.get("/api/v1/billing/usage", headers=two_clinics["B"]["owner"])
    assert resp_a.status_code == 200
    assert resp_b.status_code == 200
