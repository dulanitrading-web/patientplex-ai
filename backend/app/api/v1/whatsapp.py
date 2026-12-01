"""WhatsApp webhook and conversation management endpoints."""

import asyncio
import hashlib
import hmac
import logging
import os
from collections import OrderedDict
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import and_, select, func
from sqlalchemy.ext.asyncio import AsyncSession

from slowapi import Limiter
from slowapi.util import get_remote_address

from app.api.v1.auth import get_current_doctor
from app.core.config import settings

limiter = Limiter(key_func=get_remote_address, enabled=os.environ.get("TESTING", "").lower() != "true")
from app.db.session import get_db, async_session_factory
from app.models.conversation import Appointment, Conversation, ConversationStatus
from app.models.doctor import Doctor
from app.services.ai_receptionist import AIReceptionist, HumanHandoffActive
from app.services.whatsapp import DeliveryContext, numbers_match, whatsapp_service
from app.services.whatsapp_delivery import apply_statuses, extract_statuses
from app.models.message_delivery import MessageDelivery

logger = logging.getLogger(__name__)

# --- Idempotency: dedupe Meta webhook message IDs (in-memory LRU) ---
_seen_message_ids: OrderedDict[str, bool] = OrderedDict()
_SEEN_MAX = 5000


def _is_duplicate_message(message_id: str) -> bool:
    """Check if we've already processed this Meta message ID. Thread-safe for asyncio."""
    if not message_id:
        return False
    if message_id in _seen_message_ids:
        return True
    _seen_message_ids[message_id] = True
    while len(_seen_message_ids) > _SEEN_MAX:
        _seen_message_ids.popitem(last=False)
    return False

router = APIRouter(prefix="/whatsapp", tags=["whatsapp"])

# Keep references to fire-and-forget tasks so they are not garbage-collected
# before they finish.
_background_tasks: set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


@router.get("/webhook")
@limiter.limit("30/minute")
async def verify_webhook(request: Request):
    """Webhook verification endpoint for WhatsApp/Meta webhook setup.

    Meta sends a GET request with hub.mode, hub.verify_token, and hub.challenge.
    """
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    expected = settings.WHATSAPP_VERIFY_TOKEN
    if (
        mode == "subscribe"
        and expected
        and token
        and hmac.compare_digest(token, expected)
        and challenge
    ):
        logger.info("Webhook verified")
        # Meta expects the challenge echoed back as the plain response body.
        return PlainTextResponse(challenge)
    if not expected:
        logger.error("WHATSAPP_VERIFY_TOKEN is not set — webhook verification refused")

    raise HTTPException(status_code=403, detail="Verification failed")


async def verify_meta_signature(request: Request) -> None:
    """Validate X-Hub-Signature-256 against the WhatsApp app's secret.

    Meta signs webhooks with the secret of the app subscribed to the WhatsApp
    Business Account. That may be a different app from the Meta Ads app, so
    WHATSAPP_APP_SECRET and META_APP_SECRET are both accepted.
    """
    secrets_ = [s for s in (settings.WHATSAPP_APP_SECRET, settings.META_APP_SECRET) if s]
    if not secrets_:
        # Fail closed everywhere except explicit local development, so an
        # unset ENVIRONMENT cannot silently disable signature checks.
        if settings.ENVIRONMENT != "development":
            logger.error("WhatsApp app secret is not set — rejecting unsigned WhatsApp webhook")
            raise HTTPException(status_code=503, detail="Webhook verification not configured")
        logger.warning("WhatsApp app secret is empty — skipping signature verification (dev mode only)")
        return

    signature_header = request.headers.get("X-Hub-Signature-256", "")
    if not signature_header.startswith("sha256="):
        raise HTTPException(status_code=403, detail="Invalid signature format")

    raw_body = await request.body()
    received = signature_header[7:]
    for secret in secrets_:
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(received, expected):
            return
    raise HTTPException(status_code=403, detail="Invalid webhook signature")


