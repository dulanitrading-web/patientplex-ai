"""Tests for Razorpay subscription payments.

Covers:
- Subscription creation (mocked Razorpay API)
- Webhook signature verification (valid and invalid)
- Idempotent webhook handling (same event processed twice)
- Tenant isolation (doctor A cannot see doctor B's subscription)
- Cancel at period end
"""

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.models.billing import (
    PlanTier,
    ProcessedWebhookEvent,
    Subscription,
    SubscriptionStatus,
    SUBSCRIPTION_PLANS,
)


WEBHOOK_SECRET = "test_webhook_secret_key_12345"
RAZORPAY_KEY_ID = "rzp_test_abcdef123456"
RAZORPAY_KEY_SECRET = "test_key_secret_abcdef"


def _make_webhook_signature(body: bytes, secret: str = WEBHOOK_SECRET) -> str:
    """Compute HMAC-SHA256 signature matching Razorpay's format."""
    return hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _subscription_webhook_payload(
    event_type: str,
    subscription_id: str = "sub_test_123",
    payment_id: str = "pay_test_456",
    amount: int = 99900,
    event_id: str | None = None,
    doctor_id: str | None = None,
) -> dict:
    """Build a Razorpay subscription webhook payload."""
    return {
        "event": event_type,
        "event_id": event_id or f"evt_{uuid.uuid4().hex[:12]}",
        "payload": {
            "subscription": {
                "entity": {
                    "id": subscription_id,
                    "plan_id": "plan_test_789",
                    "status": event_type.split(".")[-1],
                    "notes": {"doctor_id": doctor_id or ""},
                },
            },
            "payment": {
                "entity": {
                    "id": payment_id,
                    "amount": amount,
                    "currency": "INR",
                    "notes": {
                        "doctor_id": doctor_id or "",
                        "subscription_id": subscription_id,
                    },
                },
            },
        },
    }


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _patch_razorpay_config(monkeypatch):
    """Set Razorpay config for all tests in this module."""
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("RAZORPAY_KEY_ID", RAZORPAY_KEY_ID)
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", RAZORPAY_KEY_SECRET)
    monkeypatch.setenv("RAZORPAY_PLAN_ID_STARTER", "plan_starter_test")
    monkeypatch.setenv("RAZORPAY_PLAN_ID_GROWTH", "plan_growth_test")
    monkeypatch.setenv("RAZORPAY_PLAN_ID_SCALE", "plan_scale_test")
    # Reload settings after env change
    from app.core.config import Settings
    new_settings = Settings()
    monkeypatch.setattr("app.api.v1.payments.settings", new_settings)


async def _create_doctor_with_token(client) -> tuple[str, dict]:
    """Create a doctor and return (doctor_id, auth_headers)."""
    email = f"doc-{uuid.uuid4().hex[:8]}@test.patientplex.ai"
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Test Payment",
        "email": email,
        "phone": "+919876543210",
        "password": "SecurePass123!",
    })
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    return me.json()["id"], {"Authorization": f"Bearer {token}"}


async def _create_subscription_for_doctor(
    db_session, doctor_id: str, rz_sub_id: str = "sub_test_123",
) -> Subscription:
    """Insert a subscription record directly in DB."""
    sub = Subscription(
        doctor_id=uuid.UUID(doctor_id),
        razorpay_subscription_id=rz_sub_id,
        razorpay_plan_id="plan_starter_test",
        plan=PlanTier.STARTER,
        status=SubscriptionStatus.ACTIVE,
        price_inr=999,
        current_period_start=datetime.now(timezone.utc),
        current_period_end=datetime.now(timezone.utc) + timedelta(days=30),
    )
    db_session.add(sub)
    await db_session.commit()
    return sub


