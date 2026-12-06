"""Billing and subscription management endpoints."""

import hashlib
import hmac
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor, require_billing_role
from app.core.audit import log_audit
from app.core.config import settings
from app.db.session import get_db
from app.models.billing import PLAN_CONFIG, PlanTier, Subscription
from app.models.conversation import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.services.billing_service import BillingService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/billing", tags=["billing"])


class SubscribeRequest(BaseModel):
    plan: str  # STARTER, GROWTH, ENTERPRISE


@router.get("/plans")
async def list_plans():
    """List all available subscription plans with pricing and features."""
    plans = []
    for tier, config in PLAN_CONFIG.items():
        if tier == PlanTier.FREE_TRIAL:
            continue
        plans.append({
            "id": tier.value,
            "name": tier.value.replace("_", " ").title(),
            "price_inr": config["price_inr"],
            "max_conversations": config["max_conversations"],
            "max_campaigns": config["max_campaigns"],
            "platforms": config["platforms"],
            "features": config["features"],
        })
    return {"plans": plans}


@router.get("/subscription")
async def get_subscription(
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Get the doctor's current subscription status."""
    billing = BillingService(db)
    sub = await billing.get_subscription(doctor.id)

    if not sub:
        return {"subscription": None, "message": "No subscription. Start a free trial."}

    config = PLAN_CONFIG.get(sub.plan, {})

    return {
        "subscription": {
            "id": str(sub.id),
            "plan": sub.plan.value,
            "status": sub.status.value,
            "price_inr": sub.price_inr,
            "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
            "current_period_end": sub.current_period_end.isoformat() if sub.current_period_end else None,
            "conversations_used": sub.conversations_this_month,
            "conversations_limit": config.get("max_conversations", 0),
            "campaigns_used": sub.campaigns_count,
            "campaigns_limit": config.get("max_campaigns", 0),
        },
    }


@router.post("/subscribe")
async def subscribe(
    body: SubscribeRequest,
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Subscribe to a paid plan (or upgrade/downgrade)."""
    try:
        plan = PlanTier(body.plan)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid plan: {body.plan}")

    if plan == PlanTier.FREE_TRIAL:
        raise HTTPException(status_code=400, detail="Cannot subscribe to free trial directly")

    billing = BillingService(db)
    result = await billing.create_razorpay_subscription(doctor, plan)
    return result


@router.post("/start-trial")
async def start_trial(
    doctor: Doctor = Depends(require_billing_role),
    db: AsyncSession = Depends(get_db),
):
    """Start a 14-day free trial."""
    billing = BillingService(db)
    existing = await billing.get_subscription(doctor.id)
    if existing:
        raise HTTPException(status_code=400, detail="Trial already started")

    sub = await billing.create_trial(doctor.id)
    await db.commit()

    return {
        "message": "14-day free trial started",
        "trial_ends_at": sub.trial_ends_at.isoformat() if sub.trial_ends_at else None,
        "plan": "FREE_TRIAL",
    }


@router.get("/check/{feature}")
async def check_feature_access(
    feature: str,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Check if the doctor's plan allows a specific feature."""
    billing = BillingService(db)
    return await billing.check_limit(doctor.id, feature)


@router.post("/webhook/razorpay")
async def razorpay_webhook(request: Request, db: AsyncSession = Depends(get_db)):
    """Razorpay webhook handler — processes payment and subscription events.

    Razorpay sends: subscription.activated, subscription.charged,
    subscription.cancelled, payment.failed, etc.
    """
    body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")

    # Verify webhook signature using HMAC-SHA256
    webhook_secret = settings.RAZORPAY_WEBHOOK_SECRET
    if not webhook_secret:
        raise HTTPException(status_code=503, detail="Payment webhook not configured")
    expected = hmac.new(webhook_secret.encode(), body, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=403, detail="Invalid webhook signature")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event = payload.get("event", "")
    event_payload = payload.get("payload", {})

    billing = BillingService(db)
    result = await billing.handle_razorpay_webhook(event, event_payload)

    log_audit(
        action="razorpay_webhook",
        resource="billing",
        details={"event": event, "result": result},
    )
    logger.info("Razorpay webhook: event=%s result=%s", event, result)
    return {"status": "ok", **result}


# Per-plan limits not already in PLAN_CONFIG
_PATIENT_LIMITS = {
    PlanTier.FREE_TRIAL: 50,
    PlanTier.STARTER: 100,
    PlanTier.GROWTH: 500,
    PlanTier.ENTERPRISE: -1,  # unlimited
}

_APPOINTMENT_LIMITS = {
    PlanTier.FREE_TRIAL: 100,
    PlanTier.STARTER: 200,
    PlanTier.GROWTH: 1000,
    PlanTier.ENTERPRISE: -1,
}


def _usage_bucket(used: int, limit: int) -> dict:
    unlimited = limit < 0
    return {
        "used": used,
        "limit": None if unlimited else limit,
        "unlimited": unlimited,
    }


@router.get("/usage")
async def get_usage(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Return current usage counts against plan limits.

    All queries are scoped to the authenticated doctor's doctor_id.
    """
    # Determine plan tier from subscription
    sub_result = await db.execute(
        select(Subscription).where(Subscription.doctor_id == doctor.id)
    )
    sub = sub_result.scalar_one_or_none()
    plan = sub.plan if sub else PlanTier.FREE_TRIAL
    plan_config = PLAN_CONFIG.get(plan, PLAN_CONFIG[PlanTier.FREE_TRIAL])

    # Patient count
    patients_result = await db.execute(
        select(func.count(Patient.id)).where(Patient.doctor_id == doctor.id)
    )
    patients_count = patients_result.scalar() or 0

    # Appointments this month
    now = datetime.now(timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    appts_result = await db.execute(
        select(func.count(Appointment.id)).where(
            Appointment.doctor_id == doctor.id,
            Appointment.created_at >= month_start,
        )
    )
    appointments_this_month = appts_result.scalar() or 0

    # WhatsApp / AI conversations this month (tracked on the subscription row)
    wa_used = sub.conversations_this_month if sub else 0

    # Limits
    patient_limit = _PATIENT_LIMITS.get(plan, 50)
    appointment_limit = _APPOINTMENT_LIMITS.get(plan, 100)
    wa_limit = plan_config.get("max_conversations", 50)

    return {
        "patients": _usage_bucket(patients_count, patient_limit),
        "appointments_this_month": _usage_bucket(appointments_this_month, appointment_limit),
        "whatsapp_messages_this_month": _usage_bucket(wa_used, wa_limit),
        "ai_conversations_this_month": _usage_bucket(wa_used, wa_limit),
        "plan": plan.value,
    }
