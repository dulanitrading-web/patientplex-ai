"""Revenue Agents — automated patient recovery and engagement.

These agents run as background cron jobs (see ``/api/v1/cron/*``) and:
1. Fill empty next-day slots by messaging leads who never booked
2. Win back patients overdue for recurring care
3. Request feedback after completed (attended) appointments
4. Send the doctor a daily digest

Safety rules for every patient-facing send:
- Patients who replied STOP (``Patient.whatsapp_opt_out``) are never messaged
- Quiet hours (9 PM - 8 AM clinic time) are respected
- A per-clinic daily cap applies across the outreach agents
- ``Patient.last_outreach_at`` / ``DeliveryContext(dedupe=True)`` stop the
  same person being messaged again on the next run
- Every send is recorded in ``message_deliveries``
- Logs carry ids and counts only — no names, phones or message text
"""

import logging
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.call_log import CallLog, CallStatus
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.services.patient_records import find_patient
from app.services.reminder_service import clinic_tz
from app.services.whatsapp import DeliveryContext, whatsapp_service

logger = logging.getLogger(__name__)

# Quiet hours: no sends between 9 PM and 8 AM clinic time
QUIET_START = time(21, 0)  # 9 PM
QUIET_END = time(8, 0)     # 8 AM

# Daily outreach cap per clinic (slot filler + win-back combined)
DAILY_SEND_CAP = 50
# Minimum gap between two automated outreach messages to the same patient
SLOT_FILLER_COOLDOWN = timedelta(days=7)
WIN_BACK_COOLDOWN = timedelta(days=30)

OPT_OUT_FOOTER = "\n\nReply STOP to stop these messages."

# A provider timeout may still have delivered the message: never resend.
_COUNTS_AS_SENT = ("outcome_unknown",)

_ACTIVE_BOOKING = (AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED)


def _now_local() -> datetime:
    return datetime.now(clinic_tz())


def _is_quiet_hours() -> bool:
    """Check if current clinic time is in quiet hours (9 PM - 8 AM)."""
    now_local = _now_local().time()
    return now_local >= QUIET_START or now_local < QUIET_END


def _today_start_utc() -> datetime:
    local_midnight = datetime.combine(_now_local().date(), time.min, tzinfo=clinic_tz())
    return local_midnight.astimezone(timezone.utc)


def _attempted(result: dict) -> bool:
    """True when the patient may have received the message."""
    return bool(result.get("messages")) or result.get("category") in _COUNTS_AS_SENT


def _last10(phone: str | None) -> str:
    return "".join(ch for ch in (phone or "") if ch.isdigit())[-10:]


class _OutreachAgent:
    """Shared eligibility, cap and send logic for patient outreach."""

    purpose = "outreach"
    cooldown = timedelta(days=7)

    def __init__(self, db: AsyncSession):
        self.db = db

    def _eligible(self, doctor_id, now: datetime):
        """Base patient filter: this clinic, consented, not recently messaged."""
        return and_(
            Patient.doctor_id == doctor_id,
            Patient.phone.isnot(None),
            Patient.whatsapp_opt_out.is_(False),
            or_(Patient.last_outreach_at.is_(None), Patient.last_outreach_at < now - self.cooldown),
        )

    async def _remaining_cap(self, doctor_id) -> int:
        sent_today = await self.db.scalar(
            select(func.count()).select_from(Patient).where(and_(
                Patient.doctor_id == doctor_id,
                Patient.last_outreach_at >= _today_start_utc(),
            ))
        ) or 0
        return max(DAILY_SEND_CAP - sent_today, 0)

    async def _booked_numbers(self, doctor_id, since: date | None = None) -> set[str]:
        """Last-10 digits of everyone with an active booking (never pitch them)."""
        query = select(Appointment.patient_phone).where(and_(
            Appointment.doctor_id == doctor_id,
            Appointment.status.in_(_ACTIVE_BOOKING),
            Appointment.appointment_date >= (since or _now_local().date()),
        ))
        return {_last10(p) for p in (await self.db.scalars(query))}

    async def _send(self, doctor: Doctor, patient: Patient, message: str) -> bool:
        result = await whatsapp_service.send_message(
            to=patient.phone,
            message=message + OPT_OUT_FOOTER,
            delivery=DeliveryContext(db=self.db, doctor_id=doctor.id, purpose=self.purpose),
        )
        if _attempted(result):
            patient.last_outreach_at = datetime.now(timezone.utc)
            # Persist per send so a crash later in the run cannot cause a resend.
            await self.db.commit()
            return True
        return False