@router.post("/webhook", dependencies=[Depends(verify_meta_signature)])
@limiter.limit("60/minute")
async def receive_message(request: Request):
    """Receive incoming WhatsApp messages and process through AI receptionist.

    Returns 200 immediately and processes messages in a background task.
    Meta retries on timeout, so fast response is critical.
    Deduplicates on message ID to prevent double-processing.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    # Parse Meta webhook payload — collect messages to process
    tasks_to_run = []
    entries = body.get("entry", [])
    for entry in entries:
        changes = entry.get("changes", [])
        for change in changes:
            value = change.get("value", {})
            messages = value.get("messages", [])

            for message in messages:
                msg_id = message.get("id", "")

                # Idempotency: skip already-processed messages
                if _is_duplicate_message(msg_id):
                    logger.info("Skipping duplicate message %s", msg_id)
                    continue

                if message.get("type") != "text":
                    logger.info("Ignoring non-text WhatsApp message")
                    continue

                sender_phone = message.get("from", "")
                text = message.get("text", {}).get("body", "")
                phone_number_id = value.get("metadata", {}).get("phone_number_id", "")
                display_phone = value.get("metadata", {}).get("display_phone_number", "")

                if not sender_phone or not text:
                    continue

                tasks_to_run.append({
                    "sender_phone": sender_phone,
                    "text": text,
                    "phone_number_id": phone_number_id,
                    "display_phone": display_phone,
                })

    statuses = extract_statuses(body)
    if statuses:
        _spawn(_process_statuses(statuses))

    # Fire background tasks for each message — don't block the 200 response
    for task_data in tasks_to_run:
        _spawn(_process_whatsapp_message(
            sender_phone=task_data["sender_phone"],
            text=task_data["text"],
            phone_number_id=task_data["phone_number_id"],
            display_phone=task_data["display_phone"],
        ))

    return {"status": "ok"}


async def _process_statuses(statuses: list[dict]) -> None:
    """Background task: record Meta delivery statuses (sent/delivered/read/failed)."""
    try:
        async with async_session_factory() as db:
            await apply_statuses(db, statuses)
    except Exception as exc:
        logger.error("WhatsApp status processing failed: %s", type(exc).__name__)


async def _process_whatsapp_message(
    sender_phone: str,
    text: str,
    phone_number_id: str,
    display_phone: str,
) -> None:
    """Background task: process a WhatsApp message through AI receptionist.

    Uses its own DB session since the request session is closed after 200.
    Retries WhatsApp send with backoff on failure.
    """
    try:
        async with async_session_factory() as db:
            # Find which doctor this WhatsApp number belongs to
            doctor = await _find_doctor_by_whatsapp(db, {
                "metadata": {
                    "phone_number_id": phone_number_id,
                    "display_phone_number": display_phone,
                }
            })
            if doctor is None:
                logger.warning("No clinic matched incoming WhatsApp message")
                return

            # Process through AI receptionist
            receptionist = AIReceptionist(doctor, db)
            response_text = await receptionist.process_message(sender_phone, text)

            # Send response back via WhatsApp — retry with backoff
            await _send_with_retry(
                to=sender_phone,
                message=response_text,
                phone_number_id=phone_number_id,
                delivery=DeliveryContext(db=db, doctor_id=doctor.id, purpose="ai_reply"),
            )
            await db.commit()
    except HumanHandoffActive:
        # Staff own this conversation; the message is saved for them and the
        # AI deliberately does not reply.
        return
    except Exception as exc:
        logger.error("WhatsApp processing failed: %s", type(exc).__name__)


async def _send_with_retry(
    to: str,
    message: str,
    phone_number_id: str,
    max_attempts: int = 3,
    backoff_seconds: tuple[int, ...] = (30, 120, 600),
    delivery: DeliveryContext | None = None,
) -> dict:
    """Retry explicit rate-limit responses without resending ambiguous deliveries."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be positive")

    for attempt in range(max_attempts):
        result = await whatsapp_service.send_message(
            to=to, message=message, phone_number_id=phone_number_id, delivery=delivery,
        )
        if not result.get("retryable") or attempt + 1 == max_attempts:
            break
        if backoff_seconds:
            await asyncio.sleep(backoff_seconds[min(attempt, len(backoff_seconds) - 1)])
    return result


def _digits_only(column):
    """SQL expression stripping common phone formatting characters."""
    expr = column
    for ch in (" ", "-", "+", "(", ")", "."):
        expr = func.replace(expr, ch, "")
    return expr


async def _find_doctor_by_whatsapp(db: AsyncSession, webhook_value: dict) -> Doctor | None:
    """Find the doctor associated with the receiving WhatsApp business number."""
    phone_number_id = webhook_value.get("metadata", {}).get("phone_number_id", "")
    display_phone = webhook_value.get("metadata", {}).get("display_phone_number", "")

    # Match the business number Meta received the message on against the
    # clinic's saved WhatsApp number (last 10 digits, formatting ignored).
    clean = "".join(ch for ch in display_phone if ch.isdigit())
    if len(clean) >= 10:
        result = await db.execute(
            select(Doctor).where(_digits_only(Doctor.whatsapp_number).contains(clean[-10:]))
        )
        candidates = [d for d in result.scalars().all() if numbers_match(d.whatsapp_number, clean)]
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            logger.error(
                "WhatsApp business number is saved on %d clinics; refusing to route "
                "(phone_number_id=%s)", len(candidates), phone_number_id,
            )
            return None

    logger.warning(
        "No clinic has this WhatsApp business number saved in Settings "
        "(phone_number_id=%s) — message will not be processed",
        phone_number_id,
    )
    return None


# ---- Protected endpoints for doctor dashboard ----


