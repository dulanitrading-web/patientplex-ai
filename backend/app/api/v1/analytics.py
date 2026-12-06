"""Analytics API endpoints — powers the PatientPlex AI dashboard."""

import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select, and_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.campaign import AdPlatformSync, Campaign
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.services.analytics_service import AnalyticsService
from app.services.reporting_period import local_date, reporting_period, ReportingPeriod, _local_midnight_utc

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


# ─────────────────────────────────────────────────────────────
# ROI Reporting — real data only, never invented figures.
# ─────────────────────────────────────────────────────────────

ROI_PERIOD_MAP = {"7d": 7, "14d": 14, "30d": 30, "90d": 90}

# Channels that come from ad platform syncs (need a connected account)
_AD_CHANNELS = {
    "google_ads": {"label": "Google Ads", "platform": "GOOGLE"},
    "meta_ads": {"label": "Meta Ads", "platform": "META"},
}

# Organic / free channels — always "connected"
_ORGANIC_CHANNELS = {
    "whatsapp": {"label": "WhatsApp"},
    "walk_in": {"label": "Walk-in"},
    "booking_page": {"label": "Online Booking"},
}

# Map patient.source / appointment.source values to our channel keys.
_SOURCE_TO_CHANNEL: dict[str, str] = {
    "google ads": "google_ads",
    "google_ads": "google_ads",
    "google": "google_ads",
    "meta ads": "meta_ads",
    "meta_ads": "meta_ads",
    "meta": "meta_ads",
    "facebook": "meta_ads",
    "instagram": "meta_ads",
    "whatsapp": "whatsapp",
    "walk-in": "walk_in",
    "walk_in": "walk_in",
    "walkin": "walk_in",
    "booking_page": "booking_page",
    "online booking": "booking_page",
    "online_booking": "booking_page",
    "website": "booking_page",
}

# Appointment statuses that count as a confirmed booking
_BOOKING_STATUSES = {
    AppointmentStatus.CONFIRMED,
    AppointmentStatus.REMINDED,
    AppointmentStatus.ATTENDED,
}


def _normalise_source(raw: str | None) -> str | None:
    """Map a raw source string to a canonical channel key, or None if unknown."""
    if not raw:
        return None
    return _SOURCE_TO_CHANNEL.get(raw.strip().lower())


