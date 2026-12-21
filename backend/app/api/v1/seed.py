"""Retired synthetic initialization endpoint and read-only clinic counts.

The legacy POST intentionally remains available as HTTP 410 so older clients
cannot accidentally create fake patients, campaigns, appointments or revenue.
Only actual persisted rows are counted; existing records are never changed.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.campaign import Campaign
from app.models.conversation import Appointment
from app.models.doctor import Doctor
from app.models.patient import Patient

router = APIRouter(prefix="/seed", tags=["seed"])


@router.post("/initialize")
async def initialize_clinic_data(
    doctor: Doctor = Depends(get_current_doctor),
):
    """Reject the obsolete synthetic initializer in every environment."""
    raise HTTPException(status_code=410, detail="Synthetic clinic initialization is disabled")


@router.get("/status")
async def seed_status(
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Check if clinic data has been initialized."""

    # One statement snapshot even during concurrent imports.
    counts = select(*(
        select(func.count(model.id)).where(model.doctor_id == doctor.id).scalar_subquery()
        for model in (Patient, Campaign, Appointment)
    ))
    patient_count, campaign_count, appt_count = (await db.execute(counts)).one()

    return {
        "initialized": patient_count >= 10,  # Legacy volume flag, not proof of origin.
        "provenance": "unverified",
        "synthetic_initialization_enabled": False,
        "patients": patient_count,
        "campaigns": campaign_count,
        "appointments": appt_count,
        "doctor": doctor.full_name,
        "clinic": doctor.clinic_name,
    }
