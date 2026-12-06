"""Conversion tracking and funnel analytics endpoints."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.doctor import Doctor
from app.services.conversion_tracker import ConversionTracker

router = APIRouter(prefix="/conversions", tags=["conversions"])


@router.get("/funnel")
async def get_funnel(
    days: int = Query(30, ge=7, le=365),
    source_channel: str | None = None,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Full-funnel conversion analytics.

    Shows count at each stage from ad click to treatment accepted,
    with conversion rates between stages.
    """
    tracker = ConversionTracker(db)
    return await tracker.get_funnel_stats(doctor.id, days, source_channel)


@router.get("/attribution")
async def get_attribution(
    days: int = Query(30, ge=7, le=365),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Source attribution — which channels drive the most patients.

    Breaks down conversions by Google Ads, Meta, organic, calls, etc.
    """
    tracker = ConversionTracker(db)
    return await tracker.get_source_attribution(doctor.id, days)


@router.get("/patient")
async def get_patient_journey(
    phone: str = Query(..., description="Patient phone number"),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Complete journey of a specific patient.

    Shows every touchpoint from first ad click to last visit.
    Phone number is passed as a query parameter (not in the URL path)
    to avoid logging sensitive data in server access logs.
    """
    tracker = ConversionTracker(db)
    journey = await tracker.get_patient_journey(doctor.id, phone)
    return {"patient_phone": phone, "events": journey, "total_steps": len(journey)}


@router.post("/track")
async def track_event(
    stage: str,
    source_channel: str,
    patient_phone: str | None = None,
    session_id: str | None = None,
    treatment: str | None = None,
    utm_source: str | None = None,
    utm_campaign: str | None = None,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Manually track a conversion event (e.g. from landing page JavaScript).

    Typically called by the landing page tracking pixel or the dashboard.
    """
    from app.models.call_log import ConversionStage

    try:
        stage_enum = ConversionStage(stage)
    except ValueError:
        return {"error": f"Invalid stage: {stage}. Valid: {[s.value for s in ConversionStage]}"}

    tracker = ConversionTracker(db)
    event = await tracker.track(
        doctor_id=doctor.id,
        patient_phone=patient_phone,
        session_id=session_id,
        stage=stage_enum,
        source_channel=source_channel,
        treatment=treatment,
        utm_source=utm_source,
        utm_campaign=utm_campaign,
    )
    await db.commit()

    return {"tracked": True, "event_id": str(event.id), "stage": stage}


@router.get("/summary")
async def conversion_summary(
    days: int = Query(30, ge=7, le=365),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Doctor-friendly conversion summary.

    Returns metrics doctors actually care about:
    - Total patients (not 'conversions')
    - Cost per patient (not CPA)
    - ROI percentage
    - Revenue estimate
    """
    from app.services.conversion_bridge import ConversionBridge
    bridge = ConversionBridge(db)
    return await bridge.get_conversion_summary(doctor.id, days)


@router.post("/track-booking")
async def track_booking_conversion(
    patient_phone: str,
    treatment: str,
    gclid: str | None = None,
    source_campaign_id: str | None = None,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Track an appointment booking as a conversion event.

    Called automatically when a booking is confirmed. Can also be called
    manually from the dashboard for walk-in patients.
    """
    from uuid import UUID as UUIDType
    from app.api.v1.campaigns import _get_campaign
    from app.services.conversion_bridge import ConversionBridge

    campaign_uuid = None
    if source_campaign_id:
        try:
            campaign_uuid = UUIDType(source_campaign_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid source_campaign_id")
        # The bridge increments the campaign's conversion count, so the campaign
        # must belong to the caller's clinic (404 otherwise).
        await _get_campaign(campaign_uuid, doctor.id, db)

    bridge = ConversionBridge(db)
    result = await bridge.track_appointment_booked(
        doctor.id,
        patient_phone=patient_phone,
        treatment=treatment,
        campaign_id=campaign_uuid,
    )
    await db.commit()
    return result
