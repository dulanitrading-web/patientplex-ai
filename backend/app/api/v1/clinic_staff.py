"""Clinic staff management — multiple doctors per clinic.

Endpoints:
- GET /staff — list all staff members
- POST /staff — add a new staff member
- PUT /staff/{id} — update a staff member (services, weekly schedule, time off, ...)
- DELETE /staff/{id} — deactivate a staff member
- GET /staff/{id}/availability — get available slots for a staff member on a date
- GET /staff/calendar — combined calendar view for all staff
- GET /staff/route — which clinicians provide a treatment and how free they are

Availability rules (hours, time off, bookings, clinic timezone) live in
app.services.scheduling and are shared with every booking path.
"""

from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.clinic_staff import ClinicStaff, StaffRole
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.services.scheduling import (
    clinic_today, clinician_slots, default_weekly_schedule, eligible_clinicians,
    list_clinicians, minutes,
)

router = APIRouter(prefix="/staff", tags=["clinic-staff"])

Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _check_hhmm(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        minutes(value)
    except (ValueError, AttributeError):
        raise ValueError("time must be HH:MM (24h)")
    return value.strip()[:5]


# ─── Schemas ───

class DayHours(BaseModel):
    start: str
    end: str

    @field_validator("start", "end")
    @classmethod
    def check_hhmm(cls, value):
        return _check_hhmm(value)

    @model_validator(mode="after")
    def check_order(self):
        if minutes(self.start) >= minutes(self.end):
            raise ValueError("start must be before end")
        return self


class TimeOffEntry(BaseModel):
    start_date: date
    end_date: date | None = None
    start_time: str | None = None
    end_time: str | None = None
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("start_time", "end_time")
    @classmethod
    def check_hhmm(cls, value):
        return _check_hhmm(value)

    @model_validator(mode="after")
    def check_order(self):
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date must not be before start_date")
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("give both start_time and end_time, or neither for whole days")
        if self.start_time and minutes(self.start_time) >= minutes(self.end_time):
            raise ValueError("start_time must be before end_time")
        return self


class StaffCreate(BaseModel):
    full_name: str
    title: str = "Dr."
    specialty: str
    role: StaffRole = StaffRole.DOCTOR
    phone: str | None = None
    email: str | None = None
    services: list[str] | None = None
    weekly_schedule: dict[Weekday, DayHours | None] | None = None
    time_off: list[TimeOffEntry] | None = None
    slot_duration_minutes: int = Field(default=30, ge=5, le=480)
    max_patients_per_day: int = 20
    calendar_color: str = "#10b981"


class StaffUpdate(BaseModel):
    full_name: str | None = None
    title: str | None = None
    specialty: str | None = None
    role: StaffRole | None = None
    phone: str | None = None
    email: str | None = None
    services: list[str] | None = None
    weekly_schedule: dict[Weekday, DayHours | None] | None = None
    time_off: list[TimeOffEntry] | None = None
    slot_duration_minutes: int | None = Field(default=None, ge=5, le=480)
    max_patients_per_day: int | None = None
    calendar_color: str | None = None
    is_active: bool | None = None
    display_order: int | None = None


def _json_fields(body: BaseModel, fields: dict) -> dict:
    """Store schedule/time off as plain JSON (dates as ISO strings, no nulls)."""
    dumped = body.model_dump(mode="json", exclude_unset=True, exclude_none=False)
    for key in ("weekly_schedule", "time_off"):
        if key in fields and fields[key] is not None:
            value = dumped[key]
            if key == "time_off":
                value = [{k: v for k, v in entry.items() if v is not None} for entry in value]
            fields[key] = value
    return fields


# ─── Endpoints ───

@router.get("/")
async def list_staff(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List all staff members for this clinic."""
    result = await db.execute(
        select(ClinicStaff)
        .where(ClinicStaff.doctor_id == doctor.id)
        .order_by(ClinicStaff.display_order, ClinicStaff.full_name)
    )
    staff = result.scalars().all()

    # If no staff exist yet, auto-create the owner as the first staff member
    if not staff:
        owner_staff = ClinicStaff(
            doctor_id=doctor.id,
            full_name=doctor.full_name,
            title="Dr.",
            specialty=doctor.specialty.value if doctor.specialty else "General",
            role=StaffRole.OWNER,
            phone=doctor.phone,
            email=doctor.email,
            services=doctor.services,
            google_calendar_id=doctor.google_calendar_id,
            google_calendar_connected=doctor.google_calendar_connected,
            calendar_color="#10b981",
        )
        db.add(owner_staff)
        await db.commit()
        staff = [owner_staff]

    return {
        "staff": [_serialize_staff(s) for s in staff],
        "count": len(staff),
    }


@router.post("/")
async def add_staff(
    body: StaffCreate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Add a new staff member to this clinic."""
    # Count existing staff
    result = await db.execute(
        select(ClinicStaff).where(ClinicStaff.doctor_id == doctor.id)
    )
    existing = result.scalars().all()
    if len(existing) >= 15:
        raise HTTPException(status_code=400, detail="Maximum 15 staff members per clinic")

    fields = _json_fields(body, body.model_dump())
    staff = ClinicStaff(
        doctor_id=doctor.id,
        full_name=body.full_name,
        title=body.title,
        specialty=body.specialty,
        role=body.role,
        phone=body.phone,
        email=body.email,
        services=body.services,
        # An explicit None used to bypass the model default and store a null
        # schedule, which made the clinician unbookable on every day.
        weekly_schedule=fields["weekly_schedule"] if body.weekly_schedule is not None else default_weekly_schedule(),
        time_off=fields["time_off"],
        slot_duration_minutes=body.slot_duration_minutes,
        max_patients_per_day=body.max_patients_per_day,
        calendar_color=body.calendar_color,
        display_order=len(existing),
    )
    db.add(staff)
    await db.commit()

    return {"message": "Staff member added", "staff": _serialize_staff(staff)}


@router.put("/{staff_id}")
async def update_staff(
    staff_id: UUID,
    body: StaffUpdate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Update a staff member's details, services, weekly schedule or time off."""
    result = await db.execute(
        select(ClinicStaff).where(
            and_(ClinicStaff.id == staff_id, ClinicStaff.doctor_id == doctor.id)
        )
    )
    staff = result.scalar_one_or_none()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff member not found")

    for field, value in _json_fields(body, body.model_dump(exclude_unset=True)).items():
        setattr(staff, field, value)

    await db.commit()
    return {"message": "Staff updated", "staff": _serialize_staff(staff)}


@router.delete("/{staff_id}")
async def deactivate_staff(
    staff_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Deactivate a staff member (doesn't delete — preserves appointment history)."""
    result = await db.execute(
        select(ClinicStaff).where(
            and_(ClinicStaff.id == staff_id, ClinicStaff.doctor_id == doctor.id)
        )
    )
    staff = result.scalar_one_or_none()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff member not found")

    if staff.role == StaffRole.OWNER:
        raise HTTPException(status_code=400, detail="Cannot deactivate the clinic owner")

    staff.is_active = False
    await db.commit()
    upcoming = await db.scalar(select(func.count(Appointment.id)).where(
        Appointment.doctor_id == doctor.id,
        Appointment.staff_id == staff.id,
        Appointment.appointment_date >= clinic_today(),
        Appointment.status.in_([AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED]),
    ))
    return {
        "message": f"{staff.full_name} deactivated",
        # These still need to be rescheduled to another clinician or cancelled.
        "upcoming_appointments": upcoming or 0,
    }


@router.get("/{staff_id}/availability")
async def get_staff_availability(
    staff_id: UUID,
    target_date: date = Query(..., alias="date"),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get time slots for a specific staff member on a date.

    Applies their weekly schedule (clinic default if unset), time off, and
    overlapping appointments; past slots today (clinic timezone) are omitted.
    """
    result = await db.execute(
        select(ClinicStaff).where(
            and_(ClinicStaff.id == staff_id, ClinicStaff.doctor_id == doctor.id)
        )
    )
    staff = result.scalar_one_or_none()
    if not staff:
        raise HTTPException(status_code=404, detail="Staff member not found")

    slots = [
        {"time": s["time"], "available": s["available"]}
        for s in await clinician_slots(db, staff, target_date)
    ]
    response = {
        "date": target_date.isoformat(),
        "staff_id": str(staff_id),
        "staff_name": staff.full_name,
        "slots": slots,
        "total": len(slots),
        "available": sum(1 for s in slots if s["available"]),
    }
    if not slots:
        response["message"] = f"{staff.full_name} has no bookable time on {target_date.strftime('%A')}"
    return response


@router.get("/calendar")
async def combined_calendar(
    date_from: date | None = None,
    date_to: date | None = None,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Combined calendar view — all staff members' appointments for a date range.

    Returns appointments grouped by staff member, used to render the multi-doctor
    calendar view in the dashboard.
    """
    if not date_from:
        # Default to current week (Monday to Sunday), clinic timezone
        today = clinic_today()
        weekday = today.weekday()
        date_from = today - timedelta(days=weekday)
    if not date_to:
        date_to = date_from + timedelta(days=6)

    # Get all active staff
    staff_result = await db.execute(
        select(ClinicStaff).where(
            and_(ClinicStaff.doctor_id == doctor.id, ClinicStaff.is_active == True)
        ).order_by(ClinicStaff.display_order)
    )
    staff_members = staff_result.scalars().all()

    # Get all appointments in the date range
    appt_result = await db.execute(
        select(Appointment).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date >= date_from,
                Appointment.appointment_date <= date_to,
            )
        ).order_by(Appointment.appointment_date, Appointment.appointment_time)
    )
    appointments = appt_result.scalars().all()

    # Group appointments by staff_id
    appts_by_staff: dict[str, list] = {}
    unassigned = []
    for a in appointments:
        sid = str(a.staff_id) if a.staff_id else None
        if sid:
            if sid not in appts_by_staff:
                appts_by_staff[sid] = []
            appts_by_staff[sid].append(_serialize_appointment_mini(a))
        else:
            unassigned.append(_serialize_appointment_mini(a))

    return {
        "date_from": date_from.isoformat(),
        "date_to": date_to.isoformat(),
        "staff": [
            {
                **_serialize_staff(s),
                "appointments": appts_by_staff.get(str(s.id), []),
            }
            for s in staff_members
        ],
        "unassigned_appointments": unassigned,
    }


@router.get("/route")
async def route_patient(
    treatment: str = Query(...),
    target_date: date = Query(..., alias="date"),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Smart routing — find the best available staff for a treatment on a date.

    Logic:
    1. Clinicians whose services list the treatment (generalists with no
       services configured only when nobody lists it)
    2. For each, compute real open slots (hours, time off, bookings)
    3. Return staff sorted by availability (most open slots first)
    """
    matching = eligible_clinicians(await list_clinicians(db, doctor.id), treatment)

    if not matching:
        return {
            "treatment": treatment,
            "date": target_date.isoformat(),
            "options": [],
            "message": f"No staff member handles '{treatment}'. Add this service to a staff member's profile.",
        }

    options = []
    for s in matching:
        slots = await clinician_slots(db, s, target_date)
        available_slots = sum(1 for slot in slots if slot["available"])
        if available_slots > 0:
            options.append({
                "staff_id": str(s.id),
                "staff_name": s.full_name,
                "specialty": s.specialty,
                "available_slots": available_slots,
                "total_slots": len(slots),
                "first_available": next(slot["time"] for slot in slots if slot["available"]),
                "calendar_color": s.calendar_color,
            })

    # Sort by most available first
    options.sort(key=lambda x: x["available_slots"], reverse=True)

    return {
        "treatment": treatment,
        "date": target_date.isoformat(),
        "options": options,
    }


# ─── Helpers ───

def _serialize_staff(s: ClinicStaff) -> dict:
    return {
        "id": str(s.id),
        "full_name": s.full_name,
        "title": s.title,
        "specialty": s.specialty,
        "role": s.role.value,
        "phone": s.phone,
        "email": s.email,
        "services": s.services or [],
        "weekly_schedule": s.weekly_schedule if s.weekly_schedule is not None else default_weekly_schedule(),
        "time_off": s.time_off or [],
        "slot_duration_minutes": s.slot_duration_minutes,
        "max_patients_per_day": s.max_patients_per_day,
        "calendar_color": s.calendar_color,
        "is_active": s.is_active,
        "display_order": s.display_order,
        "google_calendar_connected": s.google_calendar_connected,
    }


def _serialize_appointment_mini(a: Appointment) -> dict:
    return {
        "id": str(a.id),
        "patient_name": a.patient_name,
        "treatment": a.treatment,
        "date": a.appointment_date.isoformat(),
        "time": a.appointment_time.strftime("%H:%M"),
        "duration_minutes": a.duration_minutes,
        "status": a.status.value,
        "staff_id": str(a.staff_id) if a.staff_id else None,
        "calendar_sync_status": a.calendar_sync_status,
    }
