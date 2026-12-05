"""Authorization regression tests for payment / billing endpoints.

Razorpay activation is deferred: checkout endpoints must authenticate, enforce
the owner/admin role, never act on another clinic, and answer 503 rather than
pretending a payment succeeded.
"""

import hashlib
import hmac
import json
import uuid

import pytest
from sqlalchemy import select

from app.models.billing import PlanTier, Subscription, SubscriptionStatus

CHECKOUT = [
    ("post", "/api/v1/payments/create-order", {"plan_id": "starter"}),
    ("post", "/api/v1/payments/verify-payment", {
        "razorpay_order_id": "order_x", "razorpay_payment_id": "pay_x",
        "razorpay_signature": "sig", "plan_id": "growth",
    }),
    ("post", "/api/v1/integrations/razorpay/create-order", {"plan": "STARTER"}),
    ("post", "/api/v1/integrations/razorpay/verify", {
        "razorpay_order_id": "order_x", "razorpay_payment_id": "pay_x", "razorpay_signature": "sig",
    }),
]

BILLING_ADMIN_ONLY = CHECKOUT + [
    ("get", "/api/v1/payments/subscription", None),
    ("get", "/api/v1/billing/subscription", None),
    ("post", "/api/v1/billing/subscribe", {"plan": "STARTER"}),
    ("post", "/api/v1/billing/start-trial", None),
]


async def _call(client, method, url, body, headers=None):
    kwargs = {"headers": headers or {}}
    if body is not None:
        kwargs["json"] = body
    return await getattr(client, method)(url, **kwargs)


@pytest.mark.parametrize("method,url,body", BILLING_ADMIN_ONLY)
async def test_unauthenticated_is_rejected(client, method, url, body):
    resp = await _call(client, method, url, body)
    assert resp.status_code == 401


@pytest.mark.parametrize("method,url,body", BILLING_ADMIN_ONLY)
async def test_receptionist_role_is_forbidden(client, two_clinics, method, url, body):
    resp = await _call(client, method, url, body, two_clinics["A"]["receptionist"])
    assert resp.status_code == 403


@pytest.mark.parametrize("method,url,body", CHECKOUT)
async def test_owner_checkout_is_truthfully_disabled(client, two_clinics, db_session, method, url, body):
    resp = await _call(client, method, url, body, two_clinics["A"]["owner"])
    assert resp.status_code == 503
    # Legacy endpoints return 503 with an informative message
    detail = resp.json()["detail"].lower()
    assert "not enabled" in detail or "deprecated" in detail or "not yet available" in detail or "webhook" in detail
    subs = (await db_session.execute(select(Subscription))).scalars().all()
    assert subs == []


async def test_owner_can_read_own_subscription(client, two_clinics):
    resp = await client.get("/api/v1/payments/subscription", headers=two_clinics["A"]["owner"])
    assert resp.status_code == 200
    data = resp.json()
    assert data["doctor_id"] == two_clinics["A"]["doctor_id"]
    assert data["status"] == "inactive"
    # payments_configured reflects whether Razorpay credentials are set
    assert "payments_configured" in data


async def test_cannot_activate_or_read_other_clinic_subscription(client, two_clinics, db_session):
    b_id = uuid.UUID(two_clinics["B"]["doctor_id"])
    db_session.add(Subscription(doctor_id=b_id, plan=PlanTier.FREE_TRIAL, status=SubscriptionStatus.TRIAL))
    await db_session.commit()

    # Legacy clients sent doctor_id in the body; it must be ignored, never trusted.
    resp = await client.post("/api/v1/payments/verify-payment", headers=two_clinics["A"]["owner"], json={
        "razorpay_order_id": "order_x", "razorpay_payment_id": "pay_x",
        "razorpay_signature": "sig", "plan_id": "enterprise", "doctor_id": str(b_id),
    })
    assert resp.status_code == 503

    db_session.expire_all()
    sub_b = (await db_session.execute(select(Subscription).where(Subscription.doctor_id == b_id))).scalar_one()
    assert sub_b.status == SubscriptionStatus.TRIAL
    assert sub_b.plan == PlanTier.FREE_TRIAL

    resp = await client.get("/api/v1/payments/subscription", headers=two_clinics["A"]["owner"])
    assert resp.json()["doctor_id"] == two_clinics["A"]["doctor_id"]
    assert resp.json()["status"] == "inactive"


async def test_payment_status_reports_config(client):
    resp = await client.get("/api/v1/payments/status")
    assert resp.status_code == 200
    data = resp.json()
    assert "payments_configured" in data
    assert "plans_available" in data


async def test_payments_webhook_fails_closed_without_secret(client, monkeypatch):
    from app.core.config import Settings
    new_settings = Settings()
    monkeypatch.setattr(new_settings, "RAZORPAY_WEBHOOK_SECRET", "")
    monkeypatch.setattr("app.api.v1.payments.settings", new_settings)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        json={"event": "payment.captured"},
    )
    assert resp.status_code == 503


async def test_payments_webhook_rejects_bad_signature(client, monkeypatch):
    from app.core.config import Settings
    new_settings = Settings()
    monkeypatch.setattr(new_settings, "RAZORPAY_WEBHOOK_SECRET", "synthetic-secret")
    monkeypatch.setattr("app.api.v1.payments.settings", new_settings)

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        json={"event": "payment.captured"},
        headers={"X-Razorpay-Signature": "bad"},
    )
    assert resp.status_code == 401

    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        json={"event": "payment.captured"},
    )
    assert resp.status_code == 401


async def test_payments_webhook_accepts_valid_signature(client, monkeypatch):
    from app.core.config import Settings
    new_settings = Settings()
    monkeypatch.setattr(new_settings, "RAZORPAY_WEBHOOK_SECRET", "synthetic-secret")
    monkeypatch.setattr("app.api.v1.payments.settings", new_settings)

    body = json.dumps({"event": "subscription.charged", "payload": {}}).encode()
    sig = hmac.new(b"synthetic-secret", body, hashlib.sha256).hexdigest()
    resp = await client.post(
        "/api/v1/payments/webhook/razorpay",
        content=body,
        headers={"X-Razorpay-Signature": sig, "Content-Type": "application/json"},
    )
    assert resp.status_code == 200
