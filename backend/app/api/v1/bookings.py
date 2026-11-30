"""Direct booking API — for dashboard manual bookings and external integrations."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.doctor import Doctor
from app.services.booking_engine import BookingEngine

router = APIRouter(prefix="/bookings", tags=["bookings"])

# Engine error codes -> HTTP status
_STATUS = {
    "slot_taken": 409,
    "slot_unavailable": 409,
    "time_off": 409,
    "not_found": 404,
    "clinician_not_found": 404,
    "treatment_not_offered": 422,
    "calendar_unavailable": 503,
}


def _raise_for(result: dict) -> None:
    if not result.get("success"):
        code = result.get("error_code", "")
        raise HTTPException(status_code=_STATUS.get(code, 400), detail=result.get("error", "Booking failed"))


class BookingRequest(BaseModel):
    patient_name: str
    patient_phone: str
    treatment: str
    date: str  # YYYY-MM-DD
    time: str  # HH:MM
    source: str = "dashboard"
    staff_id: UUID | None = None  # omit to route the treatment to a clinician who provides it


class AvailabilityRequest(BaseModel):
    date: str  # YYYY-MM-DD
    preferred_time: str | None = None  # "morning", "afternoon", "evening", or "HH:MM"
    treatment: str | None = None
    staff_id: UUID | None = None


class RescheduleRequest(BaseModel):
    new_date: str
    new_time: str
    staff_id: UUID | None = None  # move to another clinician (defaults to the current one)


@router.post("/check-availability")
async def check_availability(
    body: AvailabilityRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Check available slots for a given date (per clinician when the clinic has several).

    Used by the dashboard and landing page to show time slots.
    """
    engine = BookingEngine(db)
    return await engine.check_availability(
        doctor, body.date, body.preferred_time, treatment=body.treatment, staff_id=body.staff_id,
    )


@router.post("/book")
async def book_appointment(
    body: BookingRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Book an appointment manually from the dashboard.

    Triggers the full flow: calendar event, patient WhatsApp confirmation,
    doctor notification, conversion tracking.
    """
    engine = BookingEngine(db)
    result = await engine.book_appointment(
        doctor=doctor,
        patient_name=body.patient_name,
        patient_phone=body.patient_phone,
        treatment=body.treatment,
        appointment_date=body.date,
        appointment_time=body.time,
        source=body.source,
        staff_id=body.staff_id,
    )
    _raise_for(result)
    return result


@router.post("/{appointment_id}/cancel")
async def cancel_booking(
    appointment_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Cancel an appointment — notifies both patient and doctor."""
    engine = BookingEngine(db)
    result = await engine.cancel_appointment(appointment_id, doctor, cancelled_by="doctor")
    _raise_for(result)
    return result


@router.post("/{appointment_id}/reschedule")
async def reschedule_booking(
    appointment_id: UUID,
    body: RescheduleRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Reschedule an appointment — books the new slot first, then releases the old one."""
    engine = BookingEngine(db)
    result = await engine.reschedule_appointment(
        appointment_id, doctor, body.new_date, body.new_time, staff_id=body.staff_id,
    )
    _raise_for(result)
    return result


@router.post("/{appointment_id}/calendar-sync")
async def retry_calendar_sync(
    appointment_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Retry a Google Calendar sync that failed (create, or delete after cancel)."""
    engine = BookingEngine(db)
    result = await engine.retry_calendar_sync(appointment_id, doctor)
    _raise_for(result)
    return result