class SlotFillerAgent(_OutreachAgent):
    """Fills empty next-day appointment slots by messaging hot leads.

    Finds patients who inquired but never visited and have nothing booked,
    and offers them tomorrow's empty slots.
    """

    purpose = "slot_filler"
    cooldown = SLOT_FILLER_COOLDOWN
    PER_DOCTOR_LIMIT = 5

    async def run(self) -> dict:
        """Run the slot filler for all active doctors."""
        if _is_quiet_hours():
            return {"skipped": "quiet_hours"}

        results = []
        doctor_ids = (await self.db.scalars(select(Doctor.id).where(Doctor.is_active == True))).all()  # noqa: E712
        for doctor_id in doctor_ids:
            # Re-fetch per clinic: a rollback after one clinic expires loaded objects.
            doctor = await self.db.get(Doctor, doctor_id)
            try:
                results.append(await self._fill_slots_for_doctor(doctor))
            except Exception as exc:  # one clinic's failure must not stop the run
                await self.db.rollback()
                logger.error("Slot-filler failed for doctor %s: %s", doctor_id, type(exc).__name__)
                results.append({"doctor_id": str(doctor_id), "status": "error"})

        return {"doctors_processed": len(results), "results": results}

    async def _fill_slots_for_doctor(self, doctor: Doctor) -> dict:
        """Find tomorrow's empty slots and message hot leads."""
        tomorrow = _now_local().date() + timedelta(days=1)

        booked = await self.db.execute(
            select(Appointment.appointment_time).where(
                and_(
                    Appointment.doctor_id == doctor.id,
                    Appointment.appointment_date == tomorrow,
                    Appointment.status.in_(_ACTIVE_BOOKING),
                )
            )
        )
        booked_times = {row[0] for row in booked.all()}

        open_time = time(9, 0)
        close_time = time(20, 0)
        slot_duration = settings.SLOT_DURATION_MINUTES
        all_slots = []
        current = datetime.combine(tomorrow, open_time)
        end = datetime.combine(tomorrow, close_time)
        while current < end:
            if current.time() not in booked_times:
                all_slots.append(current.strftime("%I:%M %p"))
            current += timedelta(minutes=slot_duration)

        if not all_slots:
            return {"doctor_id": str(doctor.id), "status": "fully_booked"}

        budget = min(self.PER_DOCTOR_LIMIT, await self._remaining_cap(doctor.id))
        if budget == 0:
            return {"doctor_id": str(doctor.id), "status": "daily_cap_reached"}

        now = datetime.now(timezone.utc)
        candidates = (await self.db.scalars(
            select(Patient).where(and_(
                self._eligible(doctor.id, now),
                Patient.total_visits == 0,
            )).order_by(Patient.created_at.desc()).limit(budget * 4)
        )).all()
        # Anyone who already booked (even if not yet visited) is not a lead.
        booked_numbers = await self._booked_numbers(doctor.id, since=date.min)
        leads = [p for p in candidates if _last10(p.phone) not in booked_numbers][:budget]

        clinic_name = doctor.clinic_name or f"Dr. {doctor.full_name}'s clinic"
        slots_text = ", ".join(all_slots[:3])
        sent_count = 0
        for lead in leads:
            message = (
                f"Namaste {lead.name} ji! 🙏\n\n"
                f"{clinic_name} mein kal kuch slots available hain:\n"
                f"🕐 {slots_text}\n\n"
                f"Kya aap appointment book karna chahenge?\n"
                f"Reply '1' for first slot, '2' for second, ya apna preferred time batayein."
            )
            if await self._send(doctor, lead, message):
                sent_count += 1

        logger.info("Slot-filler: doctor=%s sent=%d", doctor.id, sent_count)
        return {
            "doctor_id": str(doctor.id),
            "empty_slots": len(all_slots),
            "leads_messaged": sent_count,
        }


