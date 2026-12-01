"""Analytics Aggregation Service — powers the PatientPlex AI dashboard.

Every figure is computed from rows stored for one clinic (doctor_id). Two
kinds of data are kept apart and labelled:

- PatientPlex-recorded outcomes, filtered by a clinic-timezone reporting
  period (see app.services.reporting_period):
    * CRM leads        — patients rows created in the period
    * booked           — appointments scheduled in the period
    * attended visits  — those appointments with status ATTENDED
    * recorded revenue — appointments.revenue_amount on attended visits (INR)
- Ad-platform counters (spend, impressions, clicks, conversions) synced from
  Google/Meta onto each campaign row. They are cumulative per campaign and
  have no per-day history, so they are always reported as lifetime totals
  ("scope": "lifetime") and never divided by period counts. Spend is stored
  in INR (not paise).
"""

import logging
from datetime import timedelta
from uuid import UUID

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.call_log import ConversionEvent, ConversionStage
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient
from app.services.reporting_period import (
    ReportingPeriod,
    as_utc,
    clinic_tz,
    local_hour,
    reporting_period,
)

logger = logging.getLogger(__name__)

LIFETIME_NOTE = (
    "Ad-platform counters are cumulative per campaign as last synced from "
    "Google/Meta; they cannot be filtered by date."
)