# ---------------------------------------------------------------------------
# Tests: Plan listing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_payment_plans(client):
    """GET /payments/plans returns the three subscription plans."""
    resp = await client.get("/api/v1/payments/plans")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["plans"]) == 3
    plan_ids = [p["id"] for p in data["plans"]]
    assert "starter" in plan_ids
    assert "growth" in plan_ids
    assert "scale" in plan_ids
    # Verify pricing
    prices = {p["id"]: p["amount_inr"] for p in data["plans"]}
    assert prices["starter"] == 999
    assert prices["growth"] == 2499
    assert prices["scale"] == 4999


# ---------------------------------------------------------------------------
# Tests: Subscription creation (mocked Razorpay)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subscribe_creates_razorpay_subscription(client, db_session):
    """POST /payments/subscribe creates a Razorpay subscription and returns short_url."""
    import sys

    doctor_id, headers = await _create_doctor_with_token(client)

    mock_rz_response = {
        "id": "sub_razorpay_test_001",
        "short_url": "https://rzp.io/i/test-checkout",
        "status": "created",
    }

    mock_rz_module = MagicMock()
    mock_client = MagicMock()
    mock_client.subscription.create.return_value = mock_rz_response
    mock_rz_module.Client.return_value = mock_client

    with patch.dict(sys.modules, {"razorpay": mock_rz_module}):
        resp = await client.post(
            "/api/v1/payments/subscribe",
            headers=headers,
            json={"plan_id": "starter"},
        )

    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["subscription_id"] == "sub_razorpay_test_001"
    assert data["short_url"] == "https://rzp.io/i/test-checkout"
    assert data["plan"] == "Starter"
    assert data["amount_inr"] == 999
    assert data["test_mode"] is True


@pytest.mark.asyncio
async def test_subscribe_invalid_plan_returns_400(client):
    """POST /payments/subscribe with an invalid plan_id returns 400."""
    _, headers = await _create_doctor_with_token(client)
    resp = await client.post(
        "/api/v1/payments/subscribe",
        headers=headers,
        json={"plan_id": "nonexistent"},
    )
    assert resp.status_code == 400
    assert "Invalid plan_id" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_subscribe_requires_auth(client):
    """POST /payments/subscribe without auth returns 401."""
    resp = await client.post(
        "/api/v1/payments/subscribe",
        json={"plan_id": "starter"},
    )
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Tests: Webhook signature verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_valid_signature_accepted(client, db_session):
    """Webhook with valid HMAC-SHA256 signature is accepted."""
    doctor_id, _ = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_webhook_test")

    payload = _subscription_webhook_payload(
        "subscription.activated",
        subscription_id="sub_webhook_test",
        doctor_id=doctor_id,
    )
    body = json.dumps(payload).encode()
    signature = _make_webhook_signature(body)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_webhook_invalid_signature_rejected(client):
    """Webhook with wrong signature returns 401."""
    payload = _subscription_webhook_payload("subscription.activated")
    body = json.dumps(payload).encode()
    bad_signature = "invalid_signature_abc123"

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": bad_signature,
        },
    )
    assert resp.status_code == 401
    assert "Invalid webhook signature" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_webhook_missing_signature_rejected(client):
    """Webhook without signature header returns 401."""
    payload = _subscription_webhook_payload("subscription.activated")
    body = json.dumps(payload).encode()

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_webhook_no_secret_configured_returns_503(client, monkeypatch):
    """Webhook returns 503 when RAZORPAY_WEBHOOK_SECRET is not set."""
    from app.core.config import Settings
    new_settings = Settings()
    # Override with empty secret
    monkeypatch.setattr(new_settings, "RAZORPAY_WEBHOOK_SECRET", "")
    monkeypatch.setattr("app.api.v1.payments.settings", new_settings)

    payload = _subscription_webhook_payload("subscription.activated")
    body = json.dumps(payload).encode()

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# Tests: Idempotent webhook handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_idempotent_duplicate_event(client, db_session):
    """Same webhook event processed twice returns ok with duplicate=True."""
    doctor_id, _ = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_idempotent_test")

    event_id = "evt_unique_test_123"
    payload = _subscription_webhook_payload(
        "subscription.activated",
        subscription_id="sub_idempotent_test",
        event_id=event_id,
        doctor_id=doctor_id,
    )
    body = json.dumps(payload).encode()
    signature = _make_webhook_signature(body)
    headers = {
        "Content-Type": "application/json",
        "X-Razorpay-Signature": signature,
    }

    # First call — processes the event
    resp1 = await client.post("/api/v1/payments/webhook/razorpay", content=body, headers=headers)
    assert resp1.status_code == 200
    assert resp1.json().get("duplicate") is not True

    # Second call with same event_id — should be idempotent
    resp2 = await client.post("/api/v1/payments/webhook/razorpay", content=body, headers=headers)
    assert resp2.status_code == 200
    assert resp2.json()["duplicate"] is True


