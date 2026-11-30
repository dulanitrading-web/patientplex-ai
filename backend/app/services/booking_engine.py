"""Complete booking engine — the central orchestrator for appointment booking.

Handles the full loop:
1. Patient requests a time (or asks "when is doctor free?")
2. Engine routes the treatment to a clinician who provides it (multi-doctor
   clinics) and checks that clinician's hours, time off and bookings
3. Finds matching slots between patient preference and availability
4. Saves the appointment (a DB unique index guarantees one active booking per
   clinician/slot), then books it on Google Calendar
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
from datetime import date, datetime, time, timedelta
from urllib.parse import quote_plus

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.clinic_staff import ClinicStaff
from app.models.conversation import Appointment, AppointmentStatus, Conversation, ConversationStatus
from app.models.call_log import ConversionStage
from app.models.doctor import Doctor
from app.services.conversion_tracker import ConversionTracker
from app.services.doctor_notifier import DoctorNotifier
from app.services.google_calendar import GoogleCalendarService
from app.services.scheduling import (
    SLOT_TAKEN_MESSAGE, appointment_datetime, clinic_tz, clinician_display_name,
    clinician_slots, eligible_clinicians, hhmm, is_slot_conflict, list_clinicians,
    lock_schedule, minutes, pick_clinician, slot_error,
)
from app.services.whatsapp import DeliveryContext, whatsapp_service

logger = logging.getLogger(__name__)

_ACTIVE = (AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED)


def _fail(code: str, message: str) -> dict:
    return {"success": False, "error": message, "error_code": code}


def _as_uuid(value) -> uuid.UUID | None:
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


class BookingEngine:
    """Orchestrates the complete appointment booking flow."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.calendar = GoogleCalendarService()
        self.notifier = DoctorNotifier()
        self.tracker = ConversionTracker(db)

    # ─── Calendar helpers ───

    @staticmethod
    def _staff_calendar_id(staff: ClinicStaff | None) -> str | None:
        if staff is not None and staff.google_calendar_connected and staff.google_calendar_id:
            return staff.google_calendar_id
        return None

    async def clinician_external_busy(
        self, doctor: Doctor, staff: ClinicStaff, day: str,
    ) -> list[tuple[int, int]] | None:
        """Busy minutes on the clinician's own Google Calendar.

        [] when the clinician has no calendar of their own; None when the
        calendar could not be read (callers fail closed for that clinician).
        """
        calendar_id = self._staff_calendar_id(staff)
        if calendar_id is None or not doctor.google_calendar_connected:
            return []
        try:
            periods = await self.calendar.get_busy_periods(str(doctor.id), day, self.db, calendar_id=calendar_id)
        except Exception as exc:
            logger.warning("Clinician calendar read failed for staff %s (%s)", staff.id, type(exc).__name__)
            return None
        tz = clinic_tz()
        target = date.fromisoformat(day)
        busy = []
        for start, end in periods:
            start, end = start.astimezone(tz), end.astimezone(tz)
            if end.date() < target or start.date() > target:
                continue
            s = 0 if start.date() < target else start.hour * 60 + start.minute
            e = 24 * 60 if end.date() > target else end.hour * 60 + end.minute
            busy.append((s, e))
        return busy

    async def sync_calendar(
        self, doctor: Doctor, appointment: Appointment, staff: ClinicStaff | None = None,
    ) -> str:
        """Push a saved appointment to Google Calendar and record the outcome.

        Never raises: the appointment is already committed, so a calendar outage
        only marks ``calendar_sync_status='failed'`` (shown on the dashboard and
        retryable) instead of losing or rolling back the booking.
        """
        if not doctor.google_calendar_connected:
            appointment.calendar_sync_status = "not_applicable"
            await self.db.commit()
            return "not_applicable"
        kwargs = {}
        if staff is not None:
            kwargs = {
                "calendar_id": self._staff_calendar_id(staff),
                "duration_minutes": appointment.duration_minutes,
                "practitioner_name": clinician_display_name(staff),
            }
        status = "failed"
        try:
            cal_result = await self.calendar.book_slot(
                str(doctor.id),
                appointment_datetime(appointment.appointment_date, appointment.appointment_time),
                appointment.patient_name, appointment.patient_phone, appointment.treatment, self.db,
                **kwargs,
            )
            event_id = (cal_result or {}).get("event_id")
            if event_id:
                appointment.google_event_id = event_id
                status = "synced"
            else:
                logger.warning("Calendar returned no event_id for appointment %s", appointment.id)
        except Exception as exc:
            logger.warning(
                "Calendar sync failed for appointment %s (%s) — appointment saved locally",
                appointment.id, type(exc).__name__,
            )
        appointment.calendar_sync_status = status
        await self.db.commit()
        return status

    async def delete_calendar_event(
        self, doctor: Doctor, appointment: Appointment, staff: ClinicStaff | None,
    ) -> str:
        """Remove the appointment's event. Returns deleted | failed | not_applicable."""
        if not appointment.google_event_id or not doctor.google_calendar_connected:
            return "not_applicable"
        calendar_id = self._staff_calendar_id(staff)
        kwargs = {"calendar_id": calendar_id} if calendar_id else {}
        try:
            await self.calendar.delete_event(str(doctor.id), appointment.google_event_id, self.db, **kwargs)
        except Exception as exc:
            logger.warning(
                "Failed to delete calendar event %s for appointment %s: %s",
                appointment.google_event_id, appointment.id, type(exc).__name__,
            )
            appointment.calendar_sync_status = "delete_failed"
            return "failed"
        logger.info("Deleted calendar event %s for appointment %s", appointment.google_event_id, appointment.id)
        appointment.calendar_sync_status = "cancelled"
        return "deleted"

    async def staff_for(self, appointment: Appointment) -> ClinicStaff | None:
        if appointment.staff_id is None:
            return None
        return await self.db.get(ClinicStaff, appointment.staff_id)

    # ─── Availability ───

    async def check_availability(
        self,
        doctor: Doctor,
        requested_date: str,
        preferred_time: str | None = None,
        treatment: str | None = None,
        staff_id: uuid.UUID | str | None = None,
    ) -> dict:
        """Check availability for a given date.

        Multi-clinician clinics: slots come from each eligible clinician's own
        schedule, time off and bookings; a slot is listed if any eligible
        clinician is free and carries the ``staff_ids`` who can take it.
        Clinics without clinician records keep the clinic-level calendar.

        Args:
            doctor: The clinic account
            requested_date: Date in YYYY-MM-DD format
            preferred_time: Optional preferred time like "morning", "afternoon",
                           "evening", or "HH:MM"
            treatment: Optional treatment, used to route to clinicians who provide it
            staff_id: Optional specific clinician

        Returns:
            Dict with available slots, filtered by preference if given
        """
        clinicians = await list_clinicians(self.db, doctor.id)
        pool_summary = None
        if clinicians:
            try:
                day = date.fromisoformat(requested_date)
            except ValueError:
                day = None
            wanted = _as_uuid(staff_id)
            pool = [s for s in clinicians if s.id == wanted] if staff_id else eligible_clinicians(clinicians, treatment)
            merged: dict[str, dict] = {}
            for staff in pool if day else []:
                busy = await self.clinician_external_busy(doctor, staff, requested_date)
                if busy is None:
                    continue
                for slot in await clinician_slots(self.db, staff, day, extra_busy=busy):
                    if not slot["available"]:
                        continue
                    start = minutes(slot["time"])
                    entry = merged.setdefault(slot["time"], {
                        "start": slot["time"],
                        "end": hhmm(start + (staff.slot_duration_minutes or settings.SLOT_DURATION_MINUTES)),
                        "staff_ids": [],
                    })
                    entry["staff_ids"].append(str(staff.id))
            all_slots = [merged[k] for k in sorted(merged)]
            pool_summary = [
                {"id": str(s.id), "name": clinician_display_name(s), "specialty": s.specialty} for s in pool
            ]
        else:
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

        result = {
            "date": requested_date,
            "available": len(all_slots) > 0,
            "slots": all_slots,
            "total_slots": len(all_slots),
            "preferred_time": preferred_time,
        }
        if pool_summary is not None:
            result["clinicians"] = pool_summary
        return result

    # ─── Booking ───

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
        staff_id: uuid.UUID | str | None = None,
    ) -> dict:
        """Book an appointment — the main booking method.

        This does everything:
        1. Routes to a clinician who provides the treatment (or validates the
           requested clinician) and checks their hours, time off and bookings
        2. Creates appointment record in DB (unique index = no double booking)
        3. Creates Google Calendar event (failure is recorded, not fatal)
        4. Sends WhatsApp confirmation to patient
        5. Sends WhatsApp notification to doctor
        6. Tracks conversion events and updates conversation status
        """
        # Parse date and time
        try:
            appt_date = date.fromisoformat(appointment_date)
            hour, minute = map(int, appointment_time.split(":"))
            appt_time = time(hour, minute)
            appt_datetime = appointment_datetime(appt_date, appt_time)
        except (ValueError, AttributeError) as exc:
            return _fail("invalid", f"Invalid date/time: {exc}")
        start = hour * 60 + minute
        original_id = original_appointment.id if original_appointment is not None else None

        # Resolve the clinician (multi-doctor clinics).
        clinicians = await list_clinicians(self.db, doctor.id)
        staff: ClinicStaff | None = None
        candidates: list[ClinicStaff] = []
        if staff_id is None and original_appointment is not None:
            staff_id = original_appointment.staff_id
        if staff_id is not None:
            wanted = _as_uuid(staff_id)
            staff = next((s for s in clinicians if s.id == wanted), None)
            if staff is None:
                return _fail("clinician_not_found", "Clinician not found at this clinic")
            if staff not in eligible_clinicians(clinicians, treatment):
                return _fail(
                    "treatment_not_offered",
                    f"{clinician_display_name(staff)} does not provide {treatment}",
                )
        elif clinicians:
            candidates = eligible_clinicians(clinicians, treatment)
            if not candidates:
                return _fail("treatment_not_offered", f"No clinician at this clinic provides {treatment}")

        # Check for duplicate booking (same clinic + patient + date + time within 30 min)
        duplicate_window_start = (appt_datetime - timedelta(minutes=30)).time()
        duplicate_window_end = (appt_datetime + timedelta(minutes=30)).time()
        dup_query = select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.patient_phone == patient_phone,
                Appointment.appointment_date == appt_date,
                Appointment.appointment_time >= duplicate_window_start,
                Appointment.appointment_time <= duplicate_window_end,
                Appointment.status.in_(_ACTIVE),
            )
        )
        # During reschedule, exclude the original appointment from duplicate check
        if original_appointment is not None:
            dup_query = dup_query.where(Appointment.id != original_appointment.id)
        dup_result = await self.db.execute(dup_query)
        existing = dup_result.scalar_one_or_none()
        if existing and original_appointment is not None:
            return _fail("slot_unavailable", "Requested slot is unavailable")
        if existing:
            logger.info(
                "Duplicate booking detected for clinic %s on %s ~%s, returning existing appointment %s",
                doctor.id, appointment_date, appointment_time, existing.id,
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
                "staff_id": str(existing.staff_id) if existing.staff_id else None,
                "google_event_id": existing.google_event_id,
                "calendar_sync": existing.calendar_sync_status,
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
                return _fail("not_found", "Conversation not found")

        if clinicians:
            if staff is None:
                # Nobody free: fall through with the first candidate so the
                # error below says why (hours, leave, or already booked).
                staff = await pick_clinician(
                    self.db, candidates, appt_date, start, exclude_id=original_id,
                ) or candidates[0]
            busy = await self.clinician_external_busy(doctor, staff, appointment_date)
            if busy is None:
                return _fail("calendar_unavailable", "Could not verify the clinician's calendar. Please try again.")
            # Serialize per clinician (Postgres advisory lock); the unique index
            # below is the hard guarantee for identical slots.
            await lock_schedule(self.db, staff.id)
            problem = await slot_error(
                self.db, staff, appt_date, start, extra_busy=busy, exclude_id=original_id,
            )
            if problem:
                code = "slot_unavailable" if problem[0] == "slot_taken" else problem[0]
                return _fail(code, problem[1])
            duration = staff.slot_duration_minutes or settings.SLOT_DURATION_MINUTES
        else:
            availability = await self.check_availability(doctor, appointment_date, appointment_time)
            if not any(self._slot_minutes(slot) == start for slot in availability.get("slots", [])):
                return _fail("slot_unavailable", "Requested slot is unavailable")

            # Serialize concurrent bookings for this clinic calendar (Postgres
            # advisory lock), then re-check overlaps inside the same transaction.
            await lock_schedule(self.db, doctor.id)
            overlaps = select(Appointment).where(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == appt_date,
                Appointment.status.in_(_ACTIVE),
            )
            if original_appointment is not None:
                overlaps = overlaps.where(Appointment.id != original_appointment.id)
            result = await self.db.execute(overlaps)
            duration = settings.SLOT_DURATION_MINUTES
            for booked in result.scalars().all():
                booked_start = booked.appointment_time.hour * 60 + booked.appointment_time.minute
                if start < booked_start + booked.duration_minutes and booked_start < start + duration:
                    return _fail("slot_unavailable", "Requested slot is unavailable")

        # Step 1: Persist the appointment record FIRST (before any external calls).
        # This ensures the local state is durable; calendar sync follows.
        appointment = Appointment(
            doctor_id=doctor.id,
            staff_id=staff.id if staff else None,
            conversation_id=conversation_id,
            patient_name=patient_name,
            patient_phone=patient_phone,
            treatment=treatment,
            appointment_date=appt_date,
            appointment_time=appt_time,
            duration_minutes=duration,
            google_event_id=None,  # Filled after calendar sync
            calendar_sync_status="pending" if doctor.google_calendar_connected else "not_applicable",
            status=AppointmentStatus.CONFIRMED,
            confirmation_sent=False,
        )
        self.db.add(appointment)
        if original_appointment is not None:
            original_appointment.status = AppointmentStatus.RESCHEDULED
        chosen_staff_id = staff.id if staff else None  # attributes expire on rollback
        try:
            await self.db.commit()
        except Exception as exc:
            await self.db.rollback()
            if is_slot_conflict(exc):
                logger.info("Concurrent booking lost the race for staff %s on %s %s",
                            chosen_staff_id, appointment_date, appointment_time)
                return _fail("slot_taken", SLOT_TAKEN_MESSAGE)
            logger.error("Failed to save booking transaction")
            return _fail("save_failed", "Could not save appointment")

        # Step 2: Sync to Google Calendar (non-blocking — appointment exists locally).
        calendar_sync_status = await self.sync_calendar(doctor, appointment, staff)
        google_event_id = appointment.google_event_id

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
        practitioner = clinician_display_name(staff) if staff else f"Dr. {doctor.full_name}"
        clinic_address = f"{doctor.clinic_address or ''}, {doctor.city or ''}"
        maps_link = f"https://www.google.com/maps/search/?api=1&query={quote_plus(clinic_address)}"
        date_display = appt_date.strftime("%A, %d %b %Y")
        time_display = appt_time.strftime("%I:%M %p")

        confirmation_msg = (
            f"✅ *Appointment Confirmed!*\n\n"
            f"👨‍⚕️ *Doctor:* {practitioner}\n"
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
                    params=[practitioner, treatment, date_display, time_display],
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

        logger.info("Appointment booked: id=%s doctor=%s staff=%s", appointment.id, doctor.id,
                    staff.id if staff else None)

        return {
            "success": True,
            "appointment_id": str(appointment.id),
            "patient_name": patient_name,
            "treatment": treatment,
            "date": appointment_date,
            "time": appointment_time,
            "doctor": staff.full_name if staff else doctor.full_name,
            "practitioner": practitioner,
            "staff_id": str(staff.id) if staff else None,
            "clinic": doctor.clinic_name,
            "google_event_id": google_event_id,
            "calendar_sync": calendar_sync_status,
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
            return _fail("not_found", "Appointment not found")

        # Guard: cannot cancel already-cancelled, attended, or no-show appointments
        if appointment.status in (AppointmentStatus.CANCELLED, AppointmentStatus.ATTENDED, AppointmentStatus.NO_SHOW):
            return _fail("invalid_status", f"Cannot cancel a {appointment.status.value} appointment")

        staff = await self.staff_for(appointment)
        practitioner = clinician_display_name(staff) if staff else f"Dr. {doctor.full_name}"
        appointment.status = AppointmentStatus.CANCELLED
        # Release the slot before any external call can fail.
        await self.db.commit()

        # Notify the other party (non-blocking — don't fail the cancellation)
        try:
            if cancelled_by == "patient":
                await self.notifier.notify_cancellation(doctor, appointment)
                await whatsapp_service.send_message(
                    to=appointment.patient_phone.replace("+", ""),
                    message=(
                        f"Your appointment with {practitioner} on "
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
                        f"Unfortunately, {practitioner} needs to reschedule your "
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

        # Cancel the Google Calendar event (failure is recorded for retry)
        calendar_sync_status = await self.delete_calendar_event(doctor, appointment, staff)

        await self.db.commit()
        return {
            "success": True,
            "appointment_id": str(appointment_id),
            "staff_id": str(appointment.staff_id) if appointment.staff_id else None,
            "calendar_sync": calendar_sync_status,
        }

    async def reschedule_appointment(
        self,
        appointment_id: uuid.UUID,
        doctor: Doctor,
        new_date: str,
        new_time: str,
        staff_id: uuid.UUID | str | None = None,
    ) -> dict:
        """Reschedule an appointment to a new date/time (and optionally clinician).

        Atomic: the original appointment is only marked RESCHEDULED after the
        replacement slot has been successfully reserved. If the new slot is
        unavailable or the booking transaction fails, the original remains active.
        The appointment stays with its clinician unless ``staff_id`` is given.
        """
        result = await self.db.execute(
            select(Appointment).where(
                and_(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
            ).with_for_update()
        )
        appointment = result.scalar_one_or_none()
        if not appointment:
            return _fail("not_found", "Appointment not found")

        if appointment.status not in _ACTIVE:
            return _fail("invalid_status", f"Cannot reschedule a {appointment.status.value} appointment")

        old_staff = await self.staff_for(appointment)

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
            staff_id=staff_id,
        )

        if not new_booking.get("success"):
            # New slot unavailable — original remains confirmed, nothing changed
            return new_booking

        # Remove the old Google Calendar event; a failure is recorded on the
        # original appointment (delete_failed) so it can be retried.
        cleanup = await self.delete_calendar_event(doctor, appointment, old_staff)
        await self.db.commit()
        new_booking["previous_calendar_cleanup"] = cleanup
        return new_booking

    async def retry_calendar_sync(self, appointment_id: uuid.UUID, doctor: Doctor) -> dict:
        """Retry a failed calendar create (active) or delete (cancelled/moved)."""
        appointment = (await self.db.execute(
            select(Appointment).where(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
        )).scalar_one_or_none()
        if appointment is None:
            return _fail("not_found", "Appointment not found")
        staff = await self.staff_for(appointment)
        if appointment.status in _ACTIVE and not appointment.google_event_id:
            status = await self.sync_calendar(doctor, appointment, staff)
        elif appointment.status in (AppointmentStatus.CANCELLED, AppointmentStatus.RESCHEDULED) \
                and appointment.google_event_id and appointment.calendar_sync_status == "delete_failed":
            await self.delete_calendar_event(doctor, appointment, staff)
            await self.db.commit()
            status = appointment.calendar_sync_status
        else:
            status = appointment.calendar_sync_status or "not_applicable"
        return {"success": True, "appointment_id": str(appointment.id), "calendar_sync": status,
                "google_event_id": appointment.google_event_id}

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
                value = value.astimezone(clinic_tz())
            return value.hour * 60 + value.minute
        value = time.fromisoformat(start)
        return value.hour * 60 + value.minute