class WinBackAgent(_OutreachAgent):
    """Wins back patients overdue for recurring treatments."""

    purpose = "win_back"
    cooldown = WIN_BACK_COOLDOWN
    PER_DOCTOR_LIMIT = 5

    # Default intervals for recurring treatments (days)
    TREATMENT_INTERVALS = {
        "cleaning": 180,      # 6 months
        "safai": 180,
        "check-up": 365,      # 1 year
        "checkup": 365,
        "follow-up": 30,      # 1 month
        "follow up": 30,
        "braces": 30,         # Monthly adjustments
    }

    async def run(self) -> dict:
        """Run win-back agent for all active doctors."""
        if _is_quiet_hours():
            return {"skipped": "quiet_hours"}

        results = []
        doctor_ids = (await self.db.scalars(select(Doctor.id).where(Doctor.is_active == True))).all()  # noqa: E712
        for doctor_id in doctor_ids:
            # Re-fetch per clinic: a rollback after one clinic expires loaded objects.
            doctor = await self.db.get(Doctor, doctor_id)
            try:
                results.append(await self._winback_for_doctor(doctor))
            except Exception as exc:
                await self.db.rollback()
                logger.error("Win-back failed for doctor %s: %s", doctor_id, type(exc).__name__)
                results.append({"doctor_id": str(doctor_id), "status": "error"})

        return {"doctors_processed": len(results), "results": results}

    async def _winback_for_doctor(self, doctor: Doctor) -> dict:
        """Find overdue patients and send friendly rebooking messages."""
        now = datetime.now(timezone.utc)
        cutoff_date = now - timedelta(days=150)  # 5 months ago

        budget = min(self.PER_DOCTOR_LIMIT, await self._remaining_cap(doctor.id))
        if budget == 0:
            return {"doctor_id": str(doctor.id), "status": "daily_cap_reached"}

        overdue = (await self.db.scalars(
            select(Patient).where(and_(
                self._eligible(doctor.id, now),
                Patient.total_visits > 0,
                Patient.last_visit_date.isnot(None),
                Patient.last_visit_date < cutoff_date,
            )).order_by(Patient.last_visit_date.asc()).limit(budget * 4)
        )).all()
        upcoming = await self._booked_numbers(doctor.id)
        patients = [p for p in overdue if _last10(p.phone) not in upcoming][:budget]

        sent_count = 0
        clinic_name = doctor.clinic_name or f"Dr. {doctor.full_name}'s clinic"
        for patient in patients:
            last_visit = patient.last_visit_date
            if last_visit.tzinfo is None:
                last_visit = last_visit.replace(tzinfo=timezone.utc)
            months_ago = (now - last_visit).days // 30
            message = (
                f"Namaste {patient.name} ji! 🙏\n\n"
                f"Aapki last visit {clinic_name} mein {months_ago} mahine pehle thi. "
                f"Dr. {doctor.full_name} recommend karte hain regular check-up har 6 mahine mein.\n\n"
                f"Kya main aapka next appointment book kar doon? 😊\n"
                f"Reply 'BOOK' ya apna preferred time batayein."
            )
            if await self._send(doctor, patient, message):
                sent_count += 1

        logger.info("Win-back: doctor=%s sent=%d", doctor.id, sent_count)
        return {
            "doctor_id": str(doctor.id),
            "overdue_patients": len(patients),
            "messages_sent": sent_count,
        }


