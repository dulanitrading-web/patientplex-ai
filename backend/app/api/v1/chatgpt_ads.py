"""ChatGPT Ads endpoints — truthful status and local drafts only.

PatientPlex does not create, launch or fund campaigns on OpenAI. The only
outbound call is the read-only status check in ``check_chatgpt_ads_status``.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.api.v1.campaigns import _get_campaign
from app.db.session import get_db
from app.models.doctor import Doctor
from app.services.chatgpt_ads_engine import (
    NOT_SUPPORTED_MESSAGE,
    ChatGPTAdsEngine,
    check_chatgpt_ads_status,
)

router = APIRouter(prefix="/chatgpt-ads", tags=["chatgpt-ads"])


class CreateCampaignRequest(BaseModel):
    campaign_type: str = "SPONSORED_ANSWER"
    bid_strategy: str = "balanced"


class GenerateContentRequest(BaseModel):
    treatment: str


def _found(result: dict) -> dict:
    if result.get("error") == "Campaign not found":
        raise HTTPException(status_code=404, detail="Campaign not found")
    return result


@router.get("/status")
async def chatgpt_ads_status(
    refresh: bool = False,
    doctor: Doctor = Depends(get_current_doctor),
):
    """Integration status: not_configured / misconfigured / credentials_invalid /
    not_eligible / not_supported / error / connected (only after a successful
    read-only GET /ad_account)."""
    return await check_chatgpt_ads_status(use_cache=not refresh)


@router.post("/campaigns")
async def create_chatgpt_campaign(
    body: CreateCampaignRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Save a local ChatGPT Ads campaign draft. Nothing is sent to OpenAI."""
    if not doctor.onboarding_completed:
        raise HTTPException(
            status_code=400, detail="Complete onboarding before creating campaigns"
        )

    engine = ChatGPTAdsEngine(db)
    campaign = await engine.create_campaign(
        doctor,
        campaign_type=body.campaign_type,
        bid_strategy=body.bid_strategy,
    )
    await db.commit()

    return {
        "message": "ChatGPT Ads draft saved locally",
        "note": NOT_SUPPORTED_MESSAGE,
        "campaign_id": str(campaign.id),
        "name": campaign.name,
        "status": campaign.status.value,
        "daily_budget": campaign.daily_budget,
    }


@router.get("/campaigns/{campaign_id}/performance")
async def get_performance(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Locally stored metrics for one of the doctor's ChatGPT drafts."""
    return _found(await ChatGPTAdsEngine(db).get_campaign_performance(campaign_id, doctor.id))


@router.post("/campaigns/{campaign_id}/optimize-keywords")
async def optimize_keywords(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Keyword suggestions from the static specialty list."""
    return _found(await ChatGPTAdsEngine(db).optimize_keywords(campaign_id, doctor.id))


@router.post("/generate-content")
async def generate_content(
    body: GenerateContentRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Template sponsored-answer draft from the doctor's own profile."""
    return await ChatGPTAdsEngine(db).generate_sponsored_content(doctor, body.treatment)


@router.put("/campaigns/{campaign_id}/pause")
async def pause_campaign(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Mark a local ChatGPT draft as paused."""
    return _found(await ChatGPTAdsEngine(db).pause_campaign(campaign_id, doctor.id))


@router.put("/campaigns/{campaign_id}/resume")
async def resume_campaign(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Activation is not supported: PatientPlex has no OpenAI campaign to resume."""
    await _get_campaign(campaign_id, doctor.id, db)  # 404 unless it is our campaign
    raise HTTPException(status_code=409, detail=NOT_SUPPORTED_MESSAGE)


@router.get("/keyword-suggestions")
async def keyword_suggestions(
    specialty: str,
    location: str | None = None,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get keyword suggestions for ChatGPT ad targeting."""
    return await ChatGPTAdsEngine(db).get_keyword_suggestions(specialty, location)


@router.get("/campaigns/{campaign_id}/roi")
async def campaign_roi(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """ROI estimate from locally stored numbers for one of the doctor's drafts."""
    return _found(await ChatGPTAdsEngine(db).calculate_roi(campaign_id, doctor.id))