class AnalyticsService:
    """Aggregates metrics across campaigns, conversions, and appointments."""

    def __init__(self, db: AsyncSession):
        self.db = db

    # ──────────────────────────────────────────────────────
    # Dashboard summary
    # ──────────────────────────────────────────────────────

    async def get_dashboard_summary(self, doctor_id: UUID, days: int = 30) -> dict:
        """Top-level dashboard metrics with period-over-period comparison."""
        period = reporting_period(days)
        previous = period.previous()

        current = await self._period_metrics(doctor_id, period)
        prior = await self._period_metrics(doctor_id, previous)
        ad_platform = await self._ad_platform_lifetime(doctor_id)

        def pct_change(curr: float | None, prev: float | None) -> float | None:
            if curr is None or prev is None or prev == 0:
                return None
            return round((curr - prev) / prev * 100, 1)

        metrics = {
            **current,
            # Lifetime ad-platform counters (see ad_platform.scope), kept under
            # the historical keys for existing consumers.
            "total_spend": ad_platform["spend"],
            "total_impressions": ad_platform["impressions"],
            "total_clicks": ad_platform["clicks"],
            "total_conversions": ad_platform["conversions"],
            "ctr": ad_platform["ctr"],
            "conversion_rate": ad_platform["conversion_rate"],
            # Lifetime spend divided by a period count is not a real ratio.
            "cost_per_booking": None,
            "cost_per_attended": None,
            "roi_percent": None,
        }

        return {
            **period.as_dict(),
            "metrics": metrics,
            "previous_period": {**prior, **previous.as_dict()},
            "ad_platform": ad_platform,
            "changes": {
                "leads": pct_change(current["crm_leads"], prior["crm_leads"]),
                "bookings": pct_change(current["total_bookings"], prior["total_bookings"]),
                "attended": pct_change(current["total_attended"], prior["total_attended"]),
                "revenue": pct_change(current["revenue"], prior["revenue"]),
                # Ad counters have no history, so there is no prior period.
                "spend": None,
                "impressions": None,
                "clicks": None,
                "cac": None,
            },
        }

    async def _ad_platform_lifetime(self, doctor_id: UUID) -> dict:
        """Cumulative ad-platform counters as last synced (INR)."""
        result = await self.db.execute(
            select(
                func.coalesce(func.sum(Campaign.spend), 0).label("spend"),
                func.coalesce(func.sum(Campaign.impressions), 0).label("impressions"),
                func.coalesce(func.sum(Campaign.clicks), 0).label("clicks"),
                func.coalesce(func.sum(Campaign.conversions), 0).label("conversions"),
                func.count(Campaign.id).label("campaigns"),
            ).where(Campaign.doctor_id == doctor_id)
        )
        row = result.one()
        synced = await self.db.execute(
            select(Campaign.last_synced_at).where(
                and_(Campaign.doctor_id == doctor_id, Campaign.last_synced_at.isnot(None))
            )
        )
        sync_times = [as_utc(t) for t in synced.scalars().all() if t is not None]
        return {
            "scope": "lifetime",
            "source": "ad_platform",
            "note": LIFETIME_NOTE,
            "campaigns": int(row.campaigns),
            "spend": round(float(row.spend), 2),
            "impressions": int(row.impressions),
            "clicks": int(row.clicks),
            "conversions": int(row.conversions),
            "ctr": round(row.clicks / row.impressions, 4) if row.impressions else None,
            "conversion_rate": round(row.conversions / row.clicks, 4) if row.clicks else None,
            "last_synced_at": max(sync_times).isoformat() if sync_times else None,
        }

    async def _period_metrics(self, doctor_id: UUID, period: ReportingPeriod) -> dict:
        """PatientPlex-recorded outcomes inside one clinic-timezone window."""
        lead_result = await self.db.execute(
            select(func.count(Patient.id)).where(
                and_(
                    Patient.doctor_id == doctor_id,
                    Patient.created_at >= period.start_utc,
                    Patient.created_at < period.end_utc,
                )
            )
        )
        crm_leads = lead_result.scalar() or 0

        appts = await self._appointments_in(doctor_id, period)
        attended = [a for a in appts if a.status == AppointmentStatus.ATTENDED]
        with_revenue = [a for a in attended if a.revenue_amount is not None]

        return {
            "crm_leads": crm_leads,
            "total_bookings": len(appts),
            "total_attended": len(attended),
            "revenue": round(sum(a.revenue_amount for a in with_revenue), 2),
            "revenue_recorded_count": len(with_revenue),
            "attended_without_revenue": len(attended) - len(with_revenue),
        }

    async def _appointments_in(self, doctor_id: UUID, period: ReportingPeriod):
        result = await self.db.execute(
            select(
                Appointment.status,
                Appointment.treatment,
                Appointment.revenue_amount,
                Appointment.appointment_date,
            ).where(
                and_(
                    Appointment.doctor_id == doctor_id,
                    Appointment.appointment_date >= period.start_date,
                    Appointment.appointment_date <= period.end_date,
                )
            )
        )
        return result.all()

    # ──────────────────────────────────────────────────────
    # Channel performance
    # ──────────────────────────────────────────────────────

    async def get_channel_performance(self, doctor_id: UUID, days: int = 30) -> dict:
        """Tracked conversion events per source channel, plus lifetime ad spend.

        Channel attribution comes only from the source_channel recorded on
        each ConversionEvent; nothing is estimated.
        """
        period = reporting_period(days)

        result = await self.db.execute(
            select(
                ConversionEvent.source_channel,
                ConversionEvent.stage,
                func.count(ConversionEvent.id).label("count"),
            ).where(
                and_(
                    ConversionEvent.doctor_id == doctor_id,
                    ConversionEvent.timestamp >= period.start_utc,
                    ConversionEvent.timestamp < period.end_utc,
                )
            ).group_by(ConversionEvent.source_channel, ConversionEvent.stage)
        )
        rows = result.all()

        spend_result = await self.db.execute(
            select(
                Campaign.platform,
                func.coalesce(func.sum(Campaign.spend), 0).label("spend"),
            ).where(Campaign.doctor_id == doctor_id).group_by(Campaign.platform)
        )
        spend_rows = spend_result.all()

        def empty() -> dict:
            return {"clicks": 0, "bookings": 0, "attended": 0, "lifetime_spend": 0.0}

        channels: dict[str, dict] = {}
        for row in rows:
            ch = channels.setdefault(row.source_channel, empty())
            if row.stage == ConversionStage.AD_CLICK:
                ch["clicks"] += row.count
            elif row.stage == ConversionStage.BOOKING_CONFIRMED:
                ch["bookings"] += row.count
            elif row.stage == ConversionStage.PATIENT_ATTENDED:
                ch["attended"] += row.count

        platform_to_channel = {AdPlatform.GOOGLE: "google_ads", AdPlatform.META: "meta_ads"}
        for row in spend_rows:
            name = platform_to_channel.get(row.platform, row.platform.value.lower())
            channels.setdefault(name, empty())["lifetime_spend"] += round(float(row.spend), 2)

        return {
            **period.as_dict(),
            "source": "conversion_events",
            "spend_scope": "lifetime",
            "note": LIFETIME_NOTE,
            "channels": channels,
        }

    # ──────────────────────────────────────────────────────
    # Campaign performance
    # ──────────────────────────────────────────────────────

    async def get_campaign_performance(self, doctor_id: UUID, days: int = 30) -> dict:
        """Per-campaign lifetime metrics with quality scores and recommendations."""
        result = await self.db.execute(
            select(Campaign).where(Campaign.doctor_id == doctor_id).order_by(Campaign.created_at.desc())
        )
        campaigns = result.scalars().all()

        campaign_data = []
        for c in campaigns:
            spend_inr = float(c.spend or 0)
            ctr = c.clicks / c.impressions if c.impressions > 0 else 0

            quality = self._compute_quality_score(c)
            recommendation = self._get_campaign_recommendation(c, quality)

            booking_result = await self.db.execute(
                select(func.count(ConversionEvent.id)).where(
                    and_(
                        ConversionEvent.doctor_id == doctor_id,
                        ConversionEvent.campaign_id == c.id,
                        ConversionEvent.stage == ConversionStage.BOOKING_CONFIRMED,
                    )
                )
            )
            bookings = booking_result.scalar() or 0

            campaign_data.append({
                "id": str(c.id),
                "name": c.name,
                "platform": c.platform.value,
                "status": c.status.value,
                "spend_inr": round(spend_inr, 2),
                "daily_budget_inr": c.daily_budget,
                "impressions": c.impressions,
                "clicks": c.clicks,
                "ctr": round(ctr, 4),
                "conversions": c.conversions,
                "cost_per_conversion": round(c.cost_per_conversion, 2),
                "bookings": bookings,
                "cost_per_booking": round(spend_inr / bookings, 2) if bookings > 0 else None,
                "quality_score": quality,
                "recommendation": recommendation,
                "last_synced": as_utc(c.last_synced_at).isoformat() if c.last_synced_at else None,
            })

        return {"period_days": days, "scope": "lifetime", "note": LIFETIME_NOTE, "campaigns": campaign_data}

    def _compute_quality_score(self, campaign: Campaign) -> int:
        """Compute a 1-10 quality score for a campaign."""
        if campaign.impressions < 100:
            return 0  # Not enough data

        score = 5  # Start at average

        ctr = campaign.clicks / campaign.impressions if campaign.impressions > 0 else 0
        conv_rate = campaign.conversions / campaign.clicks if campaign.clicks > 0 else 0

        # CTR scoring (healthcare avg is ~3-5%)
        if ctr > 0.05:
            score += 2
        elif ctr > 0.03:
            score += 1
        elif ctr < 0.01:
            score -= 2
        elif ctr < 0.02:
            score -= 1

        # Conversion rate scoring
        if conv_rate > 0.10:
            score += 2
        elif conv_rate > 0.05:
            score += 1
        elif conv_rate < 0.01 and campaign.clicks > 50:
            score -= 2

        # CPA scoring (lower is better for healthcare in India)
        if campaign.cost_per_conversion > 0:
            if campaign.cost_per_conversion < 200:
                score += 1
            elif campaign.cost_per_conversion > 1000:
                score -= 1

        return max(1, min(10, score))

    def _get_campaign_recommendation(self, campaign: Campaign, quality: int) -> str:
        """Generate an actionable recommendation based on campaign quality."""
        if quality == 0:
            return "Needs more data — wait for 100+ impressions before optimizing"
        if quality >= 8:
            return "Performing excellently — consider increasing budget to scale"
        if quality >= 6:
            return "Performing well — test new ad variations to push further"
        if quality >= 4:
            return "Needs optimization — review keywords and ad copy"
        if quality >= 2:
            return "Underperforming — consider pausing, refreshing targeting and creatives"
        return "Critical — pause and rebuild with different approach"

    # ──────────────────────────────────────────────────────
    # Hourly performance
    # ──────────────────────────────────────────────────────

    async def get_hourly_performance(self, doctor_id: UUID, days: int = 7) -> dict:
        """Hour-by-hour engagement patterns in the clinic's local time."""
        period = reporting_period(days)
        key = {
            ConversionStage.AD_CLICK: "clicks",
            ConversionStage.WHATSAPP_STARTED: "whatsapp_starts",
            ConversionStage.BOOKING_CONFIRMED: "bookings",
        }

        result = await self.db.execute(
            select(ConversionEvent.timestamp, ConversionEvent.stage).where(
                and_(
                    ConversionEvent.doctor_id == doctor_id,
                    ConversionEvent.timestamp >= period.start_utc,
                    ConversionEvent.timestamp < period.end_utc,
                    ConversionEvent.stage.in_(list(key)),
                )
            )
        )

        hourly: dict[int, dict] = {h: {"clicks": 0, "whatsapp_starts": 0, "bookings": 0} for h in range(24)}
        for ts, stage in result.all():
            hourly[local_hour(ts)][key[stage]] += 1

        sorted_by_clicks = sorted(hourly.items(), key=lambda x: x[1]["clicks"], reverse=True)
        peak_hours = [h for h, _ in sorted_by_clicks[:5] if sorted_by_clicks[0][1]["clicks"] > 0]
        dead_hours = [h for h, data in hourly.items() if data["clicks"] == 0 and data["bookings"] == 0]

        return {
            **period.as_dict(),
            "hourly": hourly,
            "peak_hours": peak_hours,
            "dead_hours": dead_hours,
            "note": f"Hours are clinic local time ({clinic_tz()})",
        }

    # ──────────────────────────────────────────────────────
    # Treatment analytics
    # ──────────────────────────────────────────────────────

    async def get_treatment_analytics(self, doctor_id: UUID, days: int = 30) -> dict:
        """Bookings, attended visits and recorded revenue per treatment."""
        period = reporting_period(days)
        appts = await self._appointments_in(doctor_id, period)

        treatments: dict[str, dict] = {}
        for a in appts:
            t = treatments.setdefault(
                a.treatment, {"bookings": 0, "attended": 0, "revenue": 0.0, "revenue_count": 0}
            )
            t["bookings"] += 1
            if a.status == AppointmentStatus.ATTENDED:
                t["attended"] += 1
                if a.revenue_amount is not None:
                    t["revenue"] += a.revenue_amount
                    t["revenue_count"] += 1

        treatment_list = []
        for name, data in treatments.items():
            treatment_list.append({
                "treatment": name,
                "bookings": data["bookings"],
                "attended": data["attended"],
                "show_rate": round(data["attended"] / data["bookings"] * 100, 1) if data["bookings"] else None,
                "revenue_inr": round(data["revenue"], 2),
                "revenue_recorded_count": data["revenue_count"],
                "avg_treatment_value": (
                    round(data["revenue"] / data["revenue_count"], 2) if data["revenue_count"] else None
                ),
            })

        treatment_list.sort(key=lambda x: x["revenue_inr"], reverse=True)
        return {**period.as_dict(), "source": "appointments", "treatments": treatment_list}

    # ──────────────────────────────────────────────────────
    # Patient Acquisition Cost (CAC)
    # ──────────────────────────────────────────────────────

    async def get_patient_acquisition_cost(self, doctor_id: UUID, days: int = 30) -> dict:
        """Lifetime ad spend per lifetime attended visit, plus a weekly attended trend.

        Spend has no per-day history, so CAC is only computed against lifetime
        attended visits; it is never divided by a period count.
        """
        period = reporting_period(days)

        spend_result = await self.db.execute(
            select(func.coalesce(func.sum(Campaign.spend), 0)).where(
                and_(Campaign.doctor_id == doctor_id, Campaign.status != CampaignStatus.DRAFT)
            )
        )
        total_spend = float(spend_result.scalar() or 0)

        attended_result = await self.db.execute(
            select(func.count(Appointment.id)).where(
                and_(
                    Appointment.doctor_id == doctor_id,
                    Appointment.status == AppointmentStatus.ATTENDED,
                    Appointment.appointment_date <= period.end_date,
                )
            )
        )
        lifetime_attended = attended_result.scalar() or 0

        channel_result = await self.db.execute(
            select(Campaign.platform, func.sum(Campaign.spend).label("spend")).where(
                and_(Campaign.doctor_id == doctor_id, Campaign.status != CampaignStatus.DRAFT)
            ).group_by(Campaign.platform)
        )

        cac_by_channel = {}
        for row in channel_result.all():
            ch_spend = float(row.spend or 0)
            ch_attended = await self.db.execute(
                select(func.count(ConversionEvent.id)).where(
                    and_(
                        ConversionEvent.doctor_id == doctor_id,
                        ConversionEvent.stage == ConversionStage.PATIENT_ATTENDED,
                        ConversionEvent.source_channel == row.platform.value.lower() + "_ads",
                    )
                )
            )
            ch_att = ch_attended.scalar() or 0
            cac_by_channel[row.platform.value] = {
                "spend": round(ch_spend, 2),
                "attended": ch_att,
                "cac": round(ch_spend / ch_att, 2) if ch_att > 0 else None,
            }

        # Weekly attended trend inside the period (clinic-local dates).
        appts = await self._appointments_in(doctor_id, period)
        weekly_trend = []
        week_start = period.start_date
        while week_start <= period.end_date:
            week_end = min(week_start + timedelta(days=6), period.end_date)
            weekly_trend.append({
                "week_start": week_start.isoformat(),
                "attended": sum(
                    1 for a in appts
                    if a.status == AppointmentStatus.ATTENDED and week_start <= a.appointment_date <= week_end
                ),
            })
            week_start = week_end + timedelta(days=1)

        return {
            **period.as_dict(),
            "scope": "lifetime",
            "note": LIFETIME_NOTE,
            "overall_cac": round(total_spend / lifetime_attended, 2) if lifetime_attended else None,
            "total_spend": round(total_spend, 2),
            "total_attended": lifetime_attended,
            "by_channel": cac_by_channel,
            "weekly_trend": weekly_trend,
        }

    # ──────────────────────────────────────────────────────
    # Funnel drop-off analysis
    # ──────────────────────────────────────────────────────

    async def get_funnel_drop_off(self, doctor_id: UUID, days: int = 30) -> dict:
        """Funnel drop-off: merges ConversionEvent with Appointment counts."""
        period = reporting_period(days)

        result = await self.db.execute(
            select(
                ConversionEvent.stage,
                func.count(ConversionEvent.id).label("count"),
            ).where(
                and_(
                    ConversionEvent.doctor_id == doctor_id,
                    ConversionEvent.timestamp >= period.start_utc,
                    ConversionEvent.timestamp < period.end_utc,
                )
            ).group_by(ConversionEvent.stage)
        )
        rows = result.all()
        stage_counts = {row.stage.value: row.count for row in rows}

        # Augment with authoritative Appointment-table counts so the funnel
        # never shows fewer bookings/visits than the KPI tiles.
        appts = await self._appointments_in(doctor_id, period)
        booked_count = len(appts)
        attended_count = sum(
            1 for a in appts if a.status == AppointmentStatus.ATTENDED
        )
        stage_counts["BOOKING_CONFIRMED"] = max(
            stage_counts.get("BOOKING_CONFIRMED", 0), booked_count,
        )
        stage_counts["PATIENT_ATTENDED"] = max(
            stage_counts.get("PATIENT_ATTENDED", 0), attended_count,
        )

        funnel_order = [
            ("AD_CLICK", "Ad Click"),
            ("LANDING_PAGE_VIEW", "Landing Page"),
            ("WHATSAPP_STARTED", "WhatsApp Started"),
            ("WHATSAPP_ENGAGED", "Patient Replied"),
            ("SLOT_CHECKED", "Checked Slots"),
            ("BOOKING_CONFIRMED", "Booked"),
            ("PATIENT_ATTENDED", "Attended"),
            ("TREATMENT_ACCEPTED", "Treatment Accepted"),
        ]

        funnel = []
        biggest_leak = {"stage": None, "drop_rate": 0}

        for i, (stage_key, label) in enumerate(funnel_order):
            count = stage_counts.get(stage_key, 0)
            prev_count = funnel[i - 1]["count"] if i > 0 else count
            drop_rate = round((1 - count / prev_count) * 100, 1) if prev_count > 0 and i > 0 else 0

            funnel.append({
                "stage": stage_key,
                "label": label,
                "count": count,
                "drop_rate": drop_rate,
            })

            if drop_rate > biggest_leak["drop_rate"] and i > 0:
                biggest_leak = {"stage": label, "drop_rate": drop_rate}

        total_tracked = sum(d["count"] for d in funnel)

        leak_recommendations = {
            "Landing Page": "Improve landing page load speed and messaging clarity. Add stronger CTAs.",
            "WhatsApp Started": "Reduce friction in WhatsApp opt-in. Use clearer CTA buttons on landing page.",
            "Patient Replied": "Improve AI receptionist's opening message. Make it more conversational.",
            "Checked Slots": "Patient may not have found suitable times. Offer more slot options.",
            "Booked": "Slot availability might be limited. Consider extending hours or adding days.",
            "Attended": "Improve appointment reminders. Send 24h + 2h reminders via WhatsApp.",
            "Treatment Accepted": "Treatment presentation may need work. Coach doctors on case acceptance.",
        }

        return {
            **period.as_dict(),
            "funnel": funnel,
            "total_stages_tracked": total_tracked,
            "biggest_leak": biggest_leak,
            "recommendation": leak_recommendations.get(
                biggest_leak["stage"], "Review funnel for optimization opportunities"
            ),
        }