@router.get("/roi")
async def roi_report(
    period: str = Query("30d", description="Period: 7d, 14d, 30d, 90d, or 'custom'"),
    start_date: date | None = Query(None, description="Start date for custom period (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="End date for custom period (YYYY-MM-DD)"),
    db: AsyncSession = Depends(get_db),
    doctor: Doctor = Depends(get_current_doctor),
):
    """Channel-by-channel ROI report built entirely from real database rows.

    Every figure is scoped to doctor_id (tenant isolation) and filtered to the
    requested date range.  Ad-channel connection status comes from
    ad_platform_syncs.  Disconnected channels report connected=false with a
    helpful source_note — never zeros.
    """
    # --- resolve period ------------------------------------------------
    if period == "custom":
        if not start_date or not end_date:
            raise HTTPException(
                status_code=422,
                detail="start_date and end_date are required for custom period",
            )
        if end_date < start_date:
            raise HTTPException(status_code=422, detail="end_date must be >= start_date")
        days = (end_date - start_date).days + 1
        window = reporting_period(days)
        # Override with the caller's exact dates
        window = ReportingPeriod(
            days=days,
            start_date=start_date,
            end_date=end_date,
            start_utc=_local_midnight_utc(start_date),
            end_utc=_local_midnight_utc(end_date + timedelta(days=1)),
        )
        period_label = f"{start_date.isoformat()} to {end_date.isoformat()}"
    else:
        days = ROI_PERIOD_MAP.get(period, 30)
        window = reporting_period(days)
        period_label = f"Last {days} days"

    # --- ad platform sync status per channel ---------------------------
    sync_rows = (await db.execute(
        select(AdPlatformSync).where(AdPlatformSync.doctor_id == doctor.id)
    )).scalars().all()
    sync_by_platform: dict[str, AdPlatformSync] = {s.platform: s for s in sync_rows}

    # --- spend per channel (from campaigns table) ----------------------
    spend_rows = (await db.execute(
        select(Campaign.platform, func.sum(Campaign.spend)).where(
            and_(
                Campaign.doctor_id == doctor.id,
                Campaign.last_synced_at >= window.start_utc,
                Campaign.last_synced_at < window.end_utc,
            )
        ).group_by(Campaign.platform)
    )).all()
    spend_by_platform: dict[str, int] = {}
    for platform_enum, total_spend in spend_rows:
        platform_str = platform_enum.value if hasattr(platform_enum, "value") else str(platform_enum)
        spend_by_platform[platform_str] = int(total_spend or 0)

    # --- leads per channel (patients created in period) ----------------
    lead_rows = (await db.execute(
        select(Patient.source, Patient.utm_source, func.count(Patient.id)).where(
            and_(
                Patient.doctor_id == doctor.id,
                Patient.created_at >= window.start_utc,
                Patient.created_at < window.end_utc,
            )
        ).group_by(Patient.source, Patient.utm_source)
    )).all()
    leads_by_channel: dict[str, int] = {}
    for source, utm_source, count in lead_rows:
        # Try utm_source first (more specific), then source
        channel = _normalise_source(utm_source) or _normalise_source(source)
        if channel:
            leads_by_channel[channel] = leads_by_channel.get(channel, 0) + count

    # --- bookings + visits + revenue per channel (appointments) --------
    appt_rows = (await db.execute(
        select(
            Appointment.source,
            Appointment.status,
            func.count(Appointment.id),
            func.sum(Appointment.revenue_amount),
        ).where(
            and_(
                Appointment.doctor_id == doctor.id,
                Appointment.appointment_date >= window.start_date,
                Appointment.appointment_date <= window.end_date,
            )
        ).group_by(Appointment.source, Appointment.status)
    )).all()

    bookings_by_channel: dict[str, int] = {}
    visits_by_channel: dict[str, int] = {}
    revenue_by_channel: dict[str, float] = {}
    for source, status, count, rev_sum in appt_rows:
        channel = _normalise_source(source)
        if not channel:
            continue
        if status in _BOOKING_STATUSES:
            bookings_by_channel[channel] = bookings_by_channel.get(channel, 0) + count
        if status == AppointmentStatus.ATTENDED:
            visits_by_channel[channel] = visits_by_channel.get(channel, 0) + count
            revenue_by_channel[channel] = revenue_by_channel.get(channel, 0.0) + float(rev_sum or 0)

    # --- build channel list --------------------------------------------
    channels: list[dict] = []

    # Ad channels
    for ch_key, ch_meta in _AD_CHANNELS.items():
        platform = ch_meta["platform"]
        sync = sync_by_platform.get(platform)
        connected = sync is not None and sync.last_check_ok is True

        if not connected:
            channels.append({
                "channel": ch_key,
                "label": ch_meta["label"],
                "connected": False,
                "last_sync": None,
                "spend_inr": None,
                "leads": None,
                "bookings": None,
                "visits": None,
                "revenue_inr": None,
                "roi_percent": None,
                "cost_per_lead_inr": None,
                "cost_per_booking_inr": None,
                "source_note": f"{ch_meta['label']} not connected. Connect in Settings → Integrations.",
            })
            continue

        spend = spend_by_platform.get(platform, 0)
        leads = leads_by_channel.get(ch_key, 0)
        bookings = bookings_by_channel.get(ch_key, 0)
        visits = visits_by_channel.get(ch_key, 0)
        revenue = revenue_by_channel.get(ch_key, 0.0)
        roi = round((revenue - spend) / spend * 100, 1) if spend > 0 else None
        cpl = round(spend / leads) if spend > 0 and leads > 0 else None
        cpb = round(spend / bookings) if spend > 0 and bookings > 0 else None

        channels.append({
            "channel": ch_key,
            "label": ch_meta["label"],
            "connected": True,
            "last_sync": sync.last_successful_sync.isoformat() if sync.last_successful_sync else None,
            "spend_inr": spend,
            "leads": leads,
            "bookings": bookings,
            "visits": visits,
            "revenue_inr": round(revenue),
            "roi_percent": roi,
            "cost_per_lead_inr": cpl,
            "cost_per_booking_inr": cpb,
            "source_note": (
                f"Spend from {ch_meta['label']} API sync. "
                f"Leads from UTM-tagged patients. "
                f"Bookings and revenue from appointments with source={ch_key}."
            ),
        })

    # Organic channels — always "connected"
    for ch_key, ch_meta in _ORGANIC_CHANNELS.items():
        leads = leads_by_channel.get(ch_key)
        bookings = bookings_by_channel.get(ch_key, 0)
        visits = visits_by_channel.get(ch_key, 0)
        revenue = revenue_by_channel.get(ch_key, 0.0)

        source_parts = []
        if ch_key == "whatsapp":
            source_parts.append("Leads from WhatsApp conversations.")
            source_parts.append("Bookings from appointments with source=whatsapp.")
        elif ch_key == "walk_in":
            source_parts.append("Bookings and revenue from appointments with source=Walk-in.")
        elif ch_key == "booking_page":
            source_parts.append("From public booking page submissions.")

        channels.append({
            "channel": ch_key,
            "label": ch_meta["label"],
            "connected": True,
            "last_sync": None,
            "spend_inr": 0,
            "leads": leads if leads is not None else None,
            "bookings": bookings,
            "visits": visits,
            "revenue_inr": round(revenue),
            "roi_percent": None,  # No spend for organic channels
            "cost_per_lead_inr": None,
            "cost_per_booking_inr": None,
            "source_note": " ".join(source_parts),
        })

    # --- totals --------------------------------------------------------
    total_spend = sum(c["spend_inr"] for c in channels if c["spend_inr"] is not None)
    total_leads = sum(c["leads"] for c in channels if c["leads"] is not None)
    total_bookings = sum(c["bookings"] for c in channels if c["bookings"] is not None)
    total_visits = sum(c["visits"] for c in channels if c["visits"] is not None)
    total_revenue = sum(c["revenue_inr"] for c in channels if c["revenue_inr"] is not None)
    overall_roi = round((total_revenue - total_spend) / total_spend * 100, 1) if total_spend > 0 else None

    return {
        "period": {
            "start": window.start_date.isoformat(),
            "end": window.end_date.isoformat(),
            "label": period_label,
        },
        "channels": channels,
        "totals": {
            "total_spend_inr": total_spend,
            "total_leads": total_leads,
            "total_bookings": total_bookings,
            "total_visits": total_visits,
            "total_revenue_inr": total_revenue,
            "overall_roi_percent": overall_roi,
        },
        "data_source": "Real database rows only. Each channel labelled with its data provenance.",
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }
