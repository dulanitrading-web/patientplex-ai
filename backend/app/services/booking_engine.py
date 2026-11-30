"""Complete booking engine — the central orchestrator for appointment booking.

Handles the full loop:
1. Patient requests a time (or asks "when is doctor free?")
2. Engine checks Google Calendar for doctor's availability
3. Finds matching slots between patient preference and doctor calendar
4. Books the slot on Google Calendar
5. Sends WhatsApp confirmation to patient (with maps link)
6. Sends WhatsApp notification to doctor (with patient details)
7. Records conversion event at every step
8. Sets up 24h and 2h reminders

This service is called by the AI receptionist (WhatsApp) and by the
missed call handler. It can also be called directly from the API
for manual bookings from the dashboard.
"""

import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import quote_plus

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.conversation import Appointment, AppointmentStatus, Conversation, ConversationStatus
from app.models.call_log import ConversionStage
from app.models.doctor import Doctor
from app.services.conversion_tracker import ConversionTracker
from app.services.doctor_notifier import DoctorNotifier
from app.services.google_calendar import GoogleCalendarService
from app.services.whatsapp import DeliveryContext, whatsapp_service

logger = logging.getLogger(__name__)


class BookingEngine:
    """Orchestrates the complete appointment booking flow."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.calendar = GoogleCalendarService()
        self.notifier = DoctorNotifier()
        self.tracker = ConversionTracker(db)

    async def check_availability(
        self,
        doctor: Doctor,
        requested_date: str,
        preferred_time: str | None = None,
    ) -> dict:
        """Check doctor's calendar availability for a given date.

        Args:
            doctor: The doctor to check
            requested_date: Date in YYYY-MM-DD format
            preferred_time: Optional preferred time like "morning", "afternoon",
                           "evening", or "HH:MM"

        Returns:
            Dict with available slots, filtered by preference if given
        """
        try:
            if doctor.google_calendar_connected:
                all_slots = await self.calendar.get_available_slots(
                    str(doctor.id), requested_date, self.db
                )
            else:
                all_slots = self._generate_default_slots(requested_date)
        except Exception as exc:
            logger.warning("Calendar availability check failed (%s)", type(exc).__name__)
            all_slots = []

        # Filter by preference if given
        if preferred_time and all_slots:
            all_slots = self._filter_by_preference(all_slots, preferred_time)

        return {
            "date": requested_date,
            "available": len(all_slots) > 0,
            "slots": all_slots,
            "total_slots": len(all_slots),
            "preferred_time": preferred_time,
        }

    async def book_appointment(
        self,
        doctor: Doctor,
        patient_name: str,
        patient_phone: str,
        treatment: str,
        appointment_date: str,  # YYYY-MM-DD
        appointment_time: str,  # HH:MM
        conversation_id: uuid.UUID | None = None,
        source: str = "whatsapp",
        original_appointment: Appointment | None = None,
    ) -> dict:
        """Book an appointment — the main booking method.

        This does everything:
        1. Creates Google Calendar event
        2. Creates appointment record in DB
        3. Sends WhatsApp confirmation to patient
        4. Sends WhatsApp notification to doctor
        5. Tracks conversion events
        6. Updates conversation status
        """
        # Parse date and time
        try:
            appt_date = date.fromisoformat(appointment_date)
            hour, minute = map(int, appointment_time.split(":"))
            appt_time = time(hour, minute)
            appt_datetime = datetime.combine(appt_date, appt_time, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        except (ValueError, AttributeError) as exc:
            return {"success": False, "error": f"Invalid date/time: {exc}"}

        # Check for duplicate booking (same doctor + patient + date + time within 30 min)
        duplicate_window_start = (appt_datetime - timedelta(minutes=30)).time()
        duplicate_window_end = (appt_datetime + timedelta(minutes=30)).time()
        dup_query = select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.patient_phone == patient_phone,
                Appointment.appointment_date == appt_date,
                Appointment.appointment_time >= duplicate_window_start,
                Appointment.appointment_time <= duplicate_window_end,
                Appointment.status.in_([
                    AppointmentStatus.CONFIRMED,
                    AppointmentStatus.REMINDED,
                ]),
            )
        )
        # During reschedule, exclude the original appointment from duplicate check
        if original_appointment is not None:
            dup_query = dup_query.where(Appointment.id != original_appointment.id)
        dup_result = await self.db.execute(dup_query)
        existing = dup_result.scalar_one_or_none()
        if existing and original_appointment is not None:
            return {"success": False, "error": "Requested slot is unavailable"}
        if existing:
            logger.info(
                "Duplicate booking detected for %s with Dr. %s on %s ~%s, returning existing appointment %s",
                patient_phone, doctor.full_name, appointment_date, appointment_time, existing.id,
            )
            return {
                "success": True,
                "duplicate": True,
                "appointment_id": str(existing.id),
                "patient_name": existing.patient_name,
                "treatment": existing.treatment,
                "date": existing.appointment_date.isoformat(),
                "time": existing.appointment_time.strftime("%H:%M"),
                "doctor": doctor.full_name,
                "clinic": doctor.clinic_name,
                "google_event_id": existing.google_event_id,
                "confirmation_sent": existing.confirmation_sent,
                "doctor_notified": None,
            }

        # Reject cross-clinic or unrelated conversation references before side effects.
        if conversation_id:
            result = await self.db.execute(select(Conversation).where(
                Conversation.id == conversation_id,
                Conversation.doctor_id == doctor.id,
            ))
            if result.scalar_one_or_none() is None:
                return {"success": False, "error": "Conversation not found"}

        availability = await self.check_availability(doctor, appointment_date, appointment_time)
        if not any(self._slot_minutes(slot) == hour * 60 + minute
                   for slot in availability.get("slots", [])):
            return {"success": False, "error": "Requested slot is unavailable"}

        # Check existing local appointments with row-level lock to prevent
        # concurrent double bookings (PostgreSQL FOR UPDATE; harmless no-op on SQLite).
        overlaps = select(Appointment).where(
            Appointment.doctor_id == doctor.id,
            Appointment.appointment_date == appt_date,
            Appointment.status.in_([AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED]),
        )
        if original_appointment is not None:
            overlaps = overlaps.where(Appointment.id != original_appointment.id)
        result = await self.db.execute(overlaps.with_for_update())
        requested_start = hour * 60 + minute
        requested_end = requested_start + settings.SLOT_DURATION_MINUTES
        for booked in result.scalars().all():
            booked_start = booked.appointment_time.hour * 60 + booked.appointment_time.minute
            if requested_start < booked_start + booked.duration_minutes and booked_start < requested_end:
                return {"success": False, "error": "Requested slot is unavailable"}

        # Step 1: Persist the appointment record FIRST (before any external calls).
        # This ensures the local state is durable; calendar sync follows.
        appointment = Appointment(
            doctor_id=doctor.id,
            conversation_id=conversation_id,
            patient_name=patient_name,
            patient_phone=patient_phone,
            treatment=treatment,
            appointment_date=appt_date,
            appointment_time=appt_time,
            duration_minutes=settings.SLOT_DURATION_MINUTES,
            google_event_id=None,  # Filled after calendar sync
            status=AppointmentStatus.CONFIRMED,
            confirmation_sent=False,
        )
        self.db.add(appointment)
        if original_appointment is not None:
            original_appointment.status = AppointmentStatus.RESCHEDULED
        try:
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.error("Failed to save booking transaction")
            return {"success": False, "error": "Could not save appointment"}

        # Step 2: Sync to Google Calendar (non-blocking — appointment exists locally).
        google_event_id = None
        calendar_sync_status = "not_applicable"
        try:
            if doctor.google_calendar_connected:
                cal_result = await self.calendar.book_slot(
                    str(doctor.id), appt_datetime, patient_name, patient_phone, treatment, self.db
                )
                google_event_id = cal_result.get("event_id")
                if google_event_id:
                    appointment.google_event_id = google_event_id
                    calendar_sync_status = "synced"
                else:
                    calendar_sync_status = "failed"
                    logger.warning("Calendar returned no event_id for appointment %s", appointment.id)
        except Exception as exc:
            calendar_sync_status = "failed"
            logger.warning(
                "Calendar sync failed for appointment %s (%s) — appointment saved locally",
                appointment.id, type(exc).__name__,
            )

        # Step 3: Update conversation if linked
        if conversation_id:
            result = await self.db.execute(
                select(Conversation).where(Conversation.id == conversation_id, Conversation.doctor_id == doctor.id)
            )
            conversation = result.scalar_one_or_none()
            if conversation:
                conversation.status = ConversationStatus.BOOKED
                conversation.appointment_datetime = appt_datetime
                conversation.patient_name = patient_name
                conversation.treatment_interest = treatment

        # Step 4: Send patient confirmation via WhatsApp
        clinic_address = f"{doctor.clinic_address or ''}, {doctor.city or ''}"
        maps_link = f"https://www.google.com/maps/search/?api=1&query={quote_plus(clinic_address)}"
        date_display = appt_date.strftime("%A, %d %b %Y")
        time_display = appt_time.strftime("%I:%M %p")

        confirmation_msg = (
            f"✅ *Appointment Confirmed!*\n\n"
            f"👨‍⚕️ *Doctor:* Dr. {doctor.full_name}\n"
            f"🏥 *Clinic:* {doctor.clinic_name or 'Clinic'}\n"
            f"🦷 *Treatment:* {treatment}\n"
            f"📅 *Date:* {date_display}\n"
            f"🕐 *Time:* {time_display}\n"
            f"📍 *Location:* {clinic_address}\n"
            f"🗺️ *Directions:* {maps_link}\n\n"
            f"Please arrive 10 minutes early.\n"
            f"Reply *CANCEL* to cancel or *RESCHEDULE* to change time."
        )
        await self.db.commit()
        confirmation_sent = False
        doctor_notified = False
        delivery = DeliveryContext(
            db=self.db, doctor_id=doctor.id, purpose="confirmation",
            appointment_id=appointment.id, conversation_id=conversation_id, dedupe=True,
        )
        try:
            if settings.WHATSAPP_CONFIRMATION_TEMPLATE and not conversation_id:
                # Website/phone bookings have no open 24h WhatsApp window, so
                # Meta only delivers an approved template.
                response = await whatsapp_service.send_template_message(
                    to=patient_phone, template_name=settings.WHATSAPP_CONFIRMATION_TEMPLATE,
                    params=[f"Dr. {doctor.full_name}", treatment, date_display, time_display],
                    delivery=delivery,
                )
            else:
                response = await whatsapp_service.send_message(
                    to=patient_phone.replace("+", ""), message=confirmation_msg, delivery=delivery,
                )
            confirmation_sent = bool(response.get("messages")) and not response.get("error")
        except Exception:
            logger.warning("Booking confirmation failed")
        appointment.confirmation_sent = confirmation_sent
        try:
            notification = await self.notifier.notify_new_booking(doctor, appointment)
            doctor_notified = notification.get("status") == "sent"
        except Exception:
            logger.warning("Doctor notification failed")

        # Step 6: Track conversion events
        await self.tracker.track(
            doctor_id=doctor.id,
            patient_phone=patient_phone,
            stage=ConversionStage.BOOKING_CONFIRMED,
            source_channel=source,
            appointment_id=appointment.id,
            conversation_id=conversation_id,
            treatment=treatment,
        )
        if confirmation_sent:
            await self.tracker.track(
                doctor_id=doctor.id,
                patient_phone=patient_phone,
                stage=ConversionStage.CONFIRMATION_SENT,
                source_channel=source,
                appointment_id=appointment.id,
            )

        await self.db.commit()

        logger.info("Appointment booked: id=%s doctor=%s", appointment.id, doctor.id)

        return {
            "success": True,
            "appointment_id": str(appointment.id),
            "patient_name": patient_name,
            "treatment": treatment,
            "date": appointment_date,
            "time": appointment_time,
            "doctor": doctor.full_name,
            "clinic": doctor.clinic_name,
            "google_event_id": google_event_id,
            "confirmation_sent": confirmation_sent,
            "doctor_notified": doctor_notified,
        }

    async def cancel_appointment(
        self,
        appointment_id: uuid.UUID,
        doctor: Doctor,
        cancelled_by: str = "patient",  # "patient" or "doctor"
    ) -> dict:
        """Cancel an appointment and notify both parties."""
        result = await self.db.execute(
            select(Appointment).where(
                and_(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
            )
        )
        appointment = result.scalar_one_or_none()
        if not appointment:
            return {"success": False, "error": "Appointment not found"}

        # Guard: cannot cancel already-cancelled, attended, or no-show appointments
        if appointment.status in (AppointmentStatus.CANCELLED, AppointmentStatus.ATTENDED, AppointmentStatus.NO_SHOW):
            return {"success": False, "error": f"Cannot cancel a {appointment.status.value} appointment"}

        appointment.status = AppointmentStatus.CANCELLED

        # Notify the other party (non-blocking — don't fail the cancellation)
        try:
            if cancelled_by == "patient":
                await self.notifier.notify_cancellation(doctor, appointment)
                await whatsapp_service.send_message(
                    to=appointment.patient_phone.replace("+", ""),
                    message=(
                        f"Your appointment with Dr. {doctor.full_name} on "
                        f"{appointment.appointment_date.strftime('%d %b')} at "
                        f"{appointment.appointment_time.strftime('%I:%M %p')} has been cancelled.\n\n"
                        f"Reply *BOOK* to schedule a new appointment."
                    ),
                    delivery=DeliveryContext(
                        db=self.db, doctor_id=doctor.id, purpose="cancellation",
                        appointment_id=appointment.id, dedupe=True,
                    ),
                )
            else:
                await whatsapp_service.send_message(
                    to=appointment.patient_phone.replace("+", ""),
                    message=(
                        f"Unfortunately, Dr. {doctor.full_name} needs to reschedule your "
                        f"appointment on {appointment.appointment_date.strftime('%d %b')}.\n\n"
                        f"Would you like to pick a new time? Reply *YES* and I'll show available slots."
                    ),
                    delivery=DeliveryContext(
                        db=self.db, doctor_id=doctor.id, purpose="cancellation",
                        appointment_id=appointment.id, dedupe=True,
                    ),
                )
        except Exception:
            logger.warning("Cancellation notification failed for appointment %s", appointment_id)

        # Cancel the Google Calendar event
        calendar_sync_status = "not_applicable"
        if appointment.google_event_id and doctor.google_calendar_connected:
            try:
                await self.calendar.delete_event(
                    str(doctor.id), appointment.google_event_id, self.db
                )
                calendar_sync_status = "deleted"
                logger.info(
                    "Deleted calendar event %s for cancelled appointment %s",
                    appointment.google_event_id, appointment_id,
                )
            except Exception as exc:
                calendar_sync_status = "failed"
                logger.warning(
                    "Failed to delete calendar event %s for appointment %s: %s",
                    appointment.google_event_id, appointment_id, type(exc).__name__,
                )

        await self.db.commit()
        return {
            "success": True,
            "appointment_id": str(appointment_id),
            "calendar_sync": calendar_sync_status,
        }

    async def reschedule_appointment(
        self,
        appointment_id: uuid.UUID,
        doctor: Doctor,
        new_date: str,
        new_time: str,
    ) -> dict:
        """Reschedule an appointment to a new date/time.

        Atomic: the original appointment is only marked RESCHEDULED after the
        replacement slot has been successfully reserved. If the new slot is
        unavailable or the booking transaction fails, the original remains active.
        """
        result = await self.db.execute(
            select(Appointment).where(
                and_(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
            ).with_for_update()
        )
        appointment = result.scalar_one_or_none()
        if not appointment:
            return {"success": False, "error": "Appointment not found"}

        if appointment.status not in (AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED):
            return {"success": False, "error": f"Cannot reschedule a {appointment.status.value} appointment"}

        # --- Attempt to book the new slot FIRST (original stays confirmed) ---
        new_booking = await self.book_appointment(
            doctor=doctor,
            patient_name=appointment.patient_name,
            patient_phone=appointment.patient_phone,
            treatment=appointment.treatment,
            appointment_date=new_date,
            appointment_time=new_time,
            conversation_id=appointment.conversation_id,
            source="reschedule",
            original_appointment=appointment,
        )

        if not new_booking.get("success"):
            # New slot unavailable — original remains confirmed, nothing changed
            return new_booking

        # Cancel the old Google Calendar event if one exists
        if appointment.google_event_id and doctor.google_calendar_connected:
            try:
                await self.calendar.delete_event(
                    str(doctor.id), appointment.google_event_id, self.db
                )
            except Exception:
                logger.warning(
                    "Failed to delete old calendar event %s during reschedule",
                    appointment.google_event_id,
                )

        return new_booking

    def _generate_default_slots(self, date_str: str) -> list[dict]:
        """Generate default slots when calendar isn't connected."""
        open_time = settings.CLINIC_DEFAULT_OPEN_TIME
        close_time = settings.CLINIC_DEFAULT_CLOSE_TIME
        duration = settings.SLOT_DURATION_MINUTES

        open_h, open_m = map(int, open_time.split(":"))
        close_h, close_m = map(int, close_time.split(":"))

        slots = []
        current = datetime(2026, 1, 1, open_h, open_m)
        end = datetime(2026, 1, 1, close_h, close_m)

        while current + timedelta(minutes=duration) <= end:
            slot_end = current + timedelta(minutes=duration)
            slots.append({
                "start": current.strftime("%H:%M"),
                "end": slot_end.strftime("%H:%M"),
            })
            current = slot_end

        return slots

    def _filter_by_preference(self, slots: list[dict], preference: str) -> list[dict]:
        """Filter slots by patient's time preference.

        Understands: "morning", "afternoon", "evening", "HH:MM", "after 3pm", etc.
        """
        preference = preference.lower().strip()

        if preference == "morning":
            return [s for s in slots if self._slot_hour(s) < 12]
        elif preference == "afternoon":
            return [s for s in slots if 12 <= self._slot_hour(s) < 17]
        elif preference == "evening":
            return [s for s in slots if self._slot_hour(s) >= 17]
        elif ":" in preference:
            # Exact time — find the closest slot
            try:
                pref_h, pref_m = map(int, preference.split(":"))
                pref_minutes = pref_h * 60 + pref_m
                # Return slots within 1 hour of preference
                return [
                    s for s in slots
                    if abs(self._slot_minutes(s) - pref_minutes) <= 60
                ]
            except ValueError:
                return slots
        elif "after" in preference:
            # "after 3pm", "after 15:00"
            import re
            match = re.search(r"(\d{1,2})", preference)
            if match:
                hour = int(match.group(1))
                if "pm" in preference and hour < 12:
                    hour += 12
                return [s for s in slots if self._slot_hour(s) >= hour]

        return slots  # No filter understood

    @staticmethod
    def _slot_hour(slot: dict) -> int:
        return BookingEngine._slot_minutes(slot) // 60

    @staticmethod
    def _slot_minutes(slot: dict) -> int:
        start = slot["start"]
        if "T" in start:
            value = datetime.fromisoformat(start)
            if value.tzinfo is not None:
                value = value.astimezone(timezone(timedelta(hours=5, minutes=30)))
            return value.hour * 60 + value.minute
        value = time.fromisoformat(start)
        return value.hour * 60 + value.minute