class ReviewAgent:
    """Requests feedback after attended appointments.

    Sends once per appointment, 2-4 hours after the visit was checked in.
    Uses the same delivery purpose as the dashboard's "request feedback"
    button, so a visit is never asked twice.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def run(self) -> dict:
        """Find recently attended appointments and request feedback."""
        if _is_quiet_hours():
            return {"skipped": "quiet_hours"}

        now = datetime.now(timezone.utc)
        since = now - timedelta(hours=4)
        two_hours_ago = now - timedelta(hours=2)

        completed = await self.db.execute(
            select(Appointment).where(
                and_(
                    Appointment.status == AppointmentStatus.ATTENDED,
                    Appointment.updated_at >= since,
                    Appointment.updated_at <= two_hours_ago,
                )
            ).limit(50)
        )
        appointment_ids = [a.id for a in completed.scalars().all()]

        sent_count = skipped_opt_out = 0
        for appointment_id in appointment_ids:
            # Re-fetch: a rollback for an earlier appointment expires loaded rows.
            appt = await self.db.get(Appointment, appointment_id)
            if appt is None or not appt.patient_phone:
                continue
            doctor = await self.db.get(Doctor, appt.doctor_id)
            if doctor is None:
                continue

            patient = await find_patient(self.db, appt.doctor_id, appt.patient_phone)
            if patient is not None and patient.whatsapp_opt_out:
                skipped_opt_out += 1
                continue

            try:
                result = await whatsapp_service.send_feedback_request(
                    to=appt.patient_phone,
                    doctor_name=doctor.full_name,
                    treatment=appt.treatment_done or appt.treatment,
                    clinic_name=doctor.clinic_name or "our clinic",
                    delivery=DeliveryContext(
                        db=self.db, doctor_id=doctor.id, purpose="feedback",
                        appointment_id=appt.id, dedupe=True,
                    ),
                )
                await self.db.commit()
            except Exception as exc:
                await self.db.rollback()
                logger.error("Review request failed for appointment %s: %s", appointment_id, type(exc).__name__)
                continue
            if result.get("messages") and not result.get("deduplicated"):
                sent_count += 1

        logger.info("Review requests: processed=%d sent=%d opted_out=%d",
                    len(appointment_ids), sent_count, skipped_opt_out)
        return {
            "appointments_processed": len(appointment_ids),
            "review_requests_sent": sent_count,
            "skipped_opt_out": skipped_opt_out,
        }


class DoctorDigestAgent:
    """Sends the daily business digest to the doctor (once per day).

    Covers: calls received/missed/recovered, bookings, visits completed,
    recorded revenue.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def run(self) -> dict:
        """Generate and send digest to all active doctors."""
        results = []
        doctor_ids = (await self.db.scalars(select(Doctor.id).where(Doctor.is_active == True))).all()  # noqa: E712
        for doctor_id in doctor_ids:
            # Re-fetch per clinic: a rollback after one clinic expires loaded objects.
            doctor = await self.db.get(Doctor, doctor_id)
            try:
                results.append(await self._send_digest(doctor))
            except Exception as exc:
                await self.db.rollback()
                logger.error("Doctor digest failed for doctor %s: %s", doctor_id, type(exc).__name__)
                results.append({"doctor_id": str(doctor_id), "status": "error"})

        return {"digests_sent": sum(1 for r in results if r.get("status") == "sent"), "results": results}

    async def _already_sent_today(self, doctor: Doctor) -> bool:
        from app.models.message_delivery import MessageDelivery, SUCCESSFUL_STATUSES

        row = await self.db.scalar(
            select(MessageDelivery.id).where(and_(
                MessageDelivery.doctor_id == doctor.id,
                MessageDelivery.purpose == "doctor_digest",
                MessageDelivery.created_at >= _today_start_utc(),
                or_(MessageDelivery.status.in_(SUCCESSFUL_STATUSES), MessageDelivery.status == "unknown"),
            )).limit(1)
        )
        return row is not None

    async def _send_digest(self, doctor: Doctor) -> dict:
        """Generate and send the daily digest for one doctor."""
        tz = clinic_tz()
        today = _now_local().date()
        yesterday = today - timedelta(days=1)
        start = datetime.combine(yesterday, time.min, tzinfo=tz).astimezone(timezone.utc)
        end = datetime.combine(today, time.min, tzinfo=tz).astimezone(timezone.utc)

        doctor_phone = doctor.whatsapp_number or doctor.phone
        if not doctor_phone:
            return {"doctor_id": str(doctor.id), "status": "no_phone"}
        if await self._already_sent_today(doctor):
            return {"doctor_id": str(doctor.id), "status": "already_sent"}

        def _calls(*extra):
            return select(func.count()).select_from(CallLog).where(and_(
                CallLog.doctor_id == doctor.id, CallLog.created_at >= start, CallLog.created_at < end, *extra,
            ))

        total_calls = await self.db.scalar(_calls()) or 0
        missed_calls = await self.db.scalar(_calls(CallLog.status.in_([CallStatus.MISSED, CallStatus.BUSY]))) or 0
        recovered = await self.db.scalar(_calls(CallLog.whatsapp_followup_sent == True)) or 0  # noqa: E712

        booked = await self.db.scalar(
            select(func.count()).select_from(Appointment).where(and_(
                Appointment.doctor_id == doctor.id,
                Appointment.created_at >= start,
                Appointment.created_at < end,
            ))
        ) or 0
        completed = await self.db.scalar(
            select(func.count()).select_from(Appointment).where(and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == yesterday,
                Appointment.status == AppointmentStatus.ATTENDED,
            ))
        ) or 0
        revenue = await self.db.scalar(
            select(func.coalesce(func.sum(Appointment.revenue_amount), 0)).where(and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == yesterday,
                Appointment.status == AppointmentStatus.ATTENDED,
            ))
        ) or 0

        clinic_name = doctor.clinic_name or "Your clinic"
        message = (
            f"🌅 *{clinic_name} — Daily Digest*\n"
            f"📅 {yesterday.strftime('%d %b %Y')}\n\n"
            f"📞 Calls: {total_calls} total"
        )
        if missed_calls > 0:
            message += f" | {missed_calls} missed"
        if recovered > 0:
            message += f" | {recovered} recovered via WhatsApp ✅"
        message += f"\n📋 Appointments: {booked} booked | {completed} completed"
        if revenue > 0:
            message += f"\n💰 Recorded revenue: ₹{revenue:,.0f}"
        message += "\n\nAaj ka din accha ho! 🙏"

        result = await whatsapp_service.send_message(
            to=doctor_phone, message=message,
            delivery=DeliveryContext(db=self.db, doctor_id=doctor.id, purpose="doctor_digest"),
        )
        await self.db.commit()
        status = "sent" if result.get("messages") else "failed"
        logger.info(
            "Doctor digest %s for doctor %s: calls=%d, missed=%d, recovered=%d, booked=%d",
            status, doctor.id, total_calls, missed_calls, recovered, booked,
        )
        return {
            "doctor_id": str(doctor.id),
            "status": status,
            "total_calls": total_calls,
            "missed_calls": missed_calls,
            "recovered": recovered,
            "booked": booked,
            "completed": completed,
            "recorded_revenue": float(revenue),
        }
