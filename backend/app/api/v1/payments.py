"""
Payment API routes — Razorpay subscription integration for PatientPlex.

Implements:
- POST /payments/subscribe        — create Razorpay subscription, return checkout URL
- POST /payments/webhook/razorpay — idempotent webhook handler with HMAC verification
- GET  /payments/subscription     — current doctor's subscription status
- POST /payments/cancel           — cancel at period end
- GET  /payments/plans            — public plan catalogue
- GET  /payments/status           — payment system health check

Legacy endpoints (create-order, verify-payment) return 503 for backward compat.
"""

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import require_billing_role
from app.core.config import settings
from app.db.session import get_db
from app.models.billing import (
    Invoice,
    PlanTier,
    ProcessedWebhookEvent,
    Subscription,
    SubscriptionStatus,
    SUBSCRIPTION_PLANS,
)
from app.models.doctor import Doctor

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/payments", tags=["payments"])

# Grace period after payment failure before downgrade (days)
GRACE_PERIOD_DAYS = 3

def _get_razorpay_plan_id(plan_key: str) -> str:
    """Look up the Razorpay plan ID for a given plan key at request time."""
    mapping = {
        "starter": settings.RAZORPAY_PLAN_ID_STARTER,
        "growth": settings.RAZORPAY_PLAN_ID_GROWTH,
        "scale": settings.RAZORPAY_PLAN_ID_SCALE,
    }
    return mapping.get(plan_key, "")


def _is_test_mode() -> bool:
    """Check if Razorpay is configured in test mode."""
    return settings.RAZORPAY_KEY_ID.startswith("rzp_test_")


def _razorpay_configured() -> bool:
    """Check if Razorpay credentials are set."""
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def _verify_webhook_signature(body: bytes, signature: str) -> bool:
    """Verify Razorpay webhook HMAC-SHA256 signature. Fails closed."""
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        logger.warning("RAZORPAY_WEBHOOK_SECRET not set — rejecting webhook")
        return False
    expected = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    return bool(signature) and hmac.compare_digest(expected, signature)


# --- Request/Response Models ---

class SubscribeRequest(BaseModel):
    plan_id: str  # "starter", "growth", or "scale"


class CancelRequest(BaseModel):
    pass  # No body needed; cancels at period end


class CreateOrderRequest(BaseModel):
    """Legacy request model — kept for backward compat."""
    plan_id: str
    annual: bool = False


class VerifyPaymentRequest(BaseModel):
    """Legacy request model — kept for backward compat."""
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    plan_id: str


# --- ENDPOINTS ---


@router.get("/plans")
async def list_plans():
    """List available subscription plans (public catalogue)."""
    plans = []
    for key, plan in SUBSCRIPTION_PLANS.items():
        plans.append({
            "id": key,
            "name": plan["name"],
            "amount_inr": plan["amount_inr"],
            "description": plan["description"],
            "tier": plan["tier"].value,
        })
    return {
        "plans": plans,
        "currency": "INR",
        "test_mode": _is_test_mode(),
    }


