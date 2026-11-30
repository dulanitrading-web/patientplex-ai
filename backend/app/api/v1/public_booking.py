"""Public booking API — no authentication required.

These endpoints power the patient-facing booking page at:
  /book/<doctor-slug>

A patient clicking a Google Ad lands here and can:
1. See the clinic's profile, services, clinicians and availability
2. Pick a treatment, optionally a clinician, then a date and time slot
3. Enter their name and phone
4. Book the appointment

Multi-clinician clinics: each treatment is routed to the clinicians who provide
it (braces -> orthodontist, smile design -> cosmetic dentist), availability is
computed from each clinician's own hours, time off and bookings, and the patient
can pick a specific clinician or "any available".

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

from app.core.config import settings
from app.db.session import get_db
from app.models.clinic_staff import ClinicStaff
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.services.booking_engine import BookingEngine
from app.services.scheduling import (
    BLOCKING_STATUSES, SLOT_TAKEN_MESSAGE, clinic_now, clinic_today, clinician_display_name,
    clinician_slots, display_time, eligible_clinicians, hhmm, is_slot_conflict,
    list_clinicians, lock_schedule, pick_clinician, slot_error,
)

router = APIRouter(prefix="/public/book", tags=["public-booking"])

MAX_DAYS_AHEAD = 30


class PublicBookingRequest(BaseModel):
    patient_name: str
    patient_phone: str
    patient_email: str | None = None
    treatment: str
    date: date
    time: str  # HH:MM
    staff_id: UUID | None = None  # omit for "any available clinician"
    source: str = "Online Booking"
    utm_source: str | None = None
    utm_campaign: str | None = None


async def _doctor_by_slug(db: AsyncSession, slug: str) -> Doctor:
    result = await db.execute(select(Doctor).where(Doctor.subdomain_slug == slug))
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=404, detail="Doctor not found")
    return doctor


def _offered_services(doctor: Doctor, clinicians: list[ClinicStaff]) -> list[str]:
    """Clinic services plus every service a clinician provides (deduplicated)."""
    seen, offered = set(), []
    for service in list(doctor.services or []) + [s for c in clinicians for s in (c.services or [])]:
        if isinstance(service, str) and service.strip() and service.strip().casefold() not in seen:
            seen.add(service.strip().casefold())
            offered.append(service.strip())
    return offered


def _public_clinician(staff: ClinicStaff) -> dict:
    return {
        "id": str(staff.id),
        "name": clinician_display_name(staff),
        "specialty": staff.specialty,
        "services": staff.services or [],
        "photo_url": staff.photo_url,
    }


def _resolve_pool(clinicians: list[ClinicStaff], treatment: str | None, staff_id: UUID | None) -> list[ClinicStaff]:
    eligible = eligible_clinicians(clinicians, treatment)
    if staff_id is None:
        return eligible
    staff = next((s for s in clinicians if s.id == staff_id), None)
    if staff is None:
        raise HTTPException(status_code=404, detail="Clinician not found")
    if staff not in eligible:
        raise HTTPException(
            status_code=422,
            detail=f"{clinician_display_name(staff)} does not provide {treatment}",
        )
    return [staff]


@router.get("/{slug}")
async def get_doctor_profile(
    slug: str,
    db: AsyncSession = Depends(get_db),
):
    """Get a clinic's public profile for the booking page.

    Returns: clinic name, doctor name, specialty, services, address, clinicians.
    No sensitive data exposed (no clinician phone/email).
    """
    doctor = await _doctor_by_slug(db, slug)
    clinicians = await list_clinicians(db, doctor.id)

    return {
        "slug": slug,
        "doctor_name": (doctor.full_name or "").strip(),
        "clinic_name": (doctor.clinic_name or "").strip(),
        "specialty": doctor.specialty.value if doctor.specialty else "General",
        "city": (doctor.city or "").strip(),
        "address": (doctor.clinic_address or "").strip(),
        "services": _offered_services(doctor, clinicians),
        "logo": doctor.clinic_logo,
        "phone": (doctor.phone or "").strip(),
        "clinicians": [_public_clinician(s) for s in clinicians],
    }


@router.get("/{slug}/availability")
async def get_public_availability(
    slug: str,
    target_date: date = Query(..., alias="date"),
    treatment: str | None = Query(None),
    staff_id: UUID | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Get available time slots on a specific date.

    Public endpoint — no auth required. For clinics with clinicians, slots come
    from the clinicians who provide ``treatment`` (or the chosen ``staff_id``);
    each slot lists the ``staff_ids`` free at that time.
    """
    doctor = await _doctor_by_slug(db, slug)
    today = clinic_today()

    # Don't allow booking in the past
    if target_date < today:
        return {"date": target_date.isoformat(), "slots": [], "message": "Cannot book in the past"}

    # Don't allow booking more than 30 days ahead
    if target_date > today + timedelta(days=MAX_DAYS_AHEAD):
        return {"date": target_date.isoformat(), "slots": [], "message": "Cannot book more than 30 days ahead"}

    clinicians = await list_clinicians(db, doctor.id)
    if clinicians:
        pool = _resolve_pool(clinicians, treatment, staff_id)
        engine = BookingEngine(db)
        merged: dict[str, dict] = {}
        for staff in pool:
            busy = await engine.clinician_external_busy(doctor, staff, target_date.isoformat())
            if busy is None:
                continue  # calendar unreadable: fail closed for this clinician
            for slot in await clinician_slots(db, staff, target_date, extra_busy=busy):
                entry = merged.setdefault(slot["time"], {
                    "time": slot["time"], "display": slot["display"], "available": False, "staff_ids": [],
                })
                if slot["available"]:
                    entry["available"] = True
                    entry["staff_ids"].append(slot["staff_id"])
        slots = [merged[k] for k in sorted(merged)]
        response = {
            "date": target_date.isoformat(),
            "doctor_name": (doctor.full_name or "").strip(),
            "clinic_name": (doctor.clinic_name or "").strip(),
            "clinicians": [_public_clinician(s) for s in pool],
            "slots": slots,
            "total_slots": len(slots),
            "available_slots": sum(1 for s in slots if s["available"]),
        }
        if not pool:
            response["message"] = f"No clinician at this clinic provides {treatment}"
        return response

    # ── Single-doctor clinic (no clinician records): clinic-level hours ──

    # Check if it's a Sunday (most Indian clinics closed)
    if target_date.weekday() == 6:
        return {"date": target_date.isoformat(), "slots": [], "message": "Clinic is closed on Sundays"}

    # Get existing appointments for this date
    appt_result = await db.execute(
        select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date == target_date,
                Appointment.status.in_(BLOCKING_STATUSES),
            )
        )
    )
    booked = [
        (a.appointment_time.hour * 60 + a.appointment_time.minute,
         a.appointment_time.hour * 60 + a.appointment_time.minute + a.duration_minutes)
        for a in appt_result.scalars().all()
    ]

    # Generate slots (default: 9 AM to 8 PM, 30-min slots)
    # Saturday: 9 AM to 2 PM
    start_hour = 9
    end_hour = 20 if target_date.weekday() < 5 else 14
    slot_minutes = 30
    now = clinic_now()
    cutoff = now.hour * 60 + now.minute if target_date == now.date() else -1

    slots = []
    current = start_hour * 60
    end = end_hour * 60

    while current + slot_minutes <= end:
        # Don't show past slots for today (clinic timezone, not server timezone)
        if current > cutoff:
            slots.append({
                "time": hhmm(current),
                "display": display_time(current),
                "available": not any(current < b_end and b_start < current + slot_minutes for b_start, b_end in booked),
            })
        current += slot_minutes

    return {
        "date": target_date.isoformat(),
        "doctor_name": (doctor.full_name or "").strip(),
        "clinic_name": (doctor.clinic_name or "").strip(),
        "clinicians": [],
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

    No auth required. Creates the appointment, syncs it to Google Calendar
    (failures are recorded, never lose the booking) and optionally sends an
    email confirmation if patient email is provided.
    """
    doctor = await _doctor_by_slug(db, slug)
    today = clinic_today()

    # Validate date
    if body.date < today:
        raise HTTPException(status_code=400, detail="Cannot book in the past")
    if body.date > today + timedelta(days=MAX_DAYS_AHEAD):
        raise HTTPException(status_code=400, detail="Cannot book more than 30 days ahead")

    # Parse time
    try:
        parts = body.time.split(":")
        appt_time = time_type(int(parts[0]), int(parts[1]))
    except (ValueError, IndexError):
        raise HTTPException(status_code=400, detail="Invalid time format. Use HH:MM")
    slot_start_minutes = appt_time.hour * 60 + appt_time.minute

    clinicians = await list_clinicians(db, doctor.id)

    # Validate treatment is offered by this clinic
    offered_services = _offered_services(doctor, clinicians)
    offered_lower = {s.casefold() for s in offered_services}
    if offered_lower and body.treatment.strip().casefold() not in offered_lower:
        raise HTTPException(
            status_code=422,
            detail=f"This clinic does not offer '{body.treatment}'. Available: {', '.join(offered_services)}",
        )

    engine = BookingEngine(db)
    staff: ClinicStaff | None = None
    if clinicians:
        pool = _resolve_pool(clinicians, body.treatment, body.staff_id)
        if not pool:
            raise HTTPException(status_code=422, detail=f"No clinician at this clinic provides {body.treatment}")
        # "Any available": least-busy free clinician; if none is free, check the
        # first one anyway so the error says why (hours, leave or booked).
        staff = pool[0] if body.staff_id else (
            await pick_clinician(db, pool, body.date, slot_start_minutes) or pool[0]
        )
        busy = await engine.clinician_external_busy(doctor, staff, body.date.isoformat())
        if busy is None:
            raise HTTPException(status_code=503, detail="Could not verify availability. Please try again.")
        await lock_schedule(db, staff.id)
        problem = await slot_error(db, staff, body.date, slot_start_minutes, extra_busy=busy)
        if problem:
            code, message = problem
            if code == "slot_taken":
                raise HTTPException(status_code=409, detail="This time slot is no longer available. Please choose another.")
            raise HTTPException(status_code=409 if code == "time_off" else 400, detail=message)
        duration_minutes = staff.slot_duration_minutes or settings.SLOT_DURATION_MINUTES
    else:
        # Determine slot duration from clinic config (default 30 min)
        duration_minutes = getattr(settings, "SLOT_DURATION_MINUTES", 30)

        # Validate clinic hours: reject slots outside operating hours
        start_hour = 9
        end_hour = 20 if body.date.weekday() < 5 else 14
        slot_end_minutes = slot_start_minutes + duration_minutes
        if slot_start_minutes < start_hour * 60 or slot_end_minutes > end_hour * 60:
            raise HTTPException(status_code=400, detail="Selected time is outside clinic hours")

        # Reject Sundays
        if body.date.weekday() == 6:
            raise HTTPException(status_code=400, detail="Clinic is closed on Sundays")

        now = clinic_now()
        if body.date == now.date() and slot_start_minutes <= now.hour * 60 + now.minute:
            raise HTTPException(status_code=400, detail="Cannot book a time in the past")

        # Serialize bookings for this clinic (Postgres advisory lock), then
        # check for overlapping appointments (not just exact time match).
        await lock_schedule(db, doctor.id)
        existing_result = await db.execute(
            select(Appointment).where(
                and_(
                    Appointment.doctor_id == doctor.id,
                    Appointment.appointment_date == body.date,
                    Appointment.status.in_(BLOCKING_STATUSES),
                )
            )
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
        staff_id=staff.id if staff else None,
        patient_name=body.patient_name,
        patient_phone=body.patient_phone,
        treatment=body.treatment,
        appointment_date=body.date,
        appointment_time=appt_time,
        duration_minutes=duration_minutes,
        status=AppointmentStatus.CONFIRMED,
        calendar_sync_status="pending" if doctor.google_calendar_connected else "not_applicable",
        source=body.source,
        patient_email=body.patient_email,
        notes=f"Booked online | UTM: {body.utm_source or 'direct'} / {body.utm_campaign or 'none'}",
    )
    db.add(appointment)
    try:
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if is_slot_conflict(exc):
            raise HTTPException(status_code=409, detail=SLOT_TAKEN_MESSAGE)
        logger.error("Public booking could not be saved (doctor=%s): %s", doctor.id, type(exc).__name__)
        raise HTTPException(status_code=500, detail="Could not save appointment. Please try again.")

    # Calendar sync — never fails the booking; status is stored for the dashboard.
    try:
        calendar_sync = await engine.sync_calendar(doctor, appointment, staff)
    except Exception as exc:
        calendar_sync = "failed"
        logger.warning("Calendar sync errored for public booking %s: %s", appointment.id, type(exc).__name__)

    practitioner_name = clinician_display_name(staff) if staff else (doctor.full_name or "").strip()

    # Send email confirmation (non-blocking — don't fail the booking)
    email_status = "not_requested"
    if body.patient_email:
        try:
            from app.services.email_service import send_appointment_confirmation
            await send_appointment_confirmation(
                patient_email=body.patient_email,
                patient_name=body.patient_name,
                doctor_name=practitioner_name,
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
                "Email confirmation failed for public booking (doctor=%s): %s",
                doctor.id, type(exc).__name__,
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
            "doctor_name": practitioner_name,
            "staff_id": str(staff.id) if staff else None,
            "specialty": staff.specialty if staff else None,
            "clinic_name": (doctor.clinic_name or "").strip(),
            "treatment": body.treatment,
            "date": body.date.isoformat(),
            "time": body.time,
            "address": (doctor.clinic_address or "").strip(),
            "phone": (doctor.phone or "").strip(),
        },
        "calendar_sync": calendar_sync,
        "email_status": email_status,
    }
