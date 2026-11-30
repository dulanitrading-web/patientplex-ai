"""Appointment management endpoints for the doctor dashboard."""

import logging
from datetime import date, datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, select
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.clinic_staff import ClinicStaff
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.services.reporting_period import reporting_period
from app.services.patient_records import (
    apply_outcome_to_patient,
    normalize_phone,
    transition_allowed,
    upsert_patient,
)
from app.services.booking_engine import BookingEngine
from app.services.scheduling import (
    SLOT_TAKEN_MESSAGE, clinic_today, clinician_display_name, eligible_clinicians,
    is_slot_conflict, list_clinicians, lock_schedule, pick_clinician, slot_error,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/appointments", tags=["appointments"])


class StatusUpdate(BaseModel):
    status: AppointmentStatus
    notes: str | None = None
    revenue_amount: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    treatment_done: str | None = None


class BookAppointmentRequest(BaseModel):
    """Manual appointment booking from the dashboard."""
    patient_name: str
    patient_phone: str
    treatment: str
    date: date
    time: str  # "HH:MM" format
    source: str = "Walk-in"  # Google Ads, WhatsApp, Walk-in, Phone Call, Referral
    notes: str | None = None
    patient_email: str | None = None
    staff_id: UUID | None = None

    @field_validator("patient_name", "treatment")
    @classmethod
    def _required_text(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("This field is required")
        return v

    @field_validator("patient_phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        normalized = normalize_phone(v)
        if normalized is None:
            raise ValueError("Enter a valid phone number")
        return normalized


@router.post("/book")
async def book_appointment(
    body: BookAppointmentRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Manually book a new appointment from the dashboard.

    Creates the appointment and tracks it as a conversion in the funnel.
    """
    from datetime import time as time_type

    # Parse time string
    try:
        parts = body.time.split(":")
        appt_time = time_type(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Time must be in HH:MM format")

    practitioner = None
    duration_minutes = 30
    start_minutes = appt_time.hour * 60 + appt_time.minute
    clinicians = await list_clinicians(db, doctor.id)
    engine = BookingEngine(db)
    if body.staff_id:
        practitioner = next((s for s in clinicians if s.id == body.staff_id), None)
        if practitioner is None:
            raise HTTPException(status_code=404, detail="Practitioner is unavailable at this clinic")
        if practitioner not in eligible_clinicians(clinicians, body.treatment):
            raise HTTPException(status_code=422, detail="This practitioner does not offer the selected treatment")
    elif clinicians:
        # Multi-clinician clinic: route the treatment to a clinician who provides it.
        candidates = eligible_clinicians(clinicians, body.treatment)
        if not candidates:
            raise HTTPException(status_code=422, detail=f"No practitioner at this clinic provides {body.treatment}")
        # Front desk may record walk-ins after the fact, so past times are allowed.
        practitioner = await pick_clinician(
            db, candidates, body.date, start_minutes, allow_past=True,
        ) or candidates[0]  # none free: validated below so the error says why

    if practitioner is not None:
        busy = await engine.clinician_external_busy(doctor, practitioner, body.date.isoformat())
        if busy is None:
            raise HTTPException(status_code=503, detail="Could not verify the practitioner's calendar")
        # Serialize per practitioner (Postgres advisory lock); the partial unique
        # index on (staff_id, date, time) is the hard guarantee.
        await lock_schedule(db, practitioner.id)
        problem = await slot_error(db, practitioner, body.date, start_minutes, extra_busy=busy, allow_past=True)
        if problem:
            code, message = problem
            if code == "slot_taken":
                raise HTTPException(status_code=409, detail="This practitioner already has an overlapping appointment")
            raise HTTPException(status_code=409 if code == "time_off" else 400, detail=message)
        duration_minutes = practitioner.slot_duration_minutes

    appointment = Appointment(
        doctor_id=doctor.id,
        patient_name=body.patient_name,
        patient_phone=body.patient_phone,
        treatment=body.treatment,
        appointment_date=body.date,
        appointment_time=appt_time,
        duration_minutes=duration_minutes,
        status=AppointmentStatus.CONFIRMED,
        notes=body.notes,
        source=body.source,
        patient_email=body.patient_email,
        staff_id=practitioner.id if practitioner else None,
        calendar_sync_status="pending" if doctor.google_calendar_connected else "not_applicable",
    )
    db.add(appointment)
    try:
        await db.flush()
    except Exception as exc:
        await db.rollback()
        if is_slot_conflict(exc):
            raise HTTPException(status_code=409, detail=SLOT_TAKEN_MESSAGE)
        raise

    # Link the booking to the clinic's patient record (creates it for walk-ins,
    # reuses the lead captured from an ad/website form).
    await upsert_patient(
        db, doctor.id, body.patient_phone, body.patient_name,
        email=body.patient_email, source=body.source,
    )

    # Track as a conversion in the funnel
    try:
        from app.services.conversion_bridge import ConversionBridge
        bridge = ConversionBridge(db)
        async with db.begin_nested():  # a tracking failure must not poison the booking
            await bridge.track_appointment_booked(appointment)
    except Exception as exc:
        logger.warning("Booking conversion tracking failed: %s", type(exc).__name__)

    try:
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if is_slot_conflict(exc):
            raise HTTPException(status_code=409, detail=SLOT_TAKEN_MESSAGE)
        raise

    # Google Calendar sync — never fails the booking; the outcome is stored in
    # calendar_sync_status and shown on the dashboard (retry via /bookings/{id}/calendar-sync).
    await engine.sync_calendar(doctor, appointment, practitioner)

    # Send email confirmation (non-blocking — don't fail the booking)
    email_status = "not_requested"
    email_error = None
    if body.patient_email:
        try:
            from app.services.email_service import send_appointment_confirmation
            await send_appointment_confirmation(
                patient_email=body.patient_email,
                patient_name=body.patient_name,
                doctor_name=practitioner.full_name if practitioner else doctor.full_name,
                clinic_name=doctor.clinic_name or "",
                treatment=body.treatment,
                date_str=body.date.strftime("%A, %d %B %Y"),
                time_str=body.time,
                clinic_address=doctor.clinic_address or "",
                clinic_phone=doctor.phone or "",
            )
            email_status = "sent"
        except Exception as exc:
            email_status = "failed"
            email_error = str(type(exc).__name__)
            logger.warning(
                "Email confirmation failed for appointment %s: %s",
                appointment.id, email_error,
            )

    return {
        "message": "Appointment booked",
        "appointment": _serialize_appointment(appointment, practitioner),
        "email_status": email_status,
        "email_error": email_error,
    }


@router.get("/")
async def list_appointments(
    date_from: date | None = None,
    date_to: date | None = None,
    status: AppointmentStatus | None = None,
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List the doctor's appointments with optional date and status filters."""
    query = select(Appointment).options(selectinload(Appointment.staff)).where(Appointment.doctor_id == doctor.id)

    if date_from:
        query = query.where(Appointment.appointment_date >= date_from)
    if date_to:
        query = query.where(Appointment.appointment_date <= date_to)
    if status:
        query = query.where(Appointment.status == status)

    query = query.order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc())
    query = query.limit(limit).offset(offset)

    result = await db.execute(query)
    appointments = result.scalars().all()

    return {
        "appointments": [_serialize_appointment(a) for a in appointments],
        "count": len(appointments),
    }


@router.get("/today")
async def today_appointments(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get all of today's appointments (today in the clinic's timezone)."""
    today = clinic_today()
    result = await db.execute(
        select(Appointment).options(selectinload(Appointment.staff)).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == today,
            )
        ).order_by(Appointment.appointment_time.asc())
    )
    appointments = result.scalars().all()
    return {
        "date": today.isoformat(),
        "appointments": [_serialize_appointment(a) for a in appointments],
        "count": len(appointments),
    }


@router.get("/stats")
async def appointment_stats(
    days: int = Query(30, ge=1, le=365),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Appointments scheduled in the last ``days`` clinic-local days (today included).

    total_booked / attended / no_show / cancelled count appointments whose
    appointment_date falls in the period. ``upcoming`` counts confirmed or
    reminded appointments from today onward and is not period-bound.
    Revenue is the recorded appointments.revenue_amount on attended visits.
    """
    period = reporting_period(days)

    result = await db.execute(
        select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date >= period.start_date,
                Appointment.appointment_date <= period.end_date,
            )
        )
    )
    appointments = result.scalars().all()

    upcoming = (await db.execute(
        select(func.count(Appointment.id)).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date >= period.end_date,
                Appointment.status.in_([AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED]),
            )
        )
    )).scalar() or 0

    total = len(appointments)
    by_status: dict[str, int] = {}
    by_treatment: dict[str, int] = {}
    appointment_value = 0.0  # Sum of revenue_amount on attended appointments
    revenue_recorded_count = 0  # Attended appointments with a revenue_amount (0 included)
    attended_without_revenue = 0  # Attended but no revenue_amount recorded

    for a in appointments:
        status_key = a.status.value
        by_status[status_key] = by_status.get(status_key, 0) + 1
        by_treatment[a.treatment] = by_treatment.get(a.treatment, 0) + 1
        if a.status == AppointmentStatus.ATTENDED:
            if a.revenue_amount is not None:
                appointment_value += a.revenue_amount
                revenue_recorded_count += 1
            else:
                attended_without_revenue += 1

    attended = by_status.get("ATTENDED", 0)
    no_show = by_status.get("NO_SHOW", 0)
    cancelled = by_status.get("CANCELLED", 0)

    completed = attended + no_show  # Appointments past their time
    attendance_rate = round((attended / completed * 100), 1) if completed > 0 else None
    cancellation_rate = round((cancelled / total * 100), 1) if total > 0 else None

    # "Measured zero" (attended visits all have revenue_amount recorded, or
    # there were no attended visits) vs "unavailable" (attended visits exist
    # but none has revenue recorded).
    revenue_available = revenue_recorded_count > 0 or attended == 0

    return {
        **period.as_dict(),
        "total_booked": total,
        "attended": attended,
        "no_show": no_show,
        "cancelled": cancelled,
        "upcoming": upcoming,
        "attendance_rate": attendance_rate,
        "cancellation_rate": cancellation_rate,
        "by_treatment": by_treatment,
        "by_status": by_status,
        # Revenue breakdown
        "total_revenue": round(appointment_value, 2),
        "revenue_recorded_count": revenue_recorded_count,
        "attended_without_revenue": attended_without_revenue,
        "revenue_available": revenue_available,
    }


