"""Call handling webhook endpoints for Twilio/Exotel integration.

These endpoints receive webhooks from the voice provider when:
1. An inbound call arrives → we return TwiML to forward it to the doctor
2. The call ends → we detect missed calls and trigger WhatsApp follow-up
3. A recording is ready → we store the URL
"""

import asyncio
import hmac
import logging
from collections import OrderedDict
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from twilio.request_validator import RequestValidator

import os
from slowapi import Limiter
from slowapi.util import get_remote_address

from app.api.v1.auth import get_current_doctor
from app.core.config import settings

limiter = Limiter(key_func=get_remote_address, enabled=os.environ.get("TESTING", "").lower() != "true")
from app.db.session import get_db, async_session_factory
from app.models.call_log import CallDirection, CallLog, CallStatus
from app.models.doctor import Doctor
from app.services.call_handler import CallHandler, TwilioVoiceHandler, ExotelVoiceHandler
from app.services.call_tracking import call_tracking_service
from app.services.reporting_period import reporting_period

logger = logging.getLogger(__name__)

# --- Idempotency for Exotel status callbacks ---
# The authoritative guard is CallHandler.handle_call_completed (row lock +
# final-status check, shared by all processes). This per-process LRU is only a
# fast path, and a SID is remembered only after it was processed successfully
# so a provider retry after a failure is still handled.
_seen_call_sids: OrderedDict[str, bool] = OrderedDict()
_SEEN_CALL_MAX = 2000
_background_tasks: set[asyncio.Task] = set()


def _is_duplicate_call_status(call_sid: str) -> bool:
    """Has this process already processed this call status callback?"""
    return bool(call_sid) and call_sid in _seen_call_sids


def _mark_call_status_processed(call_sid: str) -> None:
    if not call_sid:
        return
    _seen_call_sids[call_sid] = True
    while len(_seen_call_sids) > _SEEN_CALL_MAX:
        _seen_call_sids.popitem(last=False)

router = APIRouter(prefix="/calls", tags=["calls"])


def _mask_phone(phone: str | None) -> str:
    """Keep only the last 4 digits of a phone number for logs."""
    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return f"***{digits[-4:]}" if digits else "-"


def _unsigned_webhooks_allowed(provider: str) -> bool:
    """Missing webhook credentials are tolerated only in local development."""
    if settings.ENVIRONMENT == "development":
        logger.warning("%s webhook credential not set — skipping verification (development only)", provider)
        return True
    logger.error("%s webhook credential not set — rejecting webhook", provider)
    raise HTTPException(status_code=503, detail="Webhook verification not configured")


async def verify_twilio_signature(request: Request) -> None:
    """Validate that the request genuinely came from Twilio."""
    auth_token = settings.TWILIO_AUTH_TOKEN
    if not auth_token:
        _unsigned_webhooks_allowed("Twilio")
        return

    validator = RequestValidator(auth_token)
    signature = request.headers.get("X-Twilio-Signature", "")
    url = str(request.url)
    form = await request.form()
    params = {k: v for k, v in form.items()}

    if not validator.validate(url, params, signature):
        raise HTTPException(status_code=403, detail="Invalid Twilio signature")