@router.post("/subscribe")
async def subscribe(
    req: SubscribeRequest,
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Create a Razorpay subscription for the authenticated doctor.

    Returns the subscription_id and short_url for the Razorpay hosted checkout.
    """
    plan = SUBSCRIPTION_PLANS.get(req.plan_id)
    if not plan:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid plan_id: {req.plan_id}. Must be one of: {', '.join(SUBSCRIPTION_PLANS.keys())}",
        )

    razorpay_plan_id = _get_razorpay_plan_id(req.plan_id)
    if not razorpay_plan_id:
        raise HTTPException(
            status_code=503,
            detail=f"Razorpay plan ID not configured for {req.plan_id}. "
                   "Set RAZORPAY_PLAN_ID_{} in environment.".format(req.plan_id.upper()),
        )

    if not _razorpay_configured():
        raise HTTPException(
            status_code=503,
            detail="Razorpay credentials not configured. Set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET.",
        )

    # Create Razorpay subscription via API
    try:
        import razorpay
        client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))

        rz_sub = client.subscription.create({
            "plan_id": razorpay_plan_id,
            "total_count": 12,  # 12 billing cycles
            "notes": {
                "doctor_id": str(doctor.id),
                "plan_name": plan["name"],
                "clinic_name": doctor.clinic_name or "",
            },
        })
    except ImportError:
        raise HTTPException(status_code=503, detail="razorpay package not installed")
    except Exception as e:
        logger.error("Razorpay subscription creation failed: %s", e)
        raise HTTPException(status_code=502, detail="Failed to create subscription with Razorpay")

    # Upsert local subscription record — update existing trial or create new
    result = await db.execute(
        select(Subscription).where(Subscription.doctor_id == doctor.id)
    )
    sub = result.scalar_one_or_none()

    now = datetime.now(timezone.utc)
    if sub:
        sub.razorpay_subscription_id = rz_sub["id"]
        sub.razorpay_plan_id = razorpay_plan_id
        sub.plan = plan["tier"]
        sub.price_inr = plan["amount_inr"]
        sub.updated_at = now
    else:
        sub = Subscription(
            doctor_id=doctor.id,
            razorpay_subscription_id=rz_sub["id"],
            razorpay_plan_id=razorpay_plan_id,
            plan=plan["tier"],
            status=SubscriptionStatus.ACTIVE,  # Will be confirmed by webhook
            price_inr=plan["amount_inr"],
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )
        db.add(sub)

    await db.commit()

    logger.info(
        "Subscription created: rz_sub=%s doctor=%s plan=%s",
        rz_sub["id"], doctor.id, req.plan_id,
    )

    return {
        "subscription_id": rz_sub["id"],
        "short_url": rz_sub.get("short_url", ""),
        "plan": plan["name"],
        "amount_inr": plan["amount_inr"],
        "status": "created",
        "test_mode": _is_test_mode(),
    }


@router.post("/webhook/razorpay")
async def razorpay_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Razorpay webhook receiver.

    - No authentication (Razorpay calls this directly)
    - HMAC-SHA256 signature verification is mandatory
    - Idempotent: deduplicates on razorpay event_id
    """
    # Fail closed if webhook secret is not configured
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Payment webhook not configured")

    body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")

    if not _verify_webhook_signature(body, signature):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event_type = payload.get("event", "")
    event_id = payload.get("event_id") or payload.get("id") or ""
    event_payload = payload.get("payload", {})

    # Idempotency check: skip if already processed
    if event_id:
        existing = await db.execute(
            select(ProcessedWebhookEvent).where(
                ProcessedWebhookEvent.razorpay_event_id == event_id
            )
        )
        if existing.scalar_one_or_none():
            logger.info("Duplicate webhook event %s — skipping", event_id)
            return {"status": "ok", "duplicate": True, "event": event_type}

    logger.info("Processing Razorpay webhook: event=%s id=%s", event_type, event_id)

    # Extract subscription entity from payload
    sub_entity = event_payload.get("subscription", {}).get("entity", {})
    payment_entity = event_payload.get("payment", {}).get("entity", {})
    rz_sub_id = sub_entity.get("id") or payment_entity.get("notes", {}).get("subscription_id")

    result = {"action": "unhandled", "event": event_type}

    if event_type == "subscription.authenticated":
        # Subscription created but not yet charged — record the link
        if rz_sub_id:
            result = {"action": "authenticated", "subscription_id": rz_sub_id}

    elif event_type == "subscription.activated":
        # First payment successful — activate
        if rz_sub_id:
            await db.execute(
                update(Subscription)
                .where(Subscription.razorpay_subscription_id == rz_sub_id)
                .values(
                    status=SubscriptionStatus.ACTIVE,
                    grace_period_ends_at=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = {"action": "activated", "subscription_id": rz_sub_id}

    elif event_type == "subscription.charged":
        # Recurring payment successful — extend period, create invoice
        if rz_sub_id:
            sub_result = await db.execute(
                select(Subscription).where(
                    Subscription.razorpay_subscription_id == rz_sub_id
                )
            )
            subscription = sub_result.scalar_one_or_none()
            if subscription:
                now = datetime.now(timezone.utc)
                subscription.status = SubscriptionStatus.ACTIVE
                subscription.current_period_start = now
                subscription.current_period_end = now + timedelta(days=30)
                subscription.conversations_this_month = 0
                subscription.grace_period_ends_at = None

                payment_id = payment_entity.get("id")
                amount = payment_entity.get("amount", 0)

                invoice = Invoice(
                    doctor_id=subscription.doctor_id,
                    subscription_id=subscription.id,
                    razorpay_payment_id=payment_id,
                    razorpay_event_id=event_id,
                    amount_inr=amount // 100,  # paise to INR
                    status="paid",
                    plan=subscription.plan.value,
                    period_start=now,
                    period_end=now + timedelta(days=30),
                    paid_at=now,
                )
                db.add(invoice)
                result = {
                    "action": "charged",
                    "subscription_id": rz_sub_id,
                    "invoice_id": str(invoice.id) if invoice.id else "pending",
                }

    elif event_type == "subscription.pending":
        # Payment retry in progress — mark past_due with grace period
        if rz_sub_id:
            now = datetime.now(timezone.utc)
            await db.execute(
                update(Subscription)
                .where(Subscription.razorpay_subscription_id == rz_sub_id)
                .values(
                    status=SubscriptionStatus.PAST_DUE,
                    grace_period_ends_at=now + timedelta(days=GRACE_PERIOD_DAYS),
                    updated_at=now,
                )
            )
            result = {"action": "past_due", "subscription_id": rz_sub_id}

    elif event_type == "subscription.halted":
        # All retries failed — downgrade to expired
        if rz_sub_id:
            await db.execute(
                update(Subscription)
                .where(Subscription.razorpay_subscription_id == rz_sub_id)
                .values(
                    status=SubscriptionStatus.EXPIRED,
                    grace_period_ends_at=None,
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = {"action": "halted", "subscription_id": rz_sub_id}

    elif event_type == "subscription.cancelled":
        # Subscription cancelled (at period end or immediately)
        if rz_sub_id:
            await db.execute(
                update(Subscription)
                .where(Subscription.razorpay_subscription_id == rz_sub_id)
                .values(
                    status=SubscriptionStatus.CANCELLED,
                    cancelled_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )
            result = {"action": "cancelled", "subscription_id": rz_sub_id}

    # Record processed event for idempotency
    if event_id:
        db.add(ProcessedWebhookEvent(
            razorpay_event_id=event_id,
            event_type=event_type,
        ))

    await db.commit()
    logger.info("Webhook processed: %s", result)
    return {"status": "ok", "processed": event_type, **result}


@router.get("/subscription")
async def get_subscription(
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Get current subscription status for the authenticated doctor."""
    result = await db.execute(
        select(Subscription).where(Subscription.doctor_id == doctor.id)
    )
    sub = result.scalar_one_or_none()

    if not sub:
        return {
            "doctor_id": str(doctor.id),
            "status": "inactive",
            "plan": None,
            "payments_configured": _razorpay_configured(),
            "test_mode": _is_test_mode() if _razorpay_configured() else None,
            "message": "No active subscription.",
        }

    return {
        "doctor_id": str(doctor.id),
        "status": sub.status.value,
        "plan": sub.plan.value,
        "plan_name": SUBSCRIPTION_PLANS.get(sub.plan.value.lower(), {}).get("name", sub.plan.value),
        "price_inr": sub.price_inr,
        "razorpay_subscription_id": sub.razorpay_subscription_id,
        "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "cancel_at_period_end": sub.cancel_at_period_end,
        "cancelled_at": sub.cancelled_at.isoformat() if sub.cancelled_at else None,
        "grace_period_ends_at": sub.grace_period_ends_at.isoformat() if sub.grace_period_ends_at else None,
        "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
        "payments_configured": _razorpay_configured(),
        "test_mode": _is_test_mode() if _razorpay_configured() else None,
    }


@router.post("/cancel")
async def cancel_subscription(
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Cancel the doctor's subscription at the end of the current billing period."""
    result = await db.execute(
        select(Subscription).where(Subscription.doctor_id == doctor.id)
    )
    sub = result.scalar_one_or_none()

    if not sub:
        raise HTTPException(status_code=404, detail="No subscription found")

    if sub.status == SubscriptionStatus.CANCELLED:
        raise HTTPException(status_code=400, detail="Subscription is already cancelled")

    if sub.status == SubscriptionStatus.TRIAL:
        raise HTTPException(status_code=400, detail="Cannot cancel a free trial — it expires automatically")

    if not sub.razorpay_subscription_id:
        raise HTTPException(status_code=400, detail="No Razorpay subscription to cancel")

    # Cancel on Razorpay at cycle end
    if _razorpay_configured():
        try:
            import razorpay
            client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
            client.subscription.cancel(
                sub.razorpay_subscription_id,
                {"cancel_at_cycle_end": 1},
            )
        except Exception as e:
            logger.error("Razorpay cancel failed: %s", e)
            raise HTTPException(status_code=502, detail="Failed to cancel subscription with Razorpay")

    sub.cancel_at_period_end = True
    sub.updated_at = datetime.now(timezone.utc)
    await db.commit()

    logger.info("Subscription cancellation requested: doctor=%s rz_sub=%s", doctor.id, sub.razorpay_subscription_id)

    return {
        "status": "cancellation_scheduled",
        "cancel_at_period_end": True,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
        "message": "Your subscription will remain active until the end of the current billing period.",
    }


# --- Legacy endpoints (backward compat) ---

@router.post("/create-order")
async def create_order(
    req: CreateOrderRequest,
    doctor: Doctor = Depends(require_billing_role),
):
    """Create a Razorpay order for the caller's clinic (deferred: 503)."""
    raise HTTPException(
        status_code=503,
        detail="One-time orders are deprecated. Use POST /payments/subscribe for subscription checkout.",
    )


@router.post("/verify-payment")
async def verify_payment(
    req: VerifyPaymentRequest,
    doctor: Doctor = Depends(require_billing_role),
):
    """Verify a Razorpay checkout for the caller's clinic (deferred: 503)."""
    raise HTTPException(
        status_code=503,
        detail="Payment verification is handled via webhooks. Use POST /payments/subscribe for checkout.",
    )


@router.get("/status")
async def payment_status():
    """Report whether the payment system is configured."""
    return {
        "payments_configured": _razorpay_configured(),
        "test_mode": _is_test_mode() if _razorpay_configured() else None,
        "plans_available": len(SUBSCRIPTION_PLANS),
        "webhook_secret_set": bool(settings.RAZORPAY_WEBHOOK_SECRET),
    }
