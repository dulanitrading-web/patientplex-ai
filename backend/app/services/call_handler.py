"""Missed call detection and automated WhatsApp follow-up.

Flow:
1. Patient calls clinic number (Twilio/Exotel virtual number)
2. Call is forwarded to doctor's real phone
3. If doctor doesn't answer (missed/busy) → system detects this
4. Within 30 seconds, patient gets a WhatsApp message:
   "Hi! Sorry we missed your call at [clinic name]. Our AI assistant
    can help you book an appointment right now. What treatment are
    you looking for?"
5. AI receptionist takes over from there → books appointment
6. Doctor gets WhatsApp notification with patient details + booked time
7. Google Calendar event created
8. Conversion tracked at every step
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.call_log import CallDirection, CallLog, CallStatus, ConversionEvent, ConversionStage
from app.models.conversation import Conversation, ConversationStatus
from app.models.doctor import Doctor
from app.services.whatsapp import DeliveryContext, whatsapp_service
from app.services.conversion_tracker import ConversionTracker
from app.services.patient_records import find_patient, mask_phone

logger = logging.getLogger(__name__)

# Provider statuses that are progress updates, not the end of the call.
# Twilio/Exotel send these when intermediate callbacks are enabled; they must
# never be read as a missed call.
IN_PROGRESS_STATUSES = {"queued", "initiated", "ringing", "in-progress", "answered"}
# Do not send a second missed-call WhatsApp to the same caller this soon.
MISSED_CALL_FOLLOWUP_WINDOW = timedelta(hours=12)
_FINAL_CALL_STATUSES = {
    CallStatus.ANSWERED, CallStatus.MISSED, CallStatus.BUSY, CallStatus.FAILED,
    CallStatus.WHATSAPP_TRIGGERED, CallStatus.VOICEMAIL,
}


class CallHandler:
    """Handles inbound calls, missed call detection, and automated follow-up."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.tracker = ConversionTracker(db)

    async def _call_by_sid(self, call_sid: str, lock: bool = False) -> CallLog | None:
        if not call_sid:
            return None
        query = (
            select(CallLog).where(CallLog.platform_call_sid == call_sid)
            .order_by(CallLog.created_at.asc()).limit(1)
        )
        if lock:
            query = query.with_for_update()
        return await self.db.scalar(query)

    async def handle_inbound_call(
        self,
        caller_phone: str,
        clinic_phone: str,
        call_sid: str,
        doctor_id: UUID | None = None,
    ) -> CallLog | None:
        """Log an inbound call when it starts ringing.

        Called by the Twilio/Exotel webhook when a call comes in. A provider
        retry for the same CallSid returns the existing log instead of
        creating a duplicate. Calls to a number no clinic owns are not logged.
        """
        existing = await self._call_by_sid(call_sid)
        if existing is not None:
            logger.info("Duplicate inbound call webhook ignored (SID %s)", call_sid)
            return existing

        doctor = await self._find_doctor_by_phone(clinic_phone, doctor_id)
        if not doctor:
            # The old placeholder doctor id violated the doctors FK and failed
            # the webhook; there is no clinic to attribute this call to.
            logger.warning("No clinic matched inbound call; not logged")
            return None
        doctor_id_val = doctor.id

        call_log = CallLog(
            doctor_id=doctor_id_val,
            caller_phone=caller_phone,
            clinic_phone=clinic_phone,
            direction=CallDirection.INBOUND,
            status=CallStatus.RINGING,
            started_at=datetime.now(timezone.utc),
            platform_call_sid=call_sid or None,
            platform_provider=settings.CALL_PROVIDER,
        )
        self.db.add(call_log)
        await self.db.flush()

        # Track conversion event
        await self.tracker.track(
            doctor_id=doctor_id_val,
            patient_phone=caller_phone,
            stage=ConversionStage.CALL_ATTEMPTED,
            source_channel="call",
            call_log_id=call_log.id,
        )

        return call_log

    async def handle_call_completed(
        self,
        call_sid: str,
        status: str,
        duration: int = 0,
        recording_url: str | None = None,
    ) -> CallLog | None:
        """Handle call completion — detect missed calls and trigger WhatsApp.

        Called by the Twilio/Exotel status callback webhook.

        Args:
            call_sid: Platform call identifier
            status: "completed", "no-answer", "busy", "failed", "canceled"
            duration: Call duration in seconds
            recording_url: URL of call recording if enabled

        Idempotent: a repeated callback for a call that already reached a final
        status changes nothing and never sends a second WhatsApp follow-up.
        """
        status = (status or "").strip().lower()
        if status in IN_PROGRESS_STATUSES:
            return None

        # Row lock (Postgres) so two concurrent callbacks cannot both act.
        call_log = await self._call_by_sid(call_sid, lock=True)
        if not call_log:
            logger.warning("Call log not found for SID %s", call_sid)
            return None

        if call_log.status in _FINAL_CALL_STATUSES or call_log.ended_at is not None:
            if recording_url and not call_log.recording_url:
                call_log.recording_url = recording_url
                await self.db.commit()
            logger.info("Duplicate call status callback ignored (SID %s)", call_sid)
            return call_log

        # Update call log
        call_log.ended_at = datetime.now(timezone.utc)
        call_log.duration_seconds = duration
        if recording_url:
            call_log.recording_url = recording_url

        # Map platform status to our enum
        if status in ("completed",) and duration > 0:
            call_log.status = CallStatus.ANSWERED
            await self.tracker.track(
                doctor_id=call_log.doctor_id,
                patient_phone=call_log.caller_phone,
                stage=ConversionStage.CALL_CONNECTED,
                source_channel="call",
                call_log_id=call_log.id,
                extra_data={"duration": duration},
            )
        elif status in ("no-answer", "canceled"):
            call_log.status = CallStatus.MISSED
            call_log.direction = CallDirection.MISSED
            await self._handle_missed_call(call_log)
        elif status == "busy":
            call_log.status = CallStatus.BUSY
            await self._handle_missed_call(call_log)
        elif status == "failed":
            call_log.status = CallStatus.FAILED
        else:
            call_log.status = CallStatus.MISSED
            await self._handle_missed_call(call_log)

        await self.db.commit()
        return call_log

    async def _handle_missed_call(self, call_log: CallLog) -> None:
        """Handle a missed call by sending an immediate WhatsApp message.

        This is the KEY conversion moment — a missed call is a warm lead
        that's about to go cold. We have ~30 seconds to recover them.
        """
        logger.info(
            "Missed call from %s to doctor %s — considering WhatsApp follow-up",
            mask_phone(call_log.caller_phone), call_log.doctor_id,
        )

        # Track missed call event
        await self.tracker.track(
            doctor_id=call_log.doctor_id,
            patient_phone=call_log.caller_phone,
            stage=ConversionStage.CALL_MISSED,
            source_channel="call",
            call_log_id=call_log.id,
        )

        # Find the doctor for personalization
        result = await self.db.execute(
            select(Doctor).where(Doctor.id == call_log.doctor_id)
        )
        doctor = result.scalar_one_or_none()
        if not doctor:
            return

        # Repeat callers (or repeated callbacks) get one follow-up, not one per call.
        if await self._recent_followup_sent(call_log):
            logger.info("Missed-call follow-up already sent to this caller recently; skipped")
            return
        patient = await find_patient(self.db, doctor.id, call_log.caller_phone)
        if patient is not None and patient.whatsapp_opt_out:
            logger.info("Caller opted out of WhatsApp; missed-call follow-up skipped")
            return
        # Staff are already handling this person: automation must not talk over them.
        escalated = await self.db.scalar(
            select(Conversation.id).where(and_(
                Conversation.doctor_id == doctor.id,
                Conversation.patient_phone == call_log.caller_phone,
                Conversation.status == ConversationStatus.ESCALATED,
            )).limit(1)
        )
        if escalated is not None:
            logger.info("Caller has an escalated conversation; missed-call follow-up skipped")
            return

        clinic_name = doctor.clinic_name or f"Dr. {doctor.full_name}'s clinic"

        # Use clinic knowledge base for personalized missed call message
        try:
            from app.services.clinic_knowledge import get_clinic_knowledge
            clinic = get_clinic_knowledge(clinic_name)
            message = clinic.missed_call_script
        except Exception:
            # Fallback message
            message = (
                f"Namaste! 🙏 Aapne abhi {clinic_name} pe call kiya tha — "
                f"sorry hum pick nahi kar paaye.\n\n"
                f"Main Dr. {doctor.full_name} ki assistant hoon. "
                f"Aapka appointment abhi book kar sakti hoon!\n\n"
                f"Aapko kaunsi treatment chahiye? Ya batayein kab aana hai — "
                f"main available slots check kar leti hoon. 😊\n\n"
                f"📍 {doctor.clinic_address or ''}\n"
                f"📞 {doctor.phone}"
            )

        result = await whatsapp_service.send_message(
            to=call_log.caller_phone,
            message=message,
            delivery=DeliveryContext(db=self.db, doctor_id=doctor.id, purpose="missed_call_followup"),
        )

        # outcome_unknown: Meta may have accepted it, so treat as sent (never resend).
        if result.get("messages") or result.get("category") == "outcome_unknown":
            call_log.whatsapp_followup_sent = True
            call_log.status = CallStatus.WHATSAPP_TRIGGERED

            # Create a conversation so the AI receptionist picks it up
            conversation = Conversation(
                doctor_id=doctor.id,
                patient_phone=call_log.caller_phone,
                status=ConversationStatus.ACTIVE,
                source="missed_call",
                messages=[{
                    "role": "assistant",
                    "content": message,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }],
            )
            self.db.add(conversation)
            await self.db.flush()

            call_log.conversation_id = conversation.id

            # Track WhatsApp triggered
            await self.tracker.track(
                doctor_id=doctor.id,
                patient_phone=call_log.caller_phone,
                stage=ConversionStage.WHATSAPP_STARTED,
                source_channel="missed_call",
                call_log_id=call_log.id,
                conversation_id=conversation.id,
            )

            logger.info("WhatsApp follow-up sent for missed call")
        else:
            logger.error("Failed to send WhatsApp follow-up: %s", result.get("category"))

    async def _recent_followup_sent(self, call_log: CallLog) -> bool:
        """Was this caller already sent a missed-call WhatsApp recently?"""
        digits = "".join(ch for ch in (call_log.caller_phone or "") if ch.isdigit())[-10:]
        if not digits:
            return False
        since = datetime.now(timezone.utc) - MISSED_CALL_FOLLOWUP_WINDOW
        row = await self.db.scalar(
            select(CallLog.id).where(and_(
                CallLog.doctor_id == call_log.doctor_id,
                CallLog.id != call_log.id,
                CallLog.whatsapp_followup_sent.is_(True),
                CallLog.created_at >= since,
                CallLog.caller_phone.contains(digits),
            )).limit(1)
        )
        return row is not None

    async def _find_doctor_by_phone(
        self, clinic_phone: str, doctor_id: UUID | None = None
    ) -> Doctor | None:
        """Find doctor by their registered phone/WhatsApp number or by ID."""
        if doctor_id:
            result = await self.db.execute(select(Doctor).where(Doctor.id == doctor_id))
            return result.scalar_one_or_none()

        # Try matching by phone number (strip formatting). An ambiguous or
        # empty number routes nowhere rather than to an arbitrary clinic.
        clean = "".join(ch for ch in (clinic_phone or "") if ch.isdigit())
        if len(clean) < 10:
            return None
        for column in (Doctor.twilio_phone_number, Doctor.whatsapp_number, Doctor.phone):
            matches = (await self.db.scalars(select(Doctor).where(column.contains(clean[-10:])).limit(2))).all()
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                logger.error("Clinic number is shared by several clinics; call not routed")
                return None
        return None


