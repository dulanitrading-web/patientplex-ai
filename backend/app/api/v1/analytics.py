"""Analytics API endpoints — powers the PatientPlex AI dashboard."""

import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.doctor import Doctor
from app.services.analytics_service import AnalyticsService
from app.services.reporting_period import local_date, reporting_period

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/dashboard")
async def dashboard_summary(
    days: int = Query(30, ge=1, le=365, description="Number of days to analyze"),
    period: str | None = Query(None, description="Preset period: 7d, 14d, 30d, 90d, 365d, today, this_week, this_month. Overrides days when given."),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Top-level dashboard metrics with period-over-period comparison.

    Returns total spend, impressions, clicks, bookings, attended patients,
    revenue, ROI, and percentage changes vs. the previous period.

    Supports period presets: today, this_week, this_month, 7d, 14d, 30d, 90d, 365d.
    """
    # Map period presets to days
    period_map = {
        "today": 1, "7d": 7, "14d": 14, "30d": 30,
        "90d": 90, "365d": 365, "this_week": 7, "this_month": 30,
    }
    # Previously period defaulted to "30d", so ?days=N was always ignored.
    effective_days = period_map.get(period, days) if period else days

    service = AnalyticsService(db)
    return await service.get_dashboard_summary(doctor.id, effective_days)


LEAD_PERIOD_DAYS = {"today": 1, "7d": 7, "14d": 14, "30d": 30, "90d": 90}
TREND_PERIOD_DAYS = {"7d": 7, "14d": 14, "30d": 30, "90d": 90}


def _daily_series(period, counts: dict) -> list[dict]:
    """One entry per clinic-local day of the period, zero-filled."""
    out = []
    d = period.start_date
    while d <= period.end_date:
        out.append({"date": d.isoformat(), "value": counts.get(d, 0)})
        d += timedelta(days=1)
    return out


@router.get("/lead-stats")
async def lead_stats(
    period: str = Query("30d", description="Period: today, 7d, 14d, 30d, 90d"),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """CRM leads (patients recorded in PatientPlex) with a daily trend.

    Periods are clinic-timezone calendar days ("today" starts at the clinic's
    local midnight). The source breakdown is the source recorded on each
    patient row; nothing is inferred.
    """
    from app.models.patient import Patient

    window = reporting_period(LEAD_PERIOD_DAYS.get(period, 30))
    prev = window.previous()

    rows = (await db.execute(
        select(Patient.created_at, Patient.source).where(
            and_(
                Patient.doctor_id == doctor.id,
                Patient.created_at >= window.start_utc,
                Patient.created_at < window.end_utc,
            )
        )
    )).all()

    prev_total = (await db.execute(
        select(func.count(Patient.id)).where(
            and_(
                Patient.doctor_id == doctor.id,
                Patient.created_at >= prev.start_utc,
                Patient.created_at < prev.end_utc,
            )
        )
    )).scalar() or 0

    per_day: dict = {}
    by_source: dict[str, int] = {}
    for created_at, source in rows:
        day = local_date(created_at)
        per_day[day] = per_day.get(day, 0) + 1
        key = source or "unknown"
        by_source[key] = by_source.get(key, 0) + 1

    current_total = len(rows)
    pct_change = None
    if prev_total > 0:
        pct_change = round((current_total - prev_total) / prev_total * 100, 1)

    return {
        "period": period,
        **window.as_dict(),
        "metric": "crm_leads",
        "source": "patients",
        "total_leads": current_total,
        "previous_period_leads": prev_total,
        "change_pct": pct_change,
        "by_source": by_source,
        "daily_trend": [
            {"date": p["date"], "count": p["value"]} for p in _daily_series(window, per_day)
        ],
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/trend")
async def metric_trend(
    metric: str = Query("leads", description="Metric: leads, bookings, revenue (spend, clicks, impressions are unavailable)"),
    period: str = Query("30d", description="Period: 7d, 14d, 30d, 90d"),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Daily trend for a PatientPlex-recorded metric (clinic-local days).

    Ad-platform counters are cumulative per campaign with no daily history,
    so a spend/clicks/impressions trend is reported as unavailable instead of
    bucketing lifetime totals by the campaign's last-update date.
    """
    from app.models.patient import Patient
    from app.models.conversation import Appointment, AppointmentStatus

    window = reporting_period(TREND_PERIOD_DAYS.get(period, 30))
    base = {"metric": metric, "period": period, **window.as_dict()}

    if metric in ("spend", "clicks", "impressions"):
        return {
            **base,
            "available": False,
            "reason": "Ad-platform counters are lifetime totals per campaign; no daily history is stored.",
            "data": [],
        }

    counts: dict = {}
    if metric == "leads":
        rows = (await db.execute(
            select(Patient.created_at).where(
                and_(
                    Patient.doctor_id == doctor.id,
                    Patient.created_at >= window.start_utc,
                    Patient.created_at < window.end_utc,
                )
            )
        )).scalars().all()
        for ts in rows:
            day = local_date(ts)
            counts[day] = counts.get(day, 0) + 1
    elif metric in ("bookings", "revenue"):
        rows = (await db.execute(
            select(Appointment.appointment_date, Appointment.status, Appointment.revenue_amount).where(
                and_(
                    Appointment.doctor_id == doctor.id,
                    Appointment.appointment_date >= window.start_date,
                    Appointment.appointment_date <= window.end_date,
                )
            )
        )).all()
        for day, status, revenue in rows:
            if metric == "bookings":
                counts[day] = counts.get(day, 0) + 1
            elif status == AppointmentStatus.ATTENDED and revenue is not None:
                counts[day] = counts.get(day, 0) + float(revenue)
    else:
        return {"error": f"Unknown metric: {metric}", "valid": ["leads", "bookings", "revenue"]}

    return {**base, "available": True, "data": _daily_series(window, counts)}


@router.get("/channels")
async def channel_performance(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Performance breakdown by acquisition channel (Google, Meta, WhatsApp, organic)."""
    service = AnalyticsService(db)
    return await service.get_channel_performance(doctor.id, days)


@router.get("/campaigns")
async def campaign_performance(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Per-campaign metrics with quality scores and recommendations."""
    service = AnalyticsService(db)
    return await service.get_campaign_performance(doctor.id, days)


@router.get("/hourly")
async def hourly_performance(
    days: int = Query(7, ge=1, le=30),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Hour-by-hour engagement patterns to identify peak times."""
    service = AnalyticsService(db)
    return await service.get_hourly_performance(doctor.id, days)


@router.get("/treatments")
async def treatment_analytics(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Treatment-level revenue and acquisition metrics."""
    service = AnalyticsService(db)
    return await service.get_treatment_analytics(doctor.id, days)


@router.get("/cac")
async def patient_acquisition_cost(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Patient Acquisition Cost — overall, by channel, and weekly trend."""
    service = AnalyticsService(db)
    return await service.get_patient_acquisition_cost(doctor.id, days)


@router.get("/funnel")
async def funnel_drop_off(
    days: int = Query(30, ge=1, le=365),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Funnel drop-off analysis — where patients are being lost."""
    service = AnalyticsService(db)
    return await service.get_funnel_drop_off(doctor.id, days)