@router.post("/test")
@limiter.limit("5/minute")
async def send_test_message(
    request: Request,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Send a test WhatsApp message to the doctor's own number.

    This verifies the full pipeline: credentials → Meta API → delivery.
    Rate-limited to 5/minute to prevent abuse.
    """
    if not doctor.whatsapp_number:
        raise HTTPException(status_code=400, detail="Set your WhatsApp number in Settings first")

    if not whatsapp_service.is_connected:
        raise HTTPException(
            status_code=503,
            detail="WhatsApp is not configured on the server. "
                   "Set WHATSAPP_API_TOKEN and WHATSAPP_PHONE_NUMBER_ID.",
        )

    result = await whatsapp_service.send_message(
        to=doctor.whatsapp_number,
        message=(
            f"✅ *PatientPlex AI — Test Message*\n\n"
            f"This confirms WhatsApp is working for *{doctor.clinic_name or doctor.full_name}*.\n\n"
            f"Your AI receptionist is ready to handle patient conversations, "
            f"book appointments, and send reminders automatically.\n\n"
            f"_Sent from your PatientPlex dashboard._"
        ),
        delivery=DeliveryContext(db=db, doctor_id=doctor.id, purpose="test"),
    )
    await db.commit()

    if result.get("error"):
        return {
            "success": False,
            "error": result["error"],
            "category": result.get("category"),
            "action": result.get("action"),
        }

    return {
        "success": True,
        "message": "Test message sent! Check your WhatsApp.",
        "message_id": (result.get("messages") or [{}])[0].get("id"),
    }


@router.get("/conversations")
async def list_conversations(
    status: ConversationStatus | None = None,
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List all conversations for the authenticated doctor."""
    query = select(Conversation).where(Conversation.doctor_id == doctor.id)
    if status:
        query = query.where(Conversation.status == status)
    query = query.order_by(Conversation.updated_at.desc()).limit(limit).offset(offset)

    result = await db.execute(query)
    conversations = result.scalars().all()

    return {
        "conversations": [
            {
                "id": str(c.id),
                "patient_phone": c.patient_phone,
                "patient_name": c.patient_name,
                "treatment_interest": c.treatment_interest,
                "status": c.status.value,
                "source": c.source,
                "message_count": len(c.messages),
                "appointment_datetime": c.appointment_datetime.isoformat() if c.appointment_datetime else None,
                "created_at": c.created_at.isoformat(),
                "updated_at": c.updated_at.isoformat(),
            }
            for c in conversations
        ],
        "count": len(conversations),
    }


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get a single conversation with full message history."""
    result = await db.execute(
        select(Conversation).where(
            and_(Conversation.id == conversation_id, Conversation.doctor_id == doctor.id)
        )
    )
    conversation = result.scalar_one_or_none()
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found")

    return {
        "id": str(conversation.id),
        "patient_phone": conversation.patient_phone,
        "patient_name": conversation.patient_name,
        "treatment_interest": conversation.treatment_interest,
        "status": conversation.status.value,
        "messages": conversation.messages,
        "source": conversation.source,
        "utm_campaign": conversation.utm_campaign,
        "utm_source": conversation.utm_source,
        "appointment_datetime": conversation.appointment_datetime.isoformat() if conversation.appointment_datetime else None,
        "created_at": conversation.created_at.isoformat(),
    }


@router.get("/deliveries")
async def list_deliveries(
    status: str | None = Query(None, description="accepted, sent, delivered, read, failed, rejected, unknown"),
    problems_only: bool = Query(False, description="Only failed, rejected, or unknown messages"),
    limit: int = Query(50, ge=1, le=200),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Outbound patient messages with the delivery status Meta reported.

    Lets the receptionist see failures and take over (call the patient).
    """
    query = select(MessageDelivery).where(MessageDelivery.doctor_id == doctor.id)
    if problems_only:
        query = query.where(MessageDelivery.status.in_(("failed", "rejected", "unknown")))
    elif status:
        query = query.where(MessageDelivery.status == status)
    rows = (await db.execute(query.order_by(MessageDelivery.created_at.desc()).limit(limit))).scalars().all()

    appointment_ids = {r.appointment_id for r in rows if r.appointment_id}
    appointments = {}
    if appointment_ids:
        appts = await db.execute(
            select(Appointment).where(
                Appointment.id.in_(appointment_ids), Appointment.doctor_id == doctor.id
            )
        )
        appointments = {a.id: a for a in appts.scalars().all()}

    def _appt(row):
        a = appointments.get(row.appointment_id)
        if a is None:
            return None
        return {
            "id": str(a.id),
            "patient_name": a.patient_name,
            "patient_phone": a.patient_phone,
            "date": a.appointment_date.isoformat() if a.appointment_date else None,
            "time": a.appointment_time.strftime("%H:%M") if a.appointment_time else None,
        }

    return {
        "deliveries": [
            {
                "id": str(r.id),
                "purpose": r.purpose,
                "status": r.status,
                "error_category": r.error_category,
                "error_code": r.error_code,
                "error_detail": r.error_detail,
                "recipient_last4": r.recipient_last4,
                "appointment": _appt(r),
                "conversation_id": str(r.conversation_id) if r.conversation_id else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ],
        "count": len(rows),
    }
