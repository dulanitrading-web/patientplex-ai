"""Marketing Brain API — endpoints for the AI marketing orchestrator."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.doctor import Doctor
from app.services.marketing_brain import MarketingBrain
from app.services.performance_marketing_brain import PerformanceMarketingBrain
from app.services.brains.campaign_intelligence import campaign_intelligence

router = APIRouter(prefix="/marketing-brain", tags=["marketing-brain"])

brain = MarketingBrain()


# ─── NEW: Real Performance Marketing Intelligence ───

@router.get("/audit")
async def audit_my_account(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Full account audit — like a senior performance marketer's first-day analysis.

    Analyzes existing campaigns, identifies gaps, scores health, and generates
    a prioritized action plan with budget recommendations.
    """
    pmb = PerformanceMarketingBrain(db)
    return await pmb.audit_account(doctor.id)


@router.post("/smart-budget")
async def smart_budget_allocation(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Allocate budget intelligently based on real performance data.

    Unlike equal-split, this weights budget by: campaign performance score,
    treatment value tier, and conversion efficiency.
    """
    pmb = PerformanceMarketingBrain(db)
    return await pmb.allocate_budget(doctor.id)


@router.get("/intelligence")
async def campaign_intelligence_analysis(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Full campaign intelligence analysis — the MASTER brain.

    Analyzes all campaigns and returns:
    - Which Google networks to enable (Search, Display, Partners, YouTube, PMax)
    - Optimal bidding strategy per campaign
    - Budget reallocation from losers to winners
    - Keyword-level actions (scale, pause, negate)
    - Meta campaign strategy (WhatsApp vs Lead Gen vs Retargeting)
    - Prioritized action list (what to do first)
    """
    from sqlalchemy import select
    from app.models.campaign import Campaign, AdPlatform, CampaignStatus

    result = await db.execute(
        select(Campaign).where(
            Campaign.doctor_id == doctor.id,
            Campaign.status.notin_([
                CampaignStatus.COMPLETED,
                CampaignStatus.DRAFT,
            ]),
            Campaign.platform_campaign_id.isnot(None),
        )
    )
    campaigns = result.scalars().all()

    campaign_data = []
    for c in campaigns:
        ctr_pct = c.ctr if c.ctr else (
            round(c.clicks / c.impressions * 100, 2)
            if c.impressions and c.clicks else 0.0
        )
        campaign_data.append({
            "name": c.name,
            "campaign_type": c.campaign_type or "SEARCH",
            "platform": c.platform.value,
            "status": c.status.value,
            "daily_budget_inr": c.daily_budget,
            "spend_inr": c.spend,
            "clicks": c.clicks,
            "impressions": c.impressions,
            "conversions": c.conversions,
            "cpc": c.cpc,
            "ctr": ctr_pct,
            "bid_strategy": c.campaign_type or "MAXIMIZE_CLICKS",
            "keywords": c.keywords or [],
        })

    from app.models.call_log import ConversionEvent
    from sqlalchemy import func, and_

    internal_result = await db.execute(
        select(func.count(ConversionEvent.id)).where(
            ConversionEvent.doctor_id == doctor.id,
        )
    )
    internal_conversions = internal_result.scalar() or 0

    specialty = doctor.specialty.value if doctor.specialty else "DENTIST"
    monthly_budget = doctor.monthly_budget or 0

    analysis = campaign_intelligence.analyze_and_decide(campaign_data, monthly_budget, specialty)
    analysis["doctor_id"] = str(doctor.id)
    analysis["clinic_name"] = doctor.clinic_name
    analysis["monthly_budget"] = monthly_budget

    ad_platform_conversions = sum(c.get("conversions", 0) for c in campaign_data)
    if ad_platform_conversions > 0 and internal_conversions == 0:
        analysis.setdefault("account_health", {}).setdefault("issues", []).insert(0, {
            "severity": "HIGH",
            "issue": "Ad platforms report conversions but PatientPlex has tracked none internally",
            "action": "Verify conversion tracking is wired up — ensure appointment bookings fire conversion events",
        })

    analysis["internal_conversions"] = internal_conversions

    return analysis


@router.get("/network-guide")
async def network_selection_guide(
    doctor: Doctor = Depends(get_current_doctor),
):
    """Get the complete guide on when to use each Google network.

    Returns decision matrix for: Search, Search Partners, Display,
    YouTube, and Performance Max — with rules for when to enable each.
    """
    from app.services.brains.campaign_intelligence import NETWORK_DECISION_MATRIX
    return {
        "networks": NETWORK_DECISION_MATRIX,
        "doctor_budget": doctor.monthly_budget,
        "recommendation": (
            "Start with Google Search only. Add Display retargeting at ₹30K+/month. "
            "Enable Search Partners once Search CTR >3%. "
            "Add YouTube at ₹50K+. Consider PMax at 30+ conversions/month."
        ),
    }


@router.get("/meta-guide")
async def meta_campaign_guide(
    doctor: Doctor = Depends(get_current_doctor),
):
    """Get the Meta campaign intelligence guide.

    Shows which Meta campaigns to run, expected costs, and when to use each type.
    """
    from app.services.brains.campaign_intelligence import META_CAMPAIGN_INTELLIGENCE
    return {
        "campaign_types": META_CAMPAIGN_INTELLIGENCE,
        "top_recommendation": (
            "For Indian clinics: Click-to-WhatsApp > Retargeting > Lead Gen > Awareness. "
            "WhatsApp has 35% conversion to appointment vs 15% for lead forms."
        ),
    }


@router.get("/bidding-guide")
async def bidding_strategy_guide(
    doctor: Doctor = Depends(get_current_doctor),
):
    """Get the bidding strategy intelligence guide.

    Shows when to use each bidding strategy on Google and Meta
    based on account maturity and data volume.
    """
    from app.services.brains.campaign_intelligence import BIDDING_INTELLIGENCE
    return {
        "strategies": BIDDING_INTELLIGENCE,
        "progression": (
            "Manual CPC → Maximize Clicks → Maximize Conversions → Target CPA → Target ROAS. "
            "Never skip steps — each stage needs data from the previous one."
        ),
    }


# ─── Legacy endpoints ───
# These take a clinic id in the path. They previously had no authentication at
# all; the path id must now match the caller's own clinic (404 otherwise).


def _own_clinic(doctor_id: UUID, doctor: Doctor) -> UUID:
    if doctor_id != doctor.id:
        raise HTTPException(status_code=404, detail="Clinic not found")
    return doctor.id


@router.get("/health-score/{doctor_id}")
async def clinic_health_score(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Get the overall marketing health score for a clinic."""
    return await brain.get_clinic_health_score(_own_clinic(doctor_id, doctor), db)


@router.post("/optimize-budget/{doctor_id}")
async def optimize_budget(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Run budget allocation optimization across all ad channels."""
    return await brain.optimize_budget_allocation(_own_clinic(doctor_id, doctor), db)


@router.get("/patient-persona/{doctor_id}")
async def patient_persona(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Get the AI-built patient persona for targeting."""
    return await brain.build_patient_persona(_own_clinic(doctor_id, doctor), db)


@router.post("/optimize-bids/{doctor_id}")
async def optimize_bids(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Run real-time bid optimization."""
    return await brain.optimize_bids(_own_clinic(doctor_id, doctor), db)


@router.post("/optimize-creatives/{doctor_id}/{campaign_id}")
async def optimize_creatives(
    doctor_id: UUID, campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Run creative A/B test optimization for a campaign."""
    from app.api.v1.campaigns import _get_campaign
    owner_id = _own_clinic(doctor_id, doctor)
    await _get_campaign(campaign_id, owner_id, db)  # 404 unless the campaign is ours
    return await brain.optimize_creatives(owner_id, campaign_id, db)


@router.get("/anomalies/{doctor_id}")
async def detect_anomalies(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Detect performance anomalies across all channels."""
    return await brain.detect_anomalies(_own_clinic(doctor_id, doctor), db)


@router.get("/competitors/{doctor_id}")
async def analyze_competitors(
    doctor_id: UUID,
    location: str = "Mumbai",
    specialty: str = "dental",
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Analyze competitor ad strategies in the local market."""
    return await brain.analyze_competitors(_own_clinic(doctor_id, doctor), location, specialty, db)


@router.get("/forecast/{doctor_id}")
async def forecast(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Predict next month's patient volume and revenue."""
    return await brain.predict_monthly_performance(_own_clinic(doctor_id, doctor), db)


@router.post("/daily-optimization/{doctor_id}")
async def daily_optimization(
    doctor_id: UUID, doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Run the full daily optimization cycle."""
    return await brain.run_daily_optimization(_own_clinic(doctor_id, doctor), db)


@router.post("/patient-journey/{doctor_id}")
async def patient_journey(
    doctor_id: UUID, phone: str,
    doctor: Doctor = Depends(get_current_doctor), db: AsyncSession = Depends(get_db),
):
    """Orchestrate the patient journey across all channels."""
    return await brain.orchestrate_patient_journey(_own_clinic(doctor_id, doctor), phone, db)