class TwilioVoiceHandler:
    """Generate Twilio TwiML for call routing.

    The call flow:
    1. Patient calls the Twilio virtual number
    2. Twilio asks our webhook for instructions (TwiML)
    3. We tell Twilio to dial the doctor's real phone
    4. If doctor doesn't answer in 20 seconds → play a message + hang up
    5. Status callback fires → we detect missed call → WhatsApp follow-up
    """

    @staticmethod
    def generate_call_twiml(doctor: Doctor) -> str:
        """Generate TwiML to forward the call to the doctor.

        Returns XML string for Twilio to execute.
        """
        from xml.sax.saxutils import escape as xml_escape
        doctor_phone = doctor.whatsapp_number or doctor.phone
        clinic_name = xml_escape(doctor.clinic_name or f"Dr. {doctor.full_name}'s clinic")
        callback_url = f"{settings.GOOGLE_REDIRECT_URI.rsplit('/', 3)[0]}/api/v1/calls/status"

        return f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Dial timeout="20" action="{xml_escape(callback_url)}" method="POST"
          record="record-from-answer-dual" recordingStatusCallback="{xml_escape(callback_url)}/recording">
        <Number>{xml_escape(doctor_phone or '')}</Number>
    </Dial>
    <Say voice="Polly.Aditi" language="hi-IN">
        {clinic_name} mein call karne ke liye dhanyavaad.
        Abhi doctor busy hain. Hum aapko WhatsApp pe message karenge
        appointment book karne ke liye. Dhanyavaad!
    </Say>