# ---------------------------------------------------------------------------
# Tests: Webhook event processing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_subscription_charged_creates_invoice(client, db_session):
    """subscription.charged event creates an invoice and extends the period."""
    doctor_id, _ = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_charged_test")

    payload = _subscription_webhook_payload(
        "subscription.charged",
        subscription_id="sub_charged_test",
        payment_id="pay_charged_test_001",
        amount=99900,  # 999 INR in paise
        doctor_id=doctor_id,
    )
    body = json.dumps(payload).encode()
    signature = _make_webhook_signature(body)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["action"] == "charged"


@pytest.mark.asyncio
async def test_webhook_subscription_pending_sets_past_due(client, db_session):
    """subscription.pending event sets status to PAST_DUE with grace period."""
    doctor_id, _ = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_pending_test")

    payload = _subscription_webhook_payload(
        "subscription.pending",
        subscription_id="sub_pending_test",
        doctor_id=doctor_id,
    )
    body = json.dumps(payload).encode()
    signature = _make_webhook_signature(body)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["action"] == "past_due"


@pytest.mark.asyncio
async def test_webhook_subscription_halted_expires(client, db_session):
    """subscription.halted event sets status to EXPIRED."""
    doctor_id, _ = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_halted_test")

    payload = _subscription_webhook_payload(
        "subscription.halted",
        subscription_id="sub_halted_test",
        doctor_id=doctor_id,
    )
    body = json.dumps(payload).encode()
    signature = _make_webhook_signature(body)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["action"] == "halted"


@pytest.mark.asyncio
async def test_webhook_subscription_cancelled(client, db_session):
    """subscription.cancelled event sets status to CANCELLED."""
    doctor_id, _ = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_cancel_test")

    payload = _subscription_webhook_payload(
        "subscription.cancelled",
        subscription_id="sub_cancel_test",
        doctor_id=doctor_id,
    )
    body = json.dumps(payload).encode()
    signature = _make_webhook_signature(body)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Razorpay-Signature": signature,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["action"] == "cancelled"


# ---------------------------------------------------------------------------
# Tests: Tenant isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_tenant_isolation_subscription_visibility(client, db_session):
    """Doctor A cannot see Doctor B's subscription."""
    doctor_a_id, headers_a = await _create_doctor_with_token(client)
    doctor_b_id, headers_b = await _create_doctor_with_token(client)

    # Create subscription for doctor A only
    await _create_subscription_for_doctor(db_session, doctor_a_id, "sub_tenant_a")

    # Doctor A sees their subscription
    resp_a = await client.get("/api/v1/payments/subscription", headers=headers_a)
    assert resp_a.status_code == 200
    assert resp_a.json()["status"] == "ACTIVE"
    assert resp_a.json()["plan"] == "STARTER"

    # Doctor B sees no subscription
    resp_b = await client.get("/api/v1/payments/subscription", headers=headers_b)
    assert resp_b.status_code == 200
    assert resp_b.json()["status"] == "inactive"
    assert resp_b.json()["plan"] is None


