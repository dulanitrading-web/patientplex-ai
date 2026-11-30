"""Automated appointment reminder service.

Checks for upcoming appointments and sends WhatsApp reminders at 24h and 2h.
Also marks no-shows for appointments past their time.
"""

import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, cast, select, update, Date, Time
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.core.config import settings
from app.services.whatsapp import DeliveryContext, whatsapp_service

logger = logging.getLogger(__name__)


def clinic_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.CLINIC_TIMEZONE or "Asia/Kolkata")
    except Exception:
        logger.error("Invalid CLINIC_TIMEZONE; falling back to Asia/Kolkata")
        return ZoneInfo("Asia/Kolkata")


def appointment_datetime(appt_date: date, appt_time: time) -> datetime:
    """Appointment dates and times are clinic wall-clock values."""
    return datetime.combine(appt_date, appt_time, tzinfo=clinic_tz())


class ReminderService:
    """Handles automated appointment reminders and no-show marking."""

    async def check_and_send_reminders(self, db: AsyncSession) -> dict:
        """Check all upcoming appointments and send due reminders.

        Returns a summary of reminders sent.
        """
        now = datetime.now(timezone.utc)
        summary = {"24h_sent": 0, "2h_sent": 0, "errors": 0}

        # 24-hour reminders: appointments between 23-25 hours from now
        window_24h_start = now + timedelta(hours=23)
        window_24h_end = now + timedelta(hours=25)
        await self._send_reminders_in_window(
            db, window_24h_start, window_24h_end,
            reminder_type="24h", summary=summary,
        )

        # 2-hour reminders: appointments between 1.5-2.5 hours from now
        window_2h_start = now + timedelta(hours=1, minutes=30)
        window_2h_end = now + timedelta(hours=2, minutes=30)
        await self._send_reminders_in_window(
            db, window_2h_start, window_2h_end,
            reminder_type="2h", summary=summary,
        )

        await db.commit()
        logger.info("Reminder check complete: %s", summary)
        return summary

    async def _send_reminders_in_window(
        self,
        db: AsyncSession,
        window_start: datetime,
        window_end: datetime,
        reminder_type: str,
        summary: dict,
    ) -> None:
        """Send reminders for appointments within a time window."""
        is_24h = reminder_type == "24h"
        sent_field = "reminder_24h_sent" if is_24h else "reminder_2h_sent"

        # Query appointments in window that haven't been reminded yet,
        # filtering by date and time range in SQL to avoid loading all rows.
        result = await db.execute(
            select(Appointment, Doctor)
            .join(Doctor, Appointment.doctor_id == Doctor.id)
            .where(
                and_(
                    Appointment.status.in_([
                        AppointmentStatus.CONFIRMED,
                        AppointmentStatus.REMINDED,
                    ]),
                    getattr(Appointment, sent_field) == False,
                    # Filter by date range in SQL (appointments on the window days)
                    Appointment.appointment_date >= window_start.astimezone(clinic_tz()).date(),
                    Appointment.appointment_date <= window_end.astimezone(clinic_tz()).date(),
                )
            )
        )
        rows = result.all()

        for appointment, doctor in rows:
            # Final precise check combining date+time (SQL lacks a portable
            # date+time concat across all dialects, so this is kept in Python
            # but now operates on a small, pre-filtered result set).
            appt_dt = appointment_datetime(appointment.appointment_date, appointment.appointment_time)
            if not (window_start <= appt_dt <= window_end):
                continue

            hours_until = 24 if is_24h else 2
            try:
                result = await whatsapp_service.send_reminder(
                    to=appointment.patient_phone,
                    doctor_name=doctor.full_name,
                    treatment=appointment.treatment,
                    time_str=appointment.appointment_time.strftime("%I:%M %p"),
                    date_str=appointment.appointment_date.strftime("%d %b %Y"),
                    hours_until=hours_until,
                    delivery=DeliveryContext(
                        db=db, doctor_id=doctor.id, purpose=f"reminder_{reminder_type}",
                        appointment_id=appointment.id, dedupe=True,
                    ),
                )
            except Exception as exc:
                logger.error("Failed to send %s reminder for %s: %s", reminder_type, appointment.id, type(exc).__name__)
                summary["errors"] += 1
                continue

            accepted = bool(result.get("messages")) and not result.get("error")
            if not accepted and result.get("retryable"):
                # Throttled: leave the flag unset so the next run retries.
                summary["errors"] += 1
                continue
            # Mark the reminder as handled either way so a rejected or
            # ambiguous send is not repeated every run. Failures are recorded
            # in message_deliveries for the receptionist to follow up.
            setattr(appointment, sent_field, True)
            if accepted:
                appointment.status = AppointmentStatus.REMINDED
                summary[f"{reminder_type}_sent"] += 1
                logger.info("Sent %s reminder for appointment %s", reminder_type, appointment.id)
            else:
                summary["errors"] += 1
                logger.warning("%s reminder not delivered for appointment %s: %s",
                               reminder_type, appointment.id, result.get("category"))

    async def mark_no_shows(self, db: AsyncSession) -> int:
        """Mark appointments as NO_SHOW if their time has passed (1h grace period).

        Returns the count of newly marked no-shows.
        """
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=1)

        result = await db.execute(
            select(Appointment).where(
                and_(
                    Appointment.status.in_([
                        AppointmentStatus.CONFIRMED,
                        AppointmentStatus.REMINDED,
                    ]),
                    # Only look at appointments on or before the cutoff date
                    Appointment.appointment_date <= cutoff.astimezone(clinic_tz()).date(),
                )
            )
        )
        appointments = result.scalars().all()
        count = 0

        for appt in appointments:
            appt_dt = appointment_datetime(appt.appointment_date, appt.appointment_time)
            if appt_dt < cutoff:
                old_status = appt.status
                appt.status = AppointmentStatus.NO_SHOW
                count += 1
                try:
                    from app.services.patient_records import apply_outcome_to_patient

                    async with db.begin_nested():
                        await apply_outcome_to_patient(db, appt, old_status, appt.revenue_amount)
                except Exception as exc:
                    logger.warning("No-show patient history update failed: %s", type(exc).__name__)

        if count:
            await db.commit()
            logger.info("Marked %d appointments as NO_SHOW", count)

        return count


reminder_service = ReminderService()