</Response>"""

    @staticmethod
    def generate_missed_call_twiml(clinic_name: str) -> str:
        """TwiML response when call goes to voicemail/missed."""
        from xml.sax.saxutils import escape as xml_escape
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say voice="Polly.Aditi" language="hi-IN">
        {xml_escape(clinic_name)} mein call karne ke liye dhanyavaad.
        Hum aapko WhatsApp pe message karenge appointment book karne ke liye.
        Dhanyavaad!
    </Say>
</Response>"""


class ExotelVoiceHandler:
    """Handle Exotel call routing via their passthru applet API.

    Exotel uses a different model than Twilio:
    - Calls come in to the ExoPhone (virtual number)
    - Exotel hits your webhook (passthru applet) for routing instructions
    - You return JSON (not XML) telling Exotel what to do
    - Status callbacks come as POST with Exotel-specific parameters

    Exotel webhook parameters (incoming):
        CallSid, From, To, CurrentTime, DialWhomNumber, CallType, Direction

    Status callback parameters:
        CallSid, Status (completed/busy/no-answer/failed), RecordingUrl,
        StartTime, EndTime, Duration, Direction, From, To
    """

    @staticmethod
    def generate_connect_response(doctor: Doctor) -> dict:
        """Generate Exotel passthru response to connect call to doctor.

        Returns a dict that Exotel's passthru applet understands.
        The call is forwarded to the doctor's real phone with recording enabled.
        Uses clinic knowledge base for professional IVR greeting.
        """
        doctor_phone = doctor.whatsapp_number or doctor.phone
        # Exotel expects 10-digit Indian number or full international format
        clean_phone = doctor_phone.replace("+", "").replace(" ", "").replace("-", "")
        if len(clean_phone) == 10:
            clean_phone = "0" + clean_phone  # Add STD prefix for Exotel

        # Use knowledge base for professional greeting
        clinic_name = doctor.clinic_name or "the clinic"
        try:
            from app.services.clinic_knowledge import get_clinic_knowledge, get_exotel_ivr_greeting
            clinic = get_clinic_knowledge(clinic_name)
            greeting = get_exotel_ivr_greeting(clinic)
            timeout_msg = get_exotel_after_hours_greeting(clinic) if not greeting else (
                f"{clinic.clinic_name} mein call karne ke liye dhanyavaad. "
                f"Hum aapko WhatsApp pe Riya se connect karenge, "
                f"woh aapki appointment book kar degi."
            )
        except Exception:
            greeting = f"Namaste! {clinic_name} mein aapka swagat hai. Please hold karein, aapki call connect ho rahi hai."
            timeout_msg = (
                f"{clinic_name} mein call karne ke liye dhanyavaad. "
                f"Hum aapko WhatsApp pe message karenge "
                f"appointment book karne ke liye."
            )

        return {
            "connect": {
                "phone_number": clean_phone,
                "timeout": 20,
                "record": True,
                "recording_channels": "dual",
            },
            "on_timeout": {
                "action": "hangup",
                "play": timeout_msg,
            },
        }

    @staticmethod
    def generate_greeting_response(clinic_name: str) -> dict:
        """Response when no doctor is found — play greeting and hang up."""
        try:
            from app.services.clinic_knowledge import get_clinic_knowledge, get_exotel_after_hours_greeting
            clinic = get_clinic_knowledge(clinic_name)
            message = get_exotel_after_hours_greeting(clinic)
        except Exception:
            message = (
                f"{clinic_name} mein call karne ke liye dhanyavaad. "
                f"Hum aapko WhatsApp pe message karenge "
                f"appointment book karne ke liye. Dhanyavaad!"
            )
        return {
            "play": message,
            "action": "hangup",
        }

    @staticmethod
    def parse_incoming_webhook(form_data: dict) -> dict:
        """Parse Exotel incoming call webhook parameters to a standard format."""
        return {
            "call_sid": form_data.get("CallSid", ""),
            "caller": form_data.get("From", ""),
            "called": form_data.get("To", form_data.get("DialWhomNumber", "")),
            "direction": form_data.get("Direction", "incoming"),
            "call_type": form_data.get("CallType", ""),
        }

    @staticmethod
    def parse_status_webhook(form_data: dict) -> dict:
        """Parse Exotel status callback parameters to a standard format."""
        status_map = {
            "completed": "completed",
            "busy": "busy",
            "no-answer": "no-answer",
            "failed": "failed",
            "canceled": "canceled",
        }
        raw_status = form_data.get("Status", form_data.get("DialCallStatus", "")).lower()

        return {
            "call_sid": form_data.get("CallSid", ""),
            "status": status_map.get(raw_status, raw_status),
            "duration": int(form_data.get("Duration", form_data.get("DialCallDuration", "0"))),
            "recording_url": form_data.get("RecordingUrl", form_data.get("RecordingURL", None)),
        }
