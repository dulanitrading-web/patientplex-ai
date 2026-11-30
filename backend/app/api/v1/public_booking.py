"""Public booking API — no authentication required.

These endpoints power the patient-facing booking page at:
  /book/<doctor-slug>

A patient clicking a Google Ad lands here and can:
1. See the doctor's profile, services, and availability
2. Pick a date and time slot
3. Enter their name and phone
4. Book the appointment

No login, no WhatsApp, no app download required.
"""

import logging
import os
from datetime import date, time as time_type, timedelta
from uuid import UUID

logger = logging.getLogger(__name__)

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import and_, select

from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address, enabled=os.environ.get("TESTING", "").lower() != "true")
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor

router = APIRouter(prefix="/public/book", tags=["public-booking"])


class PublicBookingRequest(BaseModel):
    patient_name: str
    patient_phone: str
    patient_email: str | None = None
    treatment: str
    date: date
    time: str  # HH:MM
    source: str = "Online Booking"
    utm_source: str | None = None
    utm_campaign: str | None = None


@router.get("/{slug}")
async def get_doctor_profile(
    slug: str,
    db: AsyncSession = Depends(get_db),
):
    """Get a doctor's public profile for the booking page.

    Returns: clinic name, doctor name, specialty, services, address, hours.
    No sensitive data exposed.
    """
    result = await db.execute(
        select(Doctor).where(Doctor.subdomain_slug == slug)
    )
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor not found")

    return {
        "slug": slug,
        "doctor_name": (doctor.full_name or "").strip(),
        "clinic_name": (doctor.clinic_name or "").strip(),
        "specialty": doctor.specialty.value if doctor.specialty else "General",
        "city": (doctor.city or "").strip(),
        "address": (doctor.clinic_address or "").strip(),
        "services": doctor.services or [],
        "logo": doctor.clinic_logo,
        "phone": (doctor.phone or "").strip(),
    }


@router.get("/{slug}/availability")
async def get_public_availability(
    slug: str,
    target_date: date = Query(..., alias="date"),
    db: AsyncSession = Depends(get_db),
):
    """Get available time slots for a doctor on a specific date.

    Public endpoint — no auth required.
    Uses the doctor's configured hours and existing appointments to calculate open slots.
    """
    result = await db.execute(
        select(Doctor).where(Doctor.subdomain_slug == slug)
    )
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor not found")

    # Don't allow booking in the past
    if target_date < date.today():
        return {"date": target_date.isoformat(), "slots": [], "message": "Cannot book in the past"}

    # Don't allow booking more than 30 days ahead
    if target_date > date.today() + timedelta(days=30):
        return {"date": target_date.isoformat(), "slots": [], "message": "Cannot book more than 30 days ahead"}

    # Check if it's a Sunday (most Indian clinics closed)
    if target_date.weekday() == 6:
        return {"date": target_date.isoformat(), "slots": [], "message": "Clinic is closed on Sundays"}

    # Get existing appointments for this date
    appt_result = await db.execute(
        select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == target_date,
                Appointment.status.notin_([AppointmentStatus.CANCELLED]),
            )
        )
    )
    existing = appt_result.scalars().all()
    booked_times = {a.appointment_time.strftime("%H:%M") for a in existing}

    # Generate slots (default: 9 AM to 8 PM, 30-min slots)
    # Saturday: 9 AM to 2 PM
    start_hour = 9
    end_hour = 20 if target_date.weekday() < 5 else 14
    slot_minutes = 30

    slots = []
    current = start_hour * 60
    end = end_hour * 60

    while current + slot_minutes <= end:
        h, m = divmod(current, 60)
        time_str = f"{h:02d}:{m:02d}"

        # Check if already booked
        available = time_str not in booked_times

        # Don't show past slots for today
        if target_date == date.today():
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc).astimezone()
            if h < now.hour or (h == now.hour and m <= now.minute):
                current += slot_minutes
                continue

        # Format for display
        display = f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"

        slots.append({
            "time": time_str,
            "display": display,
            "available": available,
        })
        current += slot_minutes

    return {
        "date": target_date.isoformat(),
        "doctor_name": (doctor.full_name or "").strip(),
        "clinic_name": (doctor.clinic_name or "").strip(),
        "slots": slots,
        "total_slots": len(slots),
        "available_slots": sum(1 for s in slots if s["available"]),
    }