@router.post("/incoming", dependencies=[Depends(verify_twilio_signature)])
@limiter.limit("30/minute")
async def handle_incoming_call(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Twilio voice webhook — called when a patient dials the virtual number.

    Returns TwiML that:
    1. Forwards the call to the doctor's real phone
    2. Records the call
    3. Sets a callback URL for when the call ends
    """
    form = await request.form()
    caller = form.get("From", "")
    called = form.get("To", "")
    call_sid = form.get("CallSid", "")

    logger.info("Incoming call (SID: %s)", call_sid)

    handler = CallHandler(db)
    call_log = await handler.handle_inbound_call(
        caller_phone=caller,
        clinic_phone=called,
        call_sid=call_sid,
    )
    await db.commit()

    # Find doctor to forward to (unique match only; shared numbers route nowhere)
    doctor = await handler._find_doctor_by_phone(called)

    if doctor:
        twiml = TwilioVoiceHandler.generate_call_twiml(doctor)
    else:
        twiml = TwilioVoiceHandler.generate_missed_call_twiml("the clinic")

    return Response(content=twiml, media_type="application/xml")


@router.post("/status", dependencies=[Depends(verify_twilio_signature)])
@limiter.limit("30/minute")
async def handle_call_status(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Twilio status callback — called when a call completes or fails.

    This is where we detect missed calls and trigger the WhatsApp follow-up.
    """
    form = await request.form()
    call_sid = form.get("CallSid", "")
    call_status = form.get("CallStatus", form.get("DialCallStatus", ""))
    duration = int(form.get("CallDuration", form.get("DialCallDuration", "0")))
    recording_url = form.get("RecordingUrl", None)

    logger.info("Call status: SID=%s status=%s duration=%ds", call_sid, call_status, duration)

    handler = CallHandler(db)
    call_log = await handler.handle_call_completed(
        call_sid=call_sid,
        status=call_status,
        duration=duration,
        recording_url=recording_url,
    )

    return {"status": "ok"}


@router.post("/status/recording", dependencies=[Depends(verify_twilio_signature)])
async def handle_recording_ready(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Twilio recording status callback — called when a call recording is ready."""
    form = await request.form()
    call_sid = form.get("CallSid", "")
    recording_url = form.get("RecordingUrl", "")

    if call_sid and recording_url:
        result = await db.execute(
            select(CallLog).where(CallLog.platform_call_sid == call_sid)
        )
        call_log = result.scalar_one_or_none()
        if call_log:
            call_log.recording_url = recording_url
            await db.commit()

    return {"status": "ok"}


@router.post("/sms", dependencies=[Depends(verify_twilio_signature)])
@limiter.limit("30/minute")
async def handle_incoming_sms(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Twilio SMS webhook — processes incoming text messages through AI receptionist.

    When a patient sends an SMS to the Twilio number, this endpoint:
    1. Identifies which doctor the number belongs to
    2. Passes the message to the AI receptionist
    3. Sends back the AI response as an SMS reply
    """
    form = await request.form()
    sender = form.get("From", "")
    to_number = form.get("To", "")
    body = form.get("Body", "").strip()

    if not sender or not body:
        return Response(content="<Response></Response>", media_type="application/xml")

    logger.info("Incoming SMS received (%d chars)", len(body))

    # Find the doctor this number belongs to
    # Match on twilio_phone_number first (exact match), then whatsapp/phone
    clean_to = to_number.replace("+", "").replace(" ", "")[-10:]
    result = await db.execute(
        select(Doctor).where(
            Doctor.twilio_phone_number.contains(clean_to)
            | Doctor.whatsapp_number.contains(clean_to)
            | Doctor.phone.contains(clean_to)
        )
    )
    doctor = result.scalar_one_or_none()

    if not doctor:
        # Fallback: try matching the full Twilio number with + prefix
        result = await db.execute(
            select(Doctor).where(
                Doctor.twilio_phone_number == to_number
            )
        )
        doctor = result.scalar_one_or_none()

    if not doctor:
        # Last resort: if only one doctor exists, use them (single-clinic mode)
        result = await db.execute(select(Doctor).limit(2))
        doctors = result.scalars().all()
        if len(doctors) == 1:
            doctor = doctors[0]
            logger.info("Single-clinic fallback: routing SMS to %s", doctor.clinic_name)

    logger.info("Doctor lookup for %s: %s", to_number, doctor.clinic_name if doctor else "NOT FOUND")

    if doctor:
        from app.services.ai_receptionist import AIReceptionist, HumanHandoffActive
        try:
            receptionist = AIReceptionist(doctor, db)
            response_text = await receptionist.process_message(sender, body)
        except HumanHandoffActive:
            # Clinic staff are handling this patient: no automatic SMS reply.
            return Response(content="<Response></Response>", media_type="application/xml")
        except Exception as exc:
            logger.error("AI receptionist error: %s", type(exc).__name__)
            response_text = f"Thank you for reaching out to {doctor.clinic_name or 'our clinic'}. We'll get back to you shortly."
    else:
        response_text = "Thank you for your message. We'll get back to you shortly."

    # Return TwiML response — escape to prevent XML injection
    from xml.sax.saxutils import escape as xml_escape
    twiml = f'<Response><Message>{xml_escape(response_text)}</Message></Response>'
    return Response(content=twiml, media_type="application/xml")


# ---- Exotel webhook endpoints ----


async def verify_exotel_signature(request: Request) -> None:
    """Validate that the request came from Exotel.

    Exotel passthru/status callbacks carry no HMAC, so a shared secret is
    configured in the callback URL (?secret=) or the x-exotel-secret header.
    Fails closed outside development when EXOTEL_WEBHOOK_SECRET is unset.
    """
    if settings.CALL_PROVIDER != "exotel":
        raise HTTPException(status_code=403, detail="Exotel provider not configured")
    webhook_secret = settings.EXOTEL_WEBHOOK_SECRET
    if not webhook_secret:
        _unsigned_webhooks_allowed("Exotel")
        return
    provided = request.headers.get("x-exotel-secret", "") or request.query_params.get("secret", "")
    if not hmac.compare_digest(provided.encode(), webhook_secret.encode()):
        raise HTTPException(status_code=401, detail="Invalid webhook secret")


@router.post("/exotel/incoming", dependencies=[Depends(verify_exotel_signature)])
@limiter.limit("30/minute")
async def handle_exotel_incoming_call(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Exotel passthru applet webhook — called when a patient dials the ExoPhone.

    Returns JSON response telling Exotel to:
    1. Connect the call to the doctor's real phone
    2. Record the call
    3. Send status callback when call ends
    """
    form = await request.form()
    form_data = {k: v for k, v in form.items()}
    parsed = ExotelVoiceHandler.parse_incoming_webhook(form_data)

    logger.info(
        "Exotel incoming call (SID: %s)", parsed["call_sid"],
    )

    handler = CallHandler(db)
    # Find the clinic first (unique number match, else single-clinic mode) so
    # the call is logged against the clinic it is forwarded to.
    doctor = await handler._find_doctor_by_phone(parsed["called"])
    if not doctor:
        doctors = (await db.execute(select(Doctor).limit(2))).scalars().all()
        if len(doctors) == 1:
            doctor = doctors[0]

    await handler.handle_inbound_call(
        caller_phone=parsed["caller"],
        clinic_phone=parsed["called"],
        call_sid=parsed["call_sid"],
        doctor_id=doctor.id if doctor else None,
    )
    await db.commit()

    if doctor:
        response = ExotelVoiceHandler.generate_connect_response(doctor)
    else:
        response = ExotelVoiceHandler.generate_greeting_response("the clinic")

    return response


@router.post("/exotel/status", dependencies=[Depends(verify_exotel_signature)])
@limiter.limit("60/minute")
async def handle_exotel_call_status(
    request: Request,
):
    """Exotel status callback — called when a call completes or fails.

    Returns 200 immediately. Processes call status and missed-call
    follow-up in a background task. Deduplicates on CallSid so a
    missed-call WhatsApp follow-up fires exactly once.
    """
    form = await request.form()
    form_data = {k: v for k, v in form.items()}
    parsed = ExotelVoiceHandler.parse_status_webhook(form_data)

    call_sid = parsed["call_sid"]

    # Idempotency: skip duplicate status callbacks
    if _is_duplicate_call_status(call_sid):
        logger.info("Skipping duplicate Exotel status callback for SID=%s", call_sid)
        return {"status": "ok", "deduplicated": True}

    logger.info(
        "Exotel call status: SID=%s status=%s duration=%ds",
        call_sid, parsed["status"], parsed["duration"],
    )

    # Process in background — don't block the 200 response
    task = asyncio.create_task(_process_call_status(
        call_sid=call_sid,
        status=parsed["status"],
        duration=parsed["duration"],
        recording_url=parsed["recording_url"],
    ))
    # Keep a reference so the task is not garbage-collected mid-flight.
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return {"status": "ok"}


async def _process_call_status(
    call_sid: str,
    status: str,
    duration: int,
    recording_url: str | None,
) -> None:
    """Background task: update call log and trigger missed-call follow-up."""
    try:
        async with async_session_factory() as db:
            handler = CallHandler(db)
            call_log = await handler.handle_call_completed(
                call_sid=call_sid,
                status=status,
                duration=duration,
                recording_url=recording_url,
            )
        if call_log is not None:
            _mark_call_status_processed(call_sid)
    except Exception as exc:
        # Exception text can carry SQL parameters (phone numbers): type only.
        logger.error("Failed to process call status for SID=%s: %s", call_sid, type(exc).__name__)


# ---- Dashboard endpoints (protected) ----

@router.get("/logs")
async def list_call_logs(
    status: CallStatus | None = None,
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List call logs for the authenticated doctor."""
    query = select(CallLog).where(CallLog.doctor_id == doctor.id)
    if status:
        query = query.where(CallLog.status == status)
    query = query.order_by(CallLog.created_at.desc()).limit(limit).offset(offset)

    result = await db.execute(query)
    logs = result.scalars().all()

    return {
        "call_logs": [
            {
                "id": str(cl.id),
                "caller_phone": cl.caller_phone,
                "direction": cl.direction.value,
                "status": cl.status.value,
                "duration_seconds": cl.duration_seconds,
                "recording_url": cl.recording_url,
                "whatsapp_followup_sent": cl.whatsapp_followup_sent,
                "started_at": cl.started_at.isoformat(),
                "created_at": cl.created_at.isoformat(),
            }
            for cl in logs
        ],
        "count": len(logs),
    }


# A call that never reached a person. When a WhatsApp follow-up is sent for a
# missed call its status becomes WHATSAPP_TRIGGERED, so it must still count.
MISSED_STATUSES = (CallStatus.MISSED, CallStatus.BUSY, CallStatus.VOICEMAIL, CallStatus.WHATSAPP_TRIGGERED)


@router.get("/stats")
async def call_stats(
    days: int = Query(30, ge=1, le=365),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Call statistics for the last ``days`` clinic-local days (today included)."""
    period = reporting_period(days)

    result = await db.execute(
        select(CallLog.status, CallLog.whatsapp_followup_sent).where(
            and_(
                CallLog.doctor_id == doctor.id,
                CallLog.created_at >= period.start_utc,
                CallLog.created_at < period.end_utc,
            )
        )
    )
    logs = result.all()

    total = len(logs)
    answered = sum(1 for status, _ in logs if status == CallStatus.ANSWERED)
    missed = sum(1 for status, _ in logs if status in MISSED_STATUSES)
    followed_up = sum(1 for status, sent in logs if sent and status in MISSED_STATUSES)

    return {
        **period.as_dict(),
        "total_calls": total,
        "answered": answered,
        "missed": missed,
        # A follow-up message was sent; this is not proof the patient booked.
        "whatsapp_followup_sent": followed_up,
        "recovered_via_whatsapp": followed_up,
        "followup_rate": round(followed_up / missed * 100, 1) if missed > 0 else None,
        "recovery_rate": round(followed_up / missed * 100, 1) if missed > 0 else None,
        "answer_rate": round(answered / total * 100, 1) if total > 0 else None,
    }


# ---- Call Tracking Number Management ----

@router.post("/tracking/provision")
async def provision_tracking_number(
    doctor: Doctor = Depends(get_current_doctor),
):
    """Provision a Twilio virtual number for call tracking.

    This number is used in Google Ads call extensions so PatientPlex
    captures every caller's real phone number (Google normally blurs it).
    """
    result = await call_tracking_service.provision_number(
        country_code="IN",
        webhook_base_url=None,  # Uses BACKEND_URL env var
    )
    return result


@router.get("/tracking/numbers")
async def list_tracking_numbers(
    doctor: Doctor = Depends(get_current_doctor),
):
    """List all provisioned Twilio tracking numbers."""
    numbers = await call_tracking_service.list_numbers()
    return {"numbers": numbers, "provider": settings.CALL_PROVIDER, "connected": call_tracking_service.is_connected}


@router.post("/callback")
async def initiate_callback(
    caller_phone: str = Query(..., description="Patient phone number to call back"),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Initiate a callback to a patient whose number was captured.

    Uses the clinic's Twilio virtual number to call the patient back,
    then connects them to the doctor's real phone.
    """
    clinic_phone = doctor.whatsapp_number or doctor.phone
    clinic_name = doctor.clinic_name or f"Dr. {doctor.full_name}'s clinic"

    result = await call_tracking_service.initiate_callback(
        from_number=clinic_phone,
        to_number=caller_phone,
        clinic_name=clinic_name,
    )

    # Log the outbound call
    if result.get("status") == "calling":
        call_log = CallLog(
            doctor_id=doctor.id,
            caller_phone=caller_phone,
            clinic_phone=clinic_phone,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.RINGING,
            started_at=datetime.now(timezone.utc),
            platform_call_sid=result.get("call_sid"),
            platform_provider=settings.CALL_PROVIDER,
        )
        db.add(call_log)
        await db.commit()

    return result