@router.get("/{appointment_id}")
async def get_appointment(
    appointment_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get a single appointment's details."""
    result = await db.execute(
        select(Appointment).options(selectinload(Appointment.staff)).where(
            and_(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
        )
    )
    appointment = result.scalar_one_or_none()
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")
    return _serialize_appointment(appointment)


@router.put("/{appointment_id}/status")
async def update_appointment_status(
    appointment_id: UUID,
    body: StatusUpdate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Update an appointment's status (ATTENDED, NO_SHOW, CANCELLED)."""
    result = await db.execute(
        select(Appointment).options(selectinload(Appointment.staff)).where(
            and_(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
        )
    )
    appointment = result.scalar_one_or_none()
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if (body.revenue_amount is not None or body.treatment_done) and body.status != AppointmentStatus.ATTENDED:
        raise HTTPException(status_code=422, detail="Treatment and revenue require an attended appointment")

    old_status = appointment.status
    old_revenue = appointment.revenue_amount
    if not transition_allowed(old_status, body.status):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot change a {old_status.value} appointment to {body.status.value}",
        )
    if body.status != old_status and body.status in (AppointmentStatus.ATTENDED, AppointmentStatus.NO_SHOW):
        from app.services.reminder_service import appointment_datetime, clinic_tz

        starts_at = appointment_datetime(appointment.appointment_date, appointment.appointment_time)
        now = datetime.now(timezone.utc)
        if body.status == AppointmentStatus.NO_SHOW and starts_at > now:
            raise HTTPException(status_code=409, detail="Cannot mark a no-show before the appointment time")
        if body.status == AppointmentStatus.ATTENDED and appointment.appointment_date > now.astimezone(clinic_tz()).date():
            raise HTTPException(status_code=409, detail="Cannot check in a patient for a future date")

    appointment.status = body.status
    if body.notes:
        appointment.notes = body.notes
    if body.revenue_amount is not None:
        appointment.revenue_amount = body.revenue_amount
    if body.treatment_done:
        appointment.treatment_done = body.treatment_done

    # Keep the patient's visit / no-show / revenue history in step.
    await apply_outcome_to_patient(db, appointment, old_status, old_revenue)
    if body.status != old_status and body.status in (AppointmentStatus.ATTENDED, AppointmentStatus.NO_SHOW):
        try:
            from app.models.call_log import ConversionStage
            from app.services.conversion_tracker import ConversionTracker

            async with db.begin_nested():
                await ConversionTracker(db).track(
                    doctor_id=doctor.id,
                    stage=ConversionStage.PATIENT_ATTENDED if body.status == AppointmentStatus.ATTENDED
                    else ConversionStage.PATIENT_NO_SHOW,
                    source_channel=(appointment.source or "unknown").lower()[:50],
                    patient_phone=appointment.patient_phone,
                    appointment_id=appointment.id,
                    treatment=appointment.treatment_done or appointment.treatment,
                    revenue_inr=appointment.revenue_amount,
                )
        except Exception as exc:
            logger.warning("Outcome conversion tracking failed: %s", type(exc).__name__)
    await db.commit()

    if body.status == AppointmentStatus.CANCELLED and appointment.google_event_id:
        # Free the practitioner's Google Calendar too; failure is recorded
        # (calendar_sync_status=delete_failed) rather than blocking the cancel.
        await BookingEngine(db).delete_calendar_event(doctor, appointment, appointment.staff)
        await db.commit()

    return {"message": f"Appointment marked as {body.status.value}", "appointment": _serialize_appointment(appointment)}


@router.post("/{appointment_id}/feedback")
async def send_feedback_request(
    appointment_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Send a post-visit feedback request via WhatsApp to the patient.

    Uses psychology-driven flow: asks for rating first, then Google review link.
    """
    result = await db.execute(
        select(Appointment).where(
            and_(Appointment.id == appointment_id, Appointment.doctor_id == doctor.id)
        )
    )
    appointment = result.scalar_one_or_none()
    if not appointment:
        raise HTTPException(status_code=404, detail="Appointment not found")

    if appointment.status != AppointmentStatus.ATTENDED:
        raise HTTPException(status_code=400, detail="Can only request feedback for attended appointments")

    from app.services.whatsapp import DeliveryContext, whatsapp_service

    try:
        result = await whatsapp_service.send_feedback_request(
            to=appointment.patient_phone,
            doctor_name=doctor.full_name,
            treatment=appointment.treatment_done or appointment.treatment,
            clinic_name=doctor.clinic_name or "our clinic",
            delivery=DeliveryContext(
                db=db, doctor_id=doctor.id, purpose="feedback",
                appointment_id=appointment.id, dedupe=True,
            ),
        )
        await db.commit()
        if not result or result.get("error") or not result.get("messages"):
            detail = (result or {}).get("error") or "WhatsApp did not accept the feedback request"
            action = (result or {}).get("action")
            raise HTTPException(status_code=502, detail=f"{detail}. {action}" if action else detail)
        if result.get("deduplicated"):
            return {"message": "Feedback was already requested for this visit"}
        return {"message": "Feedback request accepted by WhatsApp; delivery status will update"}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="Feedback provider unavailable")


def _serialize_appointment(a: Appointment, staff: ClinicStaff | None = None) -> dict:
    # Only use an already-loaded relationship: a lazy load here would do
    # implicit IO on the async session (MissingGreenlet).
    if staff is None:
        loaded = sa_inspect(a).attrs.staff.loaded_value
        staff = loaded if isinstance(loaded, ClinicStaff) else None
    return {
        "id": str(a.id),
        "patient_name": a.patient_name,
        "patient_phone": a.patient_phone,
        "treatment": a.treatment,
        "date": a.appointment_date.isoformat(),
        "time": a.appointment_time.strftime("%H:%M"),
        "duration_minutes": a.duration_minutes,
        "status": a.status.value,
        "google_event_id": a.google_event_id,
        "reminder_24h_sent": a.reminder_24h_sent,
        "reminder_2h_sent": a.reminder_2h_sent,
        "confirmation_sent": a.confirmation_sent,
        "notes": a.notes,
        "source": getattr(a, "source", "Walk-in"),
        "revenue_amount": getattr(a, "revenue_amount", None),
        "treatment_done": getattr(a, "treatment_done", None),
        "patient_email": getattr(a, "patient_email", None),
        "staff_id": str(a.staff_id) if getattr(a, "staff_id", None) else None,
        "staff_name": staff.full_name if staff else None,
        "practitioner": clinician_display_name(staff) if staff else None,
        "calendar_sync_status": a.calendar_sync_status,
        "created_at": a.created_at.isoformat(),
    }