@router.post("/{slug}/book")
@limiter.limit("5/minute")
async def public_book_appointment(
    request: Request,
    slug: str,
    body: PublicBookingRequest,
    db: AsyncSession = Depends(get_db),
):
    """Book an appointment from the public booking page.

    No auth required. Creates the appointment and optionally sends
    email confirmation if patient email is provided.
    """
    # Find doctor
    result = await db.execute(
        select(Doctor).where(Doctor.subdomain_slug == slug)
    )
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor not found")

    # Validate date
    if body.date < date.today():
        raise HTTPException(status_code=400, detail="Cannot book in the past")

    # Parse time
    try:
        parts = body.time.split(":")
        appt_time = time_type(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Invalid time format. Use HH:MM")

    # Validate treatment is offered by this clinic
    offered_services = doctor.services or []
    offered_lower = {s.strip().casefold() for s in offered_services}
    if offered_lower and body.treatment.strip().casefold() not in offered_lower:
        raise HTTPException(
            status_code=422,
            detail=f"This clinic does not offer '{body.treatment}'. Available: {', '.join(offered_services)}",
        )

    # Determine slot duration from clinic config (default 30 min)
    from app.core.config import settings
    duration_minutes = getattr(settings, "SLOT_DURATION_MINUTES", 30)

    # Validate clinic hours: reject slots outside operating hours
    start_hour = 9
    end_hour = 20 if body.date.weekday() < 5 else 14
    slot_start_minutes = appt_time.hour * 60 + appt_time.minute
    slot_end_minutes = slot_start_minutes + duration_minutes
    if slot_start_minutes < start_hour * 60 or slot_end_minutes > end_hour * 60:
        raise HTTPException(status_code=400, detail="Selected time is outside clinic hours")

    # Reject Sundays
    if body.date.weekday() == 6:
        raise HTTPException(status_code=400, detail="Clinic is closed on Sundays")

    # Check for overlapping appointments (not just exact time match)
    existing_result = await db.execute(
        select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == body.date,
                Appointment.status.notin_([AppointmentStatus.CANCELLED]),
            )
        ).with_for_update()
    )
    for booked in existing_result.scalars().all():
        booked_start = booked.appointment_time.hour * 60 + booked.appointment_time.minute
        booked_end = booked_start + booked.duration_minutes
        if slot_start_minutes < booked_end and booked_start < slot_end_minutes:
            raise HTTPException(
                status_code=409,
                detail="This time slot is no longer available. Please choose another.",
            )

    # Create appointment
    appointment = Appointment(
        doctor_id=doctor.id,
        patient_name=body.patient_name,
        patient_phone=body.patient_phone,
        treatment=body.treatment,
        appointment_date=body.date,
        appointment_time=appt_time,
        duration_minutes=duration_minutes,
        status=AppointmentStatus.CONFIRMED,
        source=body.source,
        patient_email=body.patient_email,
        notes=f"Booked online | UTM: {body.utm_source or 'direct'} / {body.utm_campaign or 'none'}",
    )
    db.add(appointment)
    await db.commit()

    # Send email confirmation (non-blocking — don't fail the booking)
    email_status = "not_requested"
    if body.patient_email:
        try:
            from app.services.email_service import send_appointment_confirmation
            await send_appointment_confirmation(
                patient_email=body.patient_email,
                patient_name=body.patient_name,
                doctor_name=doctor.full_name,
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
            logger.warning(
                "Email confirmation failed for public booking (doctor=%s, patient=%s): %s",
                doctor.id, body.patient_name, type(exc).__name__,
            )

    # Track conversion
    try:
        from app.services.conversion_bridge import ConversionBridge
        bridge = ConversionBridge(db)
        await bridge.track_appointment_booked(appointment)
    except Exception:
        pass

    return {
        "success": True,
        "message": "Appointment booked successfully!",
        "appointment": {
            "id": str(appointment.id),
            "doctor_name": (doctor.full_name or "").strip(),
            "clinic_name": (doctor.clinic_name or "").strip(),
            "treatment": body.treatment,
            "date": body.date.isoformat(),
            "time": body.time,
            "address": (doctor.clinic_address or "").strip(),
            "phone": (doctor.phone or "").strip(),
        },
        "email_status": email_status,
    }
