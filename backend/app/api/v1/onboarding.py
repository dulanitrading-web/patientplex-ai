"""Onboarding wizard endpoints.

Guides the doctor through four steps (specialty, address, budget, WhatsApp)
plus Google Calendar OAuth integration.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy import func, select

from app.api.v1.auth import get_current_doctor
from app.api.v1.integrations import _create_oauth_state, _verify_oauth_state
from app.db.session import get_db
from app.models.clinic_staff import ClinicStaff
from app.models.doctor import Doctor
from app.schemas.doctor import (
    DoctorOnboardingStep1,
    DoctorOnboardingStep2,
    DoctorOnboardingStep3,
    DoctorOnboardingStep4,
    DoctorResponse,
    OnboardingStatusResponse,
)
from app.schemas.specialty import SPECIALTY_CONFIGS
from app.services.google_calendar import google_calendar_service
from app.services.landing_page_generator import unique_slug

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/onboarding", tags=["onboarding"])


# ---------------------------------------------------------------------------
# Specialty catalogue
# ---------------------------------------------------------------------------


SPECIALTY_ICON_MAP = {
    "DENTIST": "smile", "DERMATOLOGIST": "sparkle", "ORTHOPEDIC": "bone",
    "OPHTHALMOLOGIST": "eye", "PEDIATRICIAN": "baby", "ENT": "ear",
    "SURGEON": "scissors", "GENERAL_PHYSICIAN": "activity",
    "GYNECOLOGIST": "heart", "OTHER": "activity",
}

SPECIALTY_DISPLAY_NAME = {
    "DENTIST": "Dentist", "DERMATOLOGIST": "Dermatologist", "ORTHOPEDIC": "Orthopedic",
    "OPHTHALMOLOGIST": "Eye Specialist", "PEDIATRICIAN": "Pediatrician", "ENT": "ENT Specialist",
    "SURGEON": "Plastic Surgeon", "GENERAL_PHYSICIAN": "General Physician",
    "GYNECOLOGIST": "Gynecologist", "OTHER": "Other",
}


@router.get("/specialties")
async def list_specialties() -> list[dict]:
    """Return all supported specialties with their default services and keywords.

    This endpoint is public so the frontend can pre-populate the selection UI
    before the doctor reaches that onboarding step.
    """
    return [
        {
            "id": cfg.specialty.lower(),
            "name": SPECIALTY_DISPLAY_NAME.get(cfg.specialty, cfg.specialty),
            "icon": SPECIALTY_ICON_MAP.get(cfg.specialty, "activity"),
            "specialty": cfg.specialty,
            "default_services": cfg.default_services,
            "default_keywords": cfg.default_keywords,
        }
        for cfg in SPECIALTY_CONFIGS.values()
    ]


# ---------------------------------------------------------------------------
# Onboarding steps
# ---------------------------------------------------------------------------


@router.put("/step1", response_model=DoctorResponse)
async def onboarding_step1(
    body: DoctorOnboardingStep1,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> DoctorResponse:
    """Step 1: save specialty, services, and clinic name."""
    doctor.specialty = body.specialty
    doctor.services = body.services
    if body.clinic_name:
        doctor.clinic_name = body.clinic_name
    if doctor.onboarding_step < 2:
        doctor.onboarding_step = 2

    # Auto-generate a subdomain slug from the doctor's name
    if not doctor.subdomain_slug:
        slug = doctor.full_name.lower().replace(" ", "-").replace(".", "")
        doctor.subdomain_slug = await unique_slug(db, slug, doctor.id)

    await db.commit()
    await db.refresh(doctor)
    return DoctorResponse.model_validate(doctor)


@router.put("/step2", response_model=DoctorResponse)
async def onboarding_step2(
    body: DoctorOnboardingStep2,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> DoctorResponse:
    """Step 2: save clinic address and geo-targeting configuration."""
    if body.clinic_name:
        doctor.clinic_name = body.clinic_name
    doctor.clinic_address = body.clinic_address
    doctor.city = body.city
    doctor.state = body.state
    doctor.pincode = body.pincode
    doctor.geo_radius_km = body.geo_radius_km
    if doctor.onboarding_step < 3:
        doctor.onboarding_step = 3

    await db.commit()
    await db.refresh(doctor)
    return DoctorResponse.model_validate(doctor)


@router.put("/step3", response_model=DoctorResponse)
async def onboarding_step3(
    body: DoctorOnboardingStep3,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> DoctorResponse:
    """Step 3: save monthly advertising budget."""
    doctor.monthly_budget = body.monthly_budget
    doctor.currency = body.currency
    if doctor.onboarding_step < 4:
        doctor.onboarding_step = 4

    await db.commit()
    await db.refresh(doctor)
    return DoctorResponse.model_validate(doctor)


@router.put("/step4", response_model=DoctorResponse)
async def onboarding_step4(
    body: DoctorOnboardingStep4,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> DoctorResponse:
    """Step 4: save WhatsApp number for patient notifications."""
    doctor.whatsapp_number = body.whatsapp_number
    if doctor.onboarding_step < 5:
        doctor.onboarding_step = 5

    await db.commit()
    await db.refresh(doctor)
    return DoctorResponse.model_validate(doctor)


# ---------------------------------------------------------------------------
# Google Calendar OAuth
# ---------------------------------------------------------------------------


@router.get("/google-calendar/connect")
async def google_calendar_connect(
    doctor: Doctor = Depends(get_current_doctor),
) -> dict:
    """Return the Google OAuth consent URL for calendar access.

    The frontend should redirect the doctor to this URL.
    """
    state = _create_oauth_state("google_calendar", str(doctor.id))
    auth_url = await google_calendar_service.get_auth_url(str(doctor.id), state=state)
    return {"auth_url": auth_url}


@router.get("/google-calendar/callback")
async def google_calendar_callback(
    code: str = Query(...),
    state: str = Query(...),
    db: AsyncSession = Depends(get_db),
) -> RedirectResponse:
    """Handle the Google OAuth callback.

    Exchanges the authorization code for tokens, stores them against the
    doctor record, and redirects to the frontend onboarding page.
    """
    # The state must be our signed token: a raw doctor id would let anyone link
    # their own Google account (and receive appointment data) to another clinic.
    doctor_id = _verify_oauth_state(state, "google_calendar")
    try:
        result = await google_calendar_service.handle_callback(
            code=code, doctor_id=doctor_id, db=db
        )
    except Exception:
        logger.warning("Google Calendar OAuth callback failed", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Failed to connect Google Calendar",
        )

    # Redirect back to the frontend (settings if onboarding done, otherwise onboarding)
    return RedirectResponse(url="https://patientplex-ai.vercel.app/dashboard/settings?calendar=connected")


# ---------------------------------------------------------------------------
# Status and completion
# ---------------------------------------------------------------------------


@router.get("/status", response_model=OnboardingStatusResponse)
async def onboarding_status(
    doctor: Doctor = Depends(get_current_doctor),
) -> OnboardingStatusResponse:
    """Return the current onboarding progress for the authenticated doctor."""
    return OnboardingStatusResponse(
        current_step=doctor.onboarding_step,
        onboarding_completed=doctor.onboarding_completed,
        steps={
            "step1_specialty": doctor.specialty is not None,
            "step2_address": doctor.clinic_address is not None,
            "step3_budget": doctor.monthly_budget > 0,
            "step4_whatsapp": doctor.whatsapp_number is not None,
            "google_calendar": doctor.google_calendar_connected,
        },
    )


@router.post("/complete", response_model=DoctorResponse)
async def complete_onboarding(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> DoctorResponse:
    """Mark onboarding as complete.

    Validates that all required steps have been filled in. Google Calendar
    connection is recommended but not mandatory.

    Raises 400 if any required step is incomplete.
    """
    missing: list[str] = []
    if doctor.specialty is None:
        missing.append("specialty (step 1)")
    if doctor.clinic_address is None:
        missing.append("clinic address (step 2)")
    if doctor.monthly_budget <= 0:
        missing.append("monthly budget (step 3)")
    if doctor.whatsapp_number is None:
        missing.append("WhatsApp number (step 4)")

    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Incomplete onboarding. Missing: {', '.join(missing)}",
        )

    doctor.onboarding_completed = True
    await db.commit()
    await db.refresh(doctor)
    return DoctorResponse.model_validate(doctor)


# ---------------------------------------------------------------------------
# Setup status — checklist for onboarding-to-first-value
# ---------------------------------------------------------------------------


@router.get("/setup-status")
async def setup_status(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return the setup checklist status for the authenticated doctor.

    Each flag checks real data so the frontend can show accurate progress.
    All queries are scoped to the authenticated doctor's doctor_id.
    """
    account_created = True
    profile_completed = bool(doctor.onboarding_completed)
    whatsapp_connected = bool(doctor.whatsapp_verified)
    calendar_connected = bool(doctor.google_calendar_connected)
    treatments_added = bool(doctor.services and len(doctor.services) > 0)

    # Check if any active staff members exist for this clinic
    staff_count_result = await db.execute(
        select(func.count(ClinicStaff.id)).where(
            ClinicStaff.doctor_id == doctor.id,
            ClinicStaff.is_active.is_(True),
        )
    )
    staff_count = staff_count_result.scalar() or 0
    staff_added = staff_count > 0

    steps = [
        account_created,
        profile_completed,
        whatsapp_connected,
        calendar_connected,
        treatments_added,
        staff_added,
    ]
    completed_steps = sum(1 for s in steps if s)

    return {
        "account_created": account_created,
        "profile_completed": profile_completed,
        "whatsapp_connected": whatsapp_connected,
        "calendar_connected": calendar_connected,
        "treatments_added": treatments_added,
        "staff_added": staff_added,
        "completed_steps": completed_steps,
        "total_steps": 6,
    }
