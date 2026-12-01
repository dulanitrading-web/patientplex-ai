"""
Payment API routes — Razorpay integration for PatientPlex subscriptions.

Paid checkout is deferred until Razorpay activation is approved. Until then the
checkout endpoints authenticate the caller and respond 503 instead of creating
orders or activating subscriptions. Billing endpoints are limited to the clinic
owner/admin and always act on the caller's own clinic; a client-supplied
doctor_id is never trusted.
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import require_billing_role
from app.core.config import settings
from app.db.session import get_db
from app.models.billing import Subscription, SubscriptionStatus
from app.models.doctor import Doctor
from app.services.razorpay_service import razorpay_service, PLANS, ANNUAL_PLANS

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/payments", tags=["payments"])

# Razorpay activation is deferred (KYC, live keys, order-to-clinic binding).
# Checkout endpoints answer 503 until a reviewed change enables them.
PAYMENTS_ENABLED = False
_NOT_ENABLED = "Payments are not enabled yet. Paid checkout is not available."


class CreateOrderRequest(BaseModel):
    plan_id: str  # "starter", "growth", or "enterprise"
    annual: bool = False


class VerifyPaymentRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    plan_id: str


# === ENDPOINTS ===


@router.get("/plans")
async def list_plans():
    """List all available subscription plans (public catalogue)."""
    return {
        "monthly": {k: {"name": v["name"], "amount_inr": v["amount"] / 100, "description": v["description"]}
                     for k, v in PLANS.items()},
        "annual": {k: {"name": v["name"], "amount_inr": v["amount"] / 100, "description": v["description"]}
                   for k, v in ANNUAL_PLANS.items()},
    }


@router.post("/create-order")
async def create_order(
    req: CreateOrderRequest,
    doctor: Doctor = Depends(require_billing_role),
):
    """Create a Razorpay order for the caller's clinic (deferred: 503)."""
    raise HTTPException(status_code=503, detail=_NOT_ENABLED)


@router.post("/verify-payment")
async def verify_payment(
    req: VerifyPaymentRequest,
    doctor: Doctor = Depends(require_billing_role),
):
    """Verify a Razorpay checkout for the caller's clinic (deferred: 503).

    Never activates a subscription while payments are disabled; the previous
    implementation trusted a client-supplied doctor_id and treated "demo mode"
    as a verified payment.
    """
    raise HTTPException(status_code=503, detail=_NOT_ENABLED)


@router.get("/subscription")
async def get_subscription(
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Get current subscription status for the authenticated clinic."""
    result = await db.execute(
        select(Subscription).where(Subscription.doctor_id == doctor.id)
    )
    sub = result.scalar_one_or_none()

    if not sub:
        return {
            "doctor_id": str(doctor.id),
            "status": "inactive",
            "plan": None,
            "payments_enabled": PAYMENTS_ENABLED,
            "message": "No active subscription.",
        }

    return {
        "doctor_id": str(doctor.id),
        "status": sub.status.value,
        "plan": sub.plan.value,
        "payments_enabled": PAYMENTS_ENABLED,
        "current_period_start": sub.current_period_start.isoformat() if sub.current_period_start else None,
        "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
    }


@router.post("/webhook")
async def razorpay_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Razorpay webhook receiver. Fails closed without a configured secret."""
    webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Payment webhook not configured")

    body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")
    if not razorpay_service.verify_webhook_signature(body, signature, secret_override=webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")
    event_type = payload.get("event", "")
    event_payload = payload.get("payload", {})

    logger.info("Razorpay webhook: %s", event_type)
    result = razorpay_service.process_webhook_event(event_type, event_payload)
    doctor_id = result.get("doctor_id")

    if result["action"] == "activate_subscription" and doctor_id:
        try:
            await db.execute(
                update(Subscription)
                .where(Subscription.doctor_id == UUID(doctor_id))
                .values(status=SubscriptionStatus.ACTIVE)
            )
            await db.commit()
            logger.info("Subscription activated for doctor %s", doctor_id)
        except Exception:
            logger.exception("Failed to activate subscription for %s", doctor_id)

    elif result["action"] == "notify_payment_failure":
        logger.warning("Payment failed for doctor %s", doctor_id)
        if doctor_id:
            try:
                await db.execute(
                    update(Subscription)
                    .where(Subscription.doctor_id == UUID(doctor_id))
                    .values(status=SubscriptionStatus.PAST_DUE)
                )
                await db.commit()
            except Exception:
                logger.exception("Failed to mark past_due for %s", doctor_id)

    elif result["action"] == "cancel_subscription":
        sub_id = result.get("subscription_id")
        if sub_id:
            try:
                await db.execute(
                    update(Subscription)
                    .where(Subscription.razorpay_subscription_id == sub_id)
                    .values(status=SubscriptionStatus.CANCELLED)
                )
                await db.commit()
                logger.info("Subscription cancelled: %s", sub_id)
            except Exception:
                logger.exception("Failed to cancel subscription %s", sub_id)

    elif result["action"] == "record_renewal":
        logger.info("Subscription renewed: %s", result.get("subscription_id"))

    return {"status": "ok", "processed": event_type}


@router.get("/status")
async def payment_status():
    """Report whether paid checkout is available."""
    return {
        "payments_enabled": PAYMENTS_ENABLED,
        "razorpay_connected": razorpay_service.is_connected,
        "plans_available": len(PLANS),
    }