@pytest.mark.asyncio
async def test_tenant_isolation_cancel_only_own(client, db_session):
    """Doctor B cannot cancel Doctor A's subscription."""
    doctor_a_id, headers_a = await _create_doctor_with_token(client)
    _, headers_b = await _create_doctor_with_token(client)

    await _create_subscription_for_doctor(db_session, doctor_a_id, "sub_tenant_cancel")

    # Doctor B tries to cancel — has no subscription
    resp = await client.post("/api/v1/payments/cancel", headers=headers_b)
    assert resp.status_code == 404
    assert "No subscription found" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# Tests: Cancel at period end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_at_period_end(client, db_session):
    """POST /payments/cancel marks cancel_at_period_end=True."""
    import sys

    doctor_id, headers = await _create_doctor_with_token(client)
    await _create_subscription_for_doctor(db_session, doctor_id, "sub_cancel_period")

    mock_rz_module = MagicMock()
    mock_client = MagicMock()
    mock_rz_module.Client.return_value = mock_client

    with patch.dict(sys.modules, {"razorpay": mock_rz_module}):
        resp = await client.post("/api/v1/payments/cancel", headers=headers)

    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "cancellation_scheduled"
    assert data["cancel_at_period_end"] is True
    assert "current_period_end" in data


@pytest.mark.asyncio
async def test_cancel_trial_not_allowed(client, db_session):
    """Cannot cancel a free trial — returns 400."""
    doctor_id, headers = await _create_doctor_with_token(client)

    # Create a trial subscription
    sub = Subscription(
        doctor_id=uuid.UUID(doctor_id),
        plan=PlanTier.FREE_TRIAL,
        status=SubscriptionStatus.TRIAL,
        price_inr=0,
    )
    db_session.add(sub)
    await db_session.commit()

    resp = await client.post("/api/v1/payments/cancel", headers=headers)
    assert resp.status_code == 400
    assert "free trial" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_cancel_already_cancelled(client, db_session):
    """Cannot cancel an already-cancelled subscription — returns 400."""
    doctor_id, headers = await _create_doctor_with_token(client)

    sub = Subscription(
        doctor_id=uuid.UUID(doctor_id),
        razorpay_subscription_id="sub_already_cancelled",
        plan=PlanTier.STARTER,
        status=SubscriptionStatus.CANCELLED,
        price_inr=999,
    )
    db_session.add(sub)
    await db_session.commit()

    resp = await client.post("/api/v1/payments/cancel", headers=headers)
    assert resp.status_code == 400
    assert "already cancelled" in resp.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Tests: Legacy endpoints
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_create_order_returns_503(client):
    """Legacy POST /payments/create-order still returns 503."""
    _, headers = await _create_doctor_with_token(client)
    resp = await client.post(
        "/api/v1/payments/create-order",
        headers=headers,
        json={"plan_id": "starter"},
    )
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_legacy_verify_payment_returns_503(client):
    """Legacy POST /payments/verify-payment still returns 503."""
    _, headers = await _create_doctor_with_token(client)
    resp = await client.post(
        "/api/v1/payments/verify-payment",
        headers=headers,
        json={
            "razorpay_order_id": "order_test",
            "razorpay_payment_id": "pay_test",
            "razorpay_signature": "sig_test",
            "plan_id": "starter",
        },
    )
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# Tests: Payment status
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_payment_status_endpoint(client):
    """GET /payments/status reports configuration state."""
    resp = await client.get("/api/v1/payments/status")
    assert resp.status_code == 200
    data = resp.json()
    assert "payments_configured" in data
    assert "plans_available" in data
    assert data["plans_available"] == 3


@pytest.mark.asyncio
async def test_get_subscription_no_auth_returns_401(client):
    """GET /payments/subscription without auth returns 401."""
    resp = await client.get("/api/v1/payments/subscription")
    assert resp.status_code == 401
