"""Patient management endpoints — patient CRM for clinics.

Every patient interaction (booking, WhatsApp, call, walk-in) creates or updates
a patient record. Doctors can see full patient history, lifetime value, and source.
"""

import csv
import io
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.services.patient_records import find_patient, normalize_phone, same_number

router = APIRouter(prefix="/patients", tags=["patients"])


class PatientCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    phone: str
    email: str | None = None
    source: str = Field(default="Walk-in", max_length=50)
    notes: str | None = None
    tags: list[str] | None = None

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        normalized = normalize_phone(v)
        if normalized is None:
            raise ValueError("Enter a valid phone number")
        return normalized


async def _patient_appointments(db: AsyncSession, doctor_id, patient: Patient) -> list[Appointment]:
    """Appointments for this patient, matched on the phone's last 10 digits so
    bookings saved in another format (e.g. without +91) are still linked."""
    digits = "".join(ch for ch in patient.phone if ch.isdigit())
    rows = await db.scalars(
        select(Appointment).where(
            and_(Appointment.doctor_id == doctor_id, Appointment.patient_phone.contains(digits[-10:]))
        ).order_by(Appointment.appointment_date.desc())
    )
    return [a for a in rows if same_number(a.patient_phone, patient.phone)]


class PatientUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    notes: str | None = None
    tags: list[str] | None = None


@router.get("/")
async def list_patients(
    search: str | None = None,
    source: str | None = None,
    sort_by: str = "last_visit",  # last_visit, revenue, name, visits
    limit: int = Query(50, le=200),
    offset: int = Query(0, ge=0),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List patients with search, filter, and sort."""
    query = select(Patient).where(Patient.doctor_id == doctor.id)

    if search:
        query = query.where(
            or_(
                Patient.name.ilike(f"%{search}%"),
                Patient.phone.ilike(f"%{search}%"),
                Patient.email.ilike(f"%{search}%"),
            )
        )
    if source:
        query = query.where(Patient.source == source)

    # Sorting
    if sort_by == "revenue":
        query = query.order_by(Patient.total_revenue.desc())
    elif sort_by == "visits":
        query = query.order_by(Patient.total_visits.desc())
    elif sort_by == "name":
        query = query.order_by(Patient.name.asc())
    else:
        query = query.order_by(Patient.last_visit_date.desc().nullslast())

    total_result = await db.execute(
        select(func.count()).select_from(Patient).where(Patient.doctor_id == doctor.id)
    )
    total = total_result.scalar() or 0

    query = query.limit(limit).offset(offset)
    result = await db.execute(query)
    patients = result.scalars().all()

    return {
        "patients": [_serialize_patient(p) for p in patients],
        "total": total,
        "count": len(patients),
    }


@router.get("/stats")
async def patient_stats(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Lifetime patient statistics for this clinic.

    Visits and revenue are derived from appointment rows (attended visits and
    their recorded revenue_amount), matched to patients by phone. The
    patients.total_visits/total_revenue columns are not maintained by any
    workflow, so they are not used.
    """
    patients = (await db.execute(
        select(Patient.name, Patient.phone, Patient.source).where(Patient.doctor_id == doctor.id)
    )).all()

    attended = (await db.execute(
        select(Appointment.patient_phone, Appointment.revenue_amount).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.status == AppointmentStatus.ATTENDED,
            )
        )
    )).all()

    visits_by_phone: dict[str, int] = {}
    revenue_by_phone: dict[str, float] = {}
    revenue_recorded_count = 0
    for phone, revenue in attended:
        visits_by_phone[phone] = visits_by_phone.get(phone, 0) + 1
        if revenue is not None:
            revenue_by_phone[phone] = revenue_by_phone.get(phone, 0.0) + revenue
            revenue_recorded_count += 1

    total = len(patients)
    total_revenue = round(sum(revenue_by_phone.values()), 2)
    total_visits = len(attended)

    by_source: dict[str, int] = {}
    for p in patients:
        by_source[p.source] = by_source.get(p.source, 0) + 1

    ranked = sorted(patients, key=lambda p: revenue_by_phone.get(p.phone, 0.0), reverse=True)
    top_patients = [
        {
            "name": p.name,
            "revenue": round(revenue_by_phone.get(p.phone, 0.0), 2),
            "visits": visits_by_phone.get(p.phone, 0),
        }
        for p in ranked[:5]
        if revenue_by_phone.get(p.phone, 0.0) > 0
    ]

    return {
        "scope": "lifetime",
        "total_patients": total,
        "attended_visits": total_visits,
        "total_revenue": total_revenue,
        "revenue_source": "appointments.revenue_amount",
        "revenue_recorded_count": revenue_recorded_count,
        "attended_without_revenue": total_visits - revenue_recorded_count,
        "avg_visits_per_patient": round(total_visits / total, 1) if total else None,
        "avg_revenue_per_patient": round(total_revenue / total) if total else None,
        "by_source": by_source,
        "top_patients": top_patients,
    }


