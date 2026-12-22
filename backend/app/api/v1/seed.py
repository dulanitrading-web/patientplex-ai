"""Retired synthetic initialization and read-only clinic counts."""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.conversation import Appointment, AppointmentStatus, Conversation, ConversationStatus
from app.models.doctor import Doctor
from app.models.patient import Patient

router = APIRouter(prefix="/seed", tags=["seed"])


@router.post("/initialize")
async def initialize_clinic_data(
    doctor: Doctor = Depends(get_current_doctor),
):
    raise HTTPException(status_code=410, detail="Synthetic clinic initialization is disabled")


@router.get("/status")
async def seed_status(
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Report scoped inventory, not proof of provenance."""

    doctor_id = getattr(doctor, "id", None)
    if doctor_id is None or isinstance(doctor_id, bool) or not str(doctor_id).strip():
        raise HTTPException(status_code=403, detail="Clinic identity required")

    patient_count = (await db.execute(
        select(func.count(Patient.id)).where(Patient.doctor_id == doctor_id)
    )).scalar() or 0

    campaign_count = (await db.execute(
        select(func.count(Campaign.id)).where(Campaign.doctor_id == doctor_id)
    )).scalar() or 0

    appt_count = (await db.execute(
        select(func.count(Appointment.id)).where(Appointment.doctor_id == doctor_id)
    )).scalar() or 0

    return {
        "initialized": False,  # Retired seed operation; inventory cannot prove origin.
        "reconciliation_status": "unverified",
        "patients": patient_count,
        "campaigns": campaign_count,
        "appointments": appt_count,
        "doctor": doctor.full_name,
        "clinic": doctor.clinic_name,
    }