@router.get("/export")
async def export_patients(
    format: str = Query("csv", pattern="^(csv|json)$"),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Export all patients as CSV or JSON."""
    result = await db.execute(
        select(Patient).where(Patient.doctor_id == doctor.id).order_by(Patient.name)
    )
    patients = result.scalars().all()

    if format == "json":
        return {"patients": [_serialize_patient(p) for p in patients]}

    # CSV export
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Name", "Phone", "Email", "Source", "Total Visits", "Total Revenue (₹)",
                      "Last Visit", "Treatments", "Tags", "Notes"])
    for p in patients:
        writer.writerow([
            p.name, p.phone, p.email or "", p.source, p.total_visits,
            p.total_revenue, p.last_visit_date.strftime("%Y-%m-%d") if p.last_visit_date else "",
            ", ".join(p.treatments or []), ", ".join(p.tags or []), p.notes or "",
        ])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=patients_{datetime.now().strftime('%Y%m%d')}.csv"},
    )


@router.post("/")
async def create_patient(
    body: PatientCreate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Create a new patient record."""
    # Check if patient with this phone already exists
    existing = await find_patient(db, doctor.id, body.phone)
    if existing is not None:
        raise HTTPException(status_code=400, detail="Patient with this phone number already exists")

    patient = Patient(
        doctor_id=doctor.id,
        name=body.name,
        phone=body.phone,
        email=body.email,
        source=body.source,
        notes=body.notes,
        tags=body.tags or [],
    )
    db.add(patient)
    await db.commit()
    return {"message": "Patient created", "patient": _serialize_patient(patient)}


@router.get("/{patient_id}")
async def get_patient(
    patient_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get a patient's full profile with appointment history."""
    result = await db.execute(
        select(Patient).where(
            and_(Patient.id == patient_id, Patient.doctor_id == doctor.id)
        )
    )
    patient = result.scalar_one_or_none()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    # Get appointment history
    appointments = await _patient_appointments(db, doctor.id, patient)

    return {
        **_serialize_patient(patient),
        "appointments": [
            {
                "id": str(a.id),
                "date": a.appointment_date.isoformat(),
                "time": a.appointment_time.strftime("%H:%M"),
                "treatment": a.treatment,
                "status": a.status.value,
                "revenue": getattr(a, "revenue_amount", None),
                "notes": a.notes,
            }
            for a in appointments
        ],
    }


@router.put("/{patient_id}")
async def update_patient(
    patient_id: UUID,
    body: PatientUpdate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Update patient details."""
    result = await db.execute(
        select(Patient).where(
            and_(Patient.id == patient_id, Patient.doctor_id == doctor.id)
        )
    )
    patient = result.scalar_one_or_none()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(patient, field, value)

    await db.commit()
    return {"message": "Patient updated", "patient": _serialize_patient(patient)}


@router.get("/{patient_id}/appointments/export")
async def export_patient_appointments(
    patient_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Export a single patient's appointment history as CSV."""
    result = await db.execute(
        select(Patient).where(
            and_(Patient.id == patient_id, Patient.doctor_id == doctor.id)
        )
    )
    patient = result.scalar_one_or_none()
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")

    appointments = await _patient_appointments(db, doctor.id, patient)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Date", "Time", "Treatment", "Status", "Revenue (₹)", "Notes"])
    for a in appointments:
        writer.writerow([
            a.appointment_date.isoformat(), a.appointment_time.strftime("%H:%M"),
            a.treatment, a.status.value, getattr(a, "revenue_amount", "") or "",
            a.notes or "",
        ])

    output.seek(0)
    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={patient.name.replace(' ', '_')}_appointments.csv"},
    )


def _serialize_patient(p: Patient) -> dict:
    return {
        "id": str(p.id),
        "name": p.name,
        "phone": p.phone,
        "email": p.email,
        "source": p.source,
        "total_visits": p.total_visits,
        "total_revenue": p.total_revenue,
        "total_no_shows": p.total_no_shows,
        "first_visit_date": p.first_visit_date.isoformat() if p.first_visit_date else None,
        "last_visit_date": p.last_visit_date.isoformat() if p.last_visit_date else None,
        "treatments": p.treatments or [],
        "tags": p.tags or [],
        "notes": p.notes,
        "created_at": p.created_at.isoformat(),
    }
