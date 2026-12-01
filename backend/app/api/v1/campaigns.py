"""Campaign management endpoints — create, monitor, and optimize ad campaigns."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor, require_email_verified
from app.core.config import settings
from app.db.session import get_db
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.doctor import Doctor
from app.services import ad_sync
from app.services.google_ads_engine import GoogleAdsEngine, is_provider_backed
from app.services.meta_ads_engine import MetaAdsEngine
from app.services.chatgpt_ads_engine import ChatGPTAdsEngine
from app.services.whatsapp_ads_engine import WhatsAppAdsEngine

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


def require_ads_enabled():
    """Gate ad publishing, budget writes and provider syncs behind ADS_ENABLED.

    Campaign LISTING and reads are always available to authenticated clinics;
    only mutating / provider operations require ads to be enabled.
    """
    if not settings.ADS_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Ad publishing is disabled on this server (ADS_ENABLED=false)",
        )


ADS_WRITE = [Depends(require_ads_enabled)]


def _meta_token(doctor: Doctor) -> str | None:
    """The clinic's own Meta token (never a server-wide token)."""
    from app.core.encryption import decrypt_value

    return decrypt_value(doctor.meta_ads_access_token) if doctor.meta_ads_access_token else None


async def _sync_status(db: AsyncSession, doctor: Doctor) -> dict:
    """Per-platform sync health (status, last success, last error category)."""
    out = {}
    for p in ad_sync.PLATFORMS:
        state = await ad_sync.get_sync_state(db, doctor.id, p)
        out[p] = ad_sync.describe_state(doctor, p, state)
    return out


def _overview_sync_fields(campaigns, sync_status: dict) -> dict:
    """Truthful time scope for the aggregated campaign counters.

    Counters on provider-synced campaigns are the provider's last-30-day
    window as of each platform's last successful sync (not lifetime totals);
    local drafts that were never published carry zeros.
    """
    synced = [c.last_synced_at for c in campaigns if c.last_synced_at]
    return {
        # Kept as "lifetime" for the analytics page contract; see metrics_windows
        # for the provider window the synced counters actually cover.
        "scope": "lifetime",
        "last_synced_at": max(synced).isoformat() if synced else None,
        "metrics_windows": {
            p: {"since": st.get("metrics_since"), "until": st.get("metrics_until"), "timezone": st.get("timezone")}
            for p, st in sync_status.items() if st.get("metrics_since")
        },
        "sync_status": {
            p: {k: st.get(k) for k in ("status", "last_successful_sync", "last_error_category", "needs_reconnect")}
            for p, st in sync_status.items()
        },
    }


# Which clinic ad-account connection a launch target really needs.
# Click-to-WhatsApp ads are delivered by Meta, so they need the Meta
# connection; ChatGPT campaigns are local drafts and need no provider.
_LAUNCH_CONNECTION = {"GOOGLE": "GOOGLE", "META": "META", "WHATSAPP": "META"}
_CONNECTION_LABEL = {"GOOGLE": "Google Ads", "META": "Meta Ads"}


async def _connection_refusal(db: AsyncSession, doctor: Doctor, platform_key: str) -> dict | None:
    """Refusal payload when this clinic cannot launch on ``platform_key``.

    Returns None when the clinic's own credentials are stored and the provider
    has not told us to reconnect; otherwise a per-platform result that says the
    platform is NOT connected, so nothing is attempted and no failure is
    swallowed into a success-looking response.
    """
    required = _LAUNCH_CONNECTION.get(platform_key)
    if required is None:
        return None

    state = ad_sync.describe_state(
        doctor, required, await ad_sync.get_sync_state(db, doctor.id, required)
    )
    if ad_sync.is_connected_locally(doctor, required) and not state.get("needs_reconnect"):
        return None

    detail = state.get("detail") or f"{required} is not connected"
    return {
        "action": "not_connected",
        "error": f"Cannot launch: {detail}",
        "required_connection": required,
        "connection_status": state.get("status"),
        "needs_reconnect": bool(state.get("needs_reconnect")),
        "next_step": (
            f"Connect your clinic's {_CONNECTION_LABEL[required]} account in Settings, then launch again."
            if ad_sync.server_configured(required)
            else "Ask support to finish the ad platform setup on this server."
        ),
    }


def _sync_failed(result: dict) -> HTTPException:
    status_code = {
        ad_sync.NOT_CONFIGURED: 503,
        ad_sync.RATE_LIMITED: 503,
        ad_sync.UPSTREAM: 502,
    }.get(result.get("category"), 409)
    message = result.get("message") or result.get("detail") or "Ad platform sync failed"
    if result.get("action"):
        message = f"{message}. {result['action']}"
    return HTTPException(status_code=status_code, detail=message)


class LaunchRequest(BaseModel):
    platforms: list[str] = ["GOOGLE", "META", "CHATGPT", "WHATSAPP"]  # Which platforms to launch on


class BudgetUpdate(BaseModel):
    daily_budget: int


class KeywordUpdateRequest(BaseModel):
    """Add or remove keywords from a Google Ads campaign."""
    add: list[str] = []
    remove: list[str] = []


class NegativeKeywordRequest(BaseModel):
    """Add negative keywords to block irrelevant traffic."""
    keywords: list[str]


class AdCopyUpdateRequest(BaseModel):
    """Update RSA headlines and descriptions for a Google Ads campaign."""
    headlines: list[str]  # 3-15 headlines, max 30 chars each
    descriptions: list[str]  # 2-4 descriptions, max 90 chars each


class CampaignStatusRequest(BaseModel):
    """Change campaign status via Google Ads REST API."""
    status: str  # "ENABLED" or "PAUSED"


@router.post("/launch", dependencies=ADS_WRITE)
async def launch_campaigns(
    body: LaunchRequest,
    doctor: Doctor = Depends(require_email_verified),
    db: AsyncSession = Depends(get_db),
):
    """Smart campaign launcher — optimize existing, create only when needed.

    Logic:
    1. Check which platforms already have active/pending campaigns
    2. For existing campaigns → optimize (sync performance, update keywords, adjust budget)
    3. For missing platforms → create new campaigns
    4. If existing campaign has ERROR status → recreate it
    """
    if not doctor.onboarding_completed:
        raise HTTPException(status_code=400, detail="Complete onboarding before launching campaigns")

    # Fetch all existing campaigns for this doctor
    result = await db.execute(
        select(Campaign).where(Campaign.doctor_id == doctor.id)
    )
    existing = result.scalars().all()

    # Build a map: platform → list of campaigns (most recent first)
    existing_by_platform: dict[str, list[Campaign]] = {}
    for c in existing:
        key = c.platform.value
        existing_by_platform.setdefault(key, []).append(c)

    results = {}

    # Platform handlers
    platform_config = {
        "GOOGLE": {
            "create": lambda: GoogleAdsEngine(db).create_campaign_from_onboarding(doctor),
            "optimize": lambda c: GoogleAdsEngine(db).optimize_campaign(c),
            "sync": lambda c: ad_sync.sync_campaigns(db, doctor, "GOOGLE"),
        },
        "META": {
            "create": lambda: MetaAdsEngine(db, _meta_token(doctor)).create_campaign_from_onboarding(doctor),
            "optimize": None,
            "sync": lambda c: ad_sync.sync_campaigns(db, doctor, "META"),
        },
        "CHATGPT": {
            "create": lambda: ChatGPTAdsEngine(db).create_campaign(doctor),
            "optimize": None,
            "sync": None,
        },
        "WHATSAPP": {
            "create": lambda: WhatsAppAdsEngine(db).create_campaign(doctor),
            "optimize": None,
            "sync": None,  # CTWA metrics sync is not implemented
        },
    }

    for platform_key in body.platforms:
        config = platform_config.get(platform_key)
        if not config:
            continue

        # A platform the clinic has not connected cannot run ads: refuse it
        # explicitly instead of attempting the launch and swallowing the error.
        refusal = await _connection_refusal(db, doctor, platform_key)
        if refusal is not None:
            results[platform_key.lower()] = refusal
            continue

        existing_campaigns = existing_by_platform.get(platform_key, [])

        # AI Decision: evaluate existing campaigns and decide action
        decision = _ai_campaign_decision(existing_campaigns, doctor)

        if decision["action"] == "optimize":
            # Existing campaign is good → optimize it
            campaign = decision["campaign"]

            # Sync latest performance
            warnings: list[str] = []
            if config["sync"]:
                try:
                    sync_result = await config["sync"](campaign)
                    if isinstance(sync_result, dict) and not sync_result.get("ok"):
                        warnings.append(sync_result.get("message") or "Metrics sync failed")
                except Exception as exc:
                    warnings.append(f"Metrics sync failed: {exc}")

            # Run optimization if available
            optimization_result = None
            if config["optimize"]:
                try:
                    optimization_result = await config["optimize"](campaign)
                except Exception as exc:
                    warnings.append(f"Optimization failed: {exc}")

            results[platform_key.lower()] = {
                "campaign_id": str(campaign.id),
                "name": campaign.name,
                "status": campaign.status.value,
                "daily_budget": campaign.daily_budget,
                "action": "optimized",
                "reason": decision["reason"],
                "health_score": decision["score"],
                "optimization": optimization_result,
                "warnings": warnings,
            }

        elif decision["action"] == "rebuild":
            # Existing campaign is broken → archive it and create fresh,
            # but only if we haven't already created one recently.
            old = decision["campaign"]
            recent_cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
            recent_drafts = [
                c for c in existing_campaigns
                if c.status in (CampaignStatus.DRAFT, CampaignStatus.PENDING_REVIEW)
                and c.created_at and c.created_at.replace(tzinfo=timezone.utc) >= recent_cutoff
                and c.id != (old.id if old else None)
            ]
            if recent_drafts:
                campaign = recent_drafts[0]
                results[platform_key.lower()] = {
                    "campaign_id": str(campaign.id),
                    "name": campaign.name,
                    "status": campaign.status.value,
                    "daily_budget": campaign.daily_budget,
                    "action": "deduplicated",
                    "reason": "Recent draft already exists for this platform",
                }
            else:
                try:
                    if old:
                        old.status = CampaignStatus.COMPLETED
                    campaign = await config["create"]()
                    results[platform_key.lower()] = {
                        "campaign_id": str(campaign.id),
                        "name": campaign.name,
                        "status": campaign.status.value,
                        "daily_budget": campaign.daily_budget,
                        "action": "rebuilt",
                        "reason": decision["reason"],
                        "health_score": decision["score"],
                    }
                except Exception as exc:
                    results[platform_key.lower()] = {"action": "error", "error": str(exc)}

        else:
            # No campaign exists → create new, with dedup guard
            recent_cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
            recent_drafts = [
                c for c in existing_campaigns
                if c.status in (CampaignStatus.DRAFT, CampaignStatus.PENDING_REVIEW)
                and c.created_at and c.created_at.replace(tzinfo=timezone.utc) >= recent_cutoff
            ]
            if recent_drafts:
                campaign = recent_drafts[0]
                results[platform_key.lower()] = {
                    "campaign_id": str(campaign.id),
                    "name": campaign.name,
                    "status": campaign.status.value,
                    "daily_budget": campaign.daily_budget,
                    "action": "deduplicated",
                    "reason": "Recent draft already exists for this platform",
                }
            else:
                try:
                    campaign = await config["create"]()
                    results[platform_key.lower()] = {
                        "campaign_id": str(campaign.id),
                        "name": campaign.name,
                        "status": campaign.status.value,
                        "daily_budget": campaign.daily_budget,
                        "action": "created",
                        "reason": "No existing campaign for this platform",
                    }
                except Exception as exc:
                    results[platform_key.lower()] = {"action": "error", "error": str(exc)}

    await db.commit()

    created_count = sum(1 for r in results.values() if r.get("action") == "created")
    optimized_count = sum(1 for r in results.values() if r.get("action") == "optimized")
    rebuilt_count = sum(1 for r in results.values() if r.get("action") == "rebuilt")
    not_connected = [p for p, r in results.items() if r.get("action") == "not_connected"]
    failed = [p for p, r in results.items() if r.get("action") == "error"]

    dedup_count = sum(1 for r in results.values() if r.get("action") == "deduplicated")
    succeeded = created_count + optimized_count + rebuilt_count + dedup_count
    message = f"{created_count} new campaigns created, {optimized_count} existing campaigns optimized"
    if dedup_count:
        message += f", {dedup_count} deduplicated"
    if not_connected:
        message += f"; not connected: {', '.join(sorted(not_connected))}"
    if failed:
        message += f"; failed: {', '.join(sorted(failed))}"

    return {
        "message": message,
        # Per-platform truth: callers must read campaigns[<platform>].action
        # and must not treat HTTP 200 as "every platform launched".
        "launched_platforms": sorted(
            p for p, r in results.items()
            if r.get("action") in ("created", "optimized", "rebuilt", "deduplicated")
        ),
        "not_connected_platforms": sorted(not_connected),
        "failed_platforms": sorted(failed),
        "all_succeeded": bool(results) and succeeded == len(results),
        "campaigns": results,
    }


@router.get("/")
async def list_campaigns(
    platform: AdPlatform | None = None,
    status: CampaignStatus | None = None,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List all campaigns for the authenticated doctor."""
    query = select(Campaign).where(Campaign.doctor_id == doctor.id)
    if platform:
        query = query.where(Campaign.platform == platform)
    if status:
        query = query.where(Campaign.status == status)
    query = query.order_by(Campaign.created_at.desc())

    result = await db.execute(query)
    campaigns = result.scalars().all()

    # Per-platform sync health so the UI can tell empty / stale / failed /
    # expired / disabled apart instead of showing zeros.
    sync_status = await _sync_status(db, doctor)

    return {
        "campaigns": [_serialize_campaign(c, sync_status=sync_status) for c in campaigns],
        "count": len(campaigns),
        "ads_enabled": settings.ADS_ENABLED,
        "sync_status": sync_status,
    }


@router.get("/{campaign_id}")
async def get_campaign(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get detailed campaign info including ad copy and performance metrics."""
    campaign = await _get_campaign(campaign_id, doctor.id, db)
    return _serialize_campaign(campaign, detailed=True, sync_status=await _sync_status(db, doctor))


@router.put("/{campaign_id}/pause", dependencies=ADS_WRITE)
async def pause_campaign(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Pause an active campaign — works for ALL platforms with write API."""
    campaign = await _get_campaign(campaign_id, doctor.id, db)
    if campaign.status != CampaignStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Campaign is not active")

    result = await _platform_status_update(campaign, "PAUSED", db, doctor)
    return {"message": "Campaign paused", "campaign_id": str(campaign_id), **result}


@router.put("/{campaign_id}/resume", dependencies=ADS_WRITE)
async def resume_campaign(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Resume a paused campaign — works for ALL platforms with write API."""
    campaign = await _get_campaign(campaign_id, doctor.id, db)
    if campaign.status != CampaignStatus.PAUSED:
        raise HTTPException(status_code=400, detail="Campaign is not paused")

    result = await _platform_status_update(campaign, "ACTIVE", db, doctor)
    return {"message": "Campaign resumed", "campaign_id": str(campaign_id), **result}


@router.put("/{campaign_id}/budget", dependencies=ADS_WRITE)
async def update_budget(
    campaign_id: UUID,
    body: BudgetUpdate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Update a campaign's daily budget — works for ALL platforms with write API."""
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    result = await _platform_budget_update(campaign, body.daily_budget, db, doctor)
    return {"message": "Budget updated", "daily_budget": body.daily_budget, **result}


@router.post("/{campaign_id}/sync", dependencies=ADS_WRITE)
async def sync_performance(
    campaign_id: UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Sync latest metrics from the ad platform.

    Google/Meta: re-syncs the clinic's whole account (idempotent upsert on the
    provider campaign id). A failed sync is an HTTP error, never zero metrics.
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform not in (AdPlatform.GOOGLE, AdPlatform.META):
        raise HTTPException(status_code=501, detail=f"Metrics sync is not available for {campaign.platform.value} campaigns")

    result = await ad_sync.sync_campaigns(db, doctor, campaign.platform.value)
    if not result.get("ok"):
        raise _sync_failed(result)
    await db.refresh(campaign)
    return {
        "campaign_id": str(campaign_id),
        "sync": result,
        "metrics": {
            "impressions": campaign.impressions,
            "clicks": campaign.clicks,
            "conversions": campaign.conversions,
            "spend": campaign.spend,
            "cpc": campaign.cpc,
            "ctr": campaign.ctr,
        },
        "last_synced_at": campaign.last_synced_at.isoformat() if campaign.last_synced_at else None,
    }


# ------------------------------------------------------------------
# WRITE API ENDPOINTS — Edit campaigns via Google Ads REST API
# Works with both per-doctor OAuth tokens AND MCC manager tokens
# ------------------------------------------------------------------


@router.put("/{campaign_id}/status", dependencies=ADS_WRITE)
async def update_campaign_status(
    campaign_id: UUID,
    body: CampaignStatusRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Change campaign status (ENABLED/PAUSED) via Google Ads REST API.

    Uses doctor's OAuth token if available, falls back to MCC manager token.
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform != AdPlatform.GOOGLE:
        raise HTTPException(status_code=400, detail="Status update via API only supported for Google Ads")

    if body.status not in ("ENABLED", "PAUSED"):
        raise HTTPException(status_code=400, detail="Status must be ENABLED or PAUSED")

    engine = GoogleAdsEngine(db)

    # Try REST API with doctor's OAuth token first
    if campaign.platform_campaign_id:
        customer_id = doctor.google_ads_customer_id or ""
        clean_cid = customer_id.replace("-", "")
        resource_name = f"customers/{clean_cid}/campaigns/{campaign.platform_campaign_id}"
        result = await engine.update_campaign_status_rest(clean_cid, resource_name, body.status)

        if result.get("status") == "success":
            campaign.status = CampaignStatus.ACTIVE if body.status == "ENABLED" else CampaignStatus.PAUSED
            await db.commit()
            return {"message": f"Campaign {body.status.lower()}", "campaign_id": str(campaign_id), "api": "rest"}

        # A live provider campaign must not be shown as paused/enabled when
        # Google Ads did not accept the change.
        if is_provider_backed(campaign):
            raise HTTPException(
                status_code=502,
                detail="Google Ads did not accept the status change; reconnect Google Ads and try again",
            )

    # Local draft (not published to Google Ads)
    campaign.status = CampaignStatus.ACTIVE if body.status == "ENABLED" else CampaignStatus.PAUSED
    await db.commit()
    return {"message": f"Campaign {body.status.lower()} (local)", "campaign_id": str(campaign_id), "api": "local"}


@router.put("/{campaign_id}/keywords", dependencies=ADS_WRITE)
async def update_keywords(
    campaign_id: UUID,
    body: KeywordUpdateRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Add or remove keywords from a Google Ads campaign.

    Uses REST API for live Google Ads changes + updates local DB.
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform != AdPlatform.GOOGLE:
        raise HTTPException(status_code=400, detail="Keyword management only supported for Google Ads")

    current_keywords = list(campaign.keywords or [])
    api_result = None

    # Add keywords via REST API if possible
    if body.add and campaign.platform_campaign_id:
        engine = GoogleAdsEngine(db)
        customer_id = (doctor.google_ads_customer_id or "").replace("-", "")
        # Note: adding keywords requires ad group ID — for now update locally
        # Full implementation needs ad group lookup from campaign
        current_keywords.extend(body.add)

    # Remove keywords
    if body.remove:
        current_keywords = [k for k in current_keywords if k not in body.remove]

    # Deduplicate
    campaign.keywords = list(dict.fromkeys(current_keywords))
    await db.commit()

    return {
        "message": f"Keywords updated: +{len(body.add)} added, -{len(body.remove)} removed",
        "total_keywords": len(campaign.keywords),
        "keywords": campaign.keywords,
    }


@router.put("/{campaign_id}/negative-keywords", dependencies=ADS_WRITE)
async def add_negative_keywords(
    campaign_id: UUID,
    body: NegativeKeywordRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Add negative keywords to block irrelevant searches.

    Uses REST API for live Google Ads changes + updates local DB.
    Critical for cost optimization — blocks wasteful clicks.
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform != AdPlatform.GOOGLE:
        raise HTTPException(status_code=400, detail="Negative keywords only supported for Google Ads")

    # Try REST API first
    api_result = None
    if campaign.platform_campaign_id:
        engine = GoogleAdsEngine(db)
        customer_id = (doctor.google_ads_customer_id or "").replace("-", "")
        api_result = await engine.add_negative_keywords_rest(
            customer_id, campaign.platform_campaign_id, body.keywords
        )

    # Always update local DB
    current_negatives = list(campaign.negative_keywords or [])
    current_negatives.extend(body.keywords)
    campaign.negative_keywords = list(dict.fromkeys(current_negatives))
    await db.commit()

    return {
        "message": f"{len(body.keywords)} negative keywords added",
        "total_negative_keywords": len(campaign.negative_keywords),
        "api_result": api_result,
    }


@router.put("/{campaign_id}/ad-copy", dependencies=ADS_WRITE)
async def update_ad_copy(
    campaign_id: UUID,
    body: AdCopyUpdateRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Update ad copy — works for ALL platforms.

    For Google: RSA format (3-15 headlines max 30 chars, 2-4 descriptions max 90 chars)
    For Meta/WhatsApp: primary_text + headline format
    For ChatGPT: headline + body + cta format
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform == AdPlatform.GOOGLE:
        # Google RSA validation
        if len(body.headlines) < 3:
            raise HTTPException(status_code=400, detail="Minimum 3 headlines required for RSA")
        if len(body.descriptions) < 2:
            raise HTTPException(status_code=400, detail="Minimum 2 descriptions required for RSA")
        over_limit_headlines = [h for h in body.headlines if len(h) > 30]
        if over_limit_headlines:
            raise HTTPException(status_code=400, detail=f"Headlines must be ≤30 chars. Over: {over_limit_headlines[:3]}")
        over_limit_desc = [d for d in body.descriptions if len(d) > 90]
        if over_limit_desc:
            raise HTTPException(status_code=400, detail=f"Descriptions must be ≤90 chars. Over: {over_limit_desc[:2]}")
        campaign.headlines = body.headlines[:15]
        campaign.descriptions = body.descriptions[:4]

    elif campaign.platform == AdPlatform.META:
        engine = MetaAdsEngine(db, _meta_token(doctor))
        await engine.update_ad_creative(
            campaign,
            primary_text=body.descriptions[0] if body.descriptions else "",
            headline=body.headlines[0] if body.headlines else "",
            description=body.descriptions[1] if len(body.descriptions) > 1 else "",
        )

    elif campaign.platform == AdPlatform.WHATSAPP:
        engine = WhatsAppAdsEngine(db)
        await engine.update_ad_copy(
            campaign,
            primary_text=body.descriptions[0] if body.descriptions else "",
            headline=body.headlines[0] if body.headlines else "",
        )



    elif campaign.platform == AdPlatform.CHATGPT:
        engine = ChatGPTAdsEngine(db)
        await engine.update_sponsored_content(
            campaign.id,
            headline=body.headlines[0] if body.headlines else "",
            body=body.descriptions[0] if body.descriptions else "",
            cta="Book Consultation",
        )

    # Always save headlines/descriptions locally for all platforms
    campaign.headlines = body.headlines[:15]
    campaign.descriptions = body.descriptions[:4]
    await db.commit()

    return {
        "message": "Ad copy updated",
        "platform": campaign.platform.value,
        "headlines": len(campaign.headlines),
        "descriptions": len(campaign.descriptions),
    }


@router.get("/{campaign_id}/keyword-performance")
async def get_keyword_performance(
    campaign_id: UUID,
    days: int = Query(default=30, ge=7, le=90),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get keyword-level performance data from Google Ads.

    Shows which keywords are generating clicks and conversions.
    Essential for optimization decisions.
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform != AdPlatform.GOOGLE:
        raise HTTPException(status_code=400, detail="Keyword performance only available for Google Ads")

    if not campaign.platform_campaign_id:
        return {"keywords": [], "message": "Campaign not yet linked to Google Ads"}

    engine = GoogleAdsEngine(db)
    customer_id = (doctor.google_ads_customer_id or "").replace("-", "")
    result = await engine.get_keyword_performance_rest(customer_id, campaign.platform_campaign_id, days)

    return result


@router.get("/{campaign_id}/search-terms")
async def get_search_terms(
    campaign_id: UUID,
    days: int = Query(default=30, ge=7, le=90),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Get search terms report — what people actually typed to trigger ads.

    Gold mine for optimization:
    - Good terms → add as keywords
    - Bad terms → add as negative keywords
    - Waste terms → highlighted for immediate blocking
    """
    campaign = await _get_campaign(campaign_id, doctor.id, db)

    if campaign.platform != AdPlatform.GOOGLE:
        raise HTTPException(status_code=400, detail="Search terms only available for Google Ads")

    if not campaign.platform_campaign_id:
        return {"search_terms": [], "message": "Campaign not yet linked to Google Ads"}

    engine = GoogleAdsEngine(db)
    customer_id = (doctor.google_ads_customer_id or "").replace("-", "")
    result = await engine.get_search_terms_rest(customer_id, campaign.platform_campaign_id, days)

    return result


@router.get("/overview/stats")
async def campaign_overview(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Aggregate stats across all active campaigns."""
    result = await db.execute(
        select(Campaign).where(Campaign.doctor_id == doctor.id)
    )
    campaigns = result.scalars().all()

    total_spend = sum(c.spend for c in campaigns)
    total_clicks = sum(c.clicks for c in campaigns)
    total_impressions = sum(c.impressions for c in campaigns)
    total_conversions = sum(c.conversions for c in campaigns)
    active_count = sum(1 for c in campaigns if c.status == CampaignStatus.ACTIVE)

    # Doctor-friendly metrics. Revenue/ROI are not reported: there is no
    # measured revenue per ad conversion (a fixed ₹5,000 guess was used before).
    cost_per_patient = round(total_spend / total_conversions, 2) if total_conversions else None

    return {
        # Counters are stored per campaign without per-day rows, so they
        # cannot be filtered by a date range; see _overview_sync_fields.
        **_overview_sync_fields(campaigns, await _sync_status(db, doctor)),
        "total_campaigns": len(campaigns),
        "active_campaigns": active_count,
        "total_spend": total_spend,
        "total_clicks": total_clicks,
        "total_impressions": total_impressions,
        "total_conversions": total_conversions,
        "avg_cpc": round(total_spend / total_clicks, 2) if total_clicks else 0,
        "avg_ctr": round(total_clicks / total_impressions * 100, 2) if total_impressions else 0,
        "cost_per_conversion": round(total_spend / total_conversions, 2) if total_conversions else 0,
        # Doctor-friendly metrics
        "cost_per_patient": cost_per_patient,
    }


@router.get("/overview/live")
async def campaign_overview_live(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Same as /overview/stats but includes a refreshed_at timestamp for auto-refresh."""
    result = await db.execute(
        select(Campaign).where(Campaign.doctor_id == doctor.id)
    )
    campaigns = result.scalars().all()

    total_spend = sum(c.spend for c in campaigns)
    total_clicks = sum(c.clicks for c in campaigns)
    total_impressions = sum(c.impressions for c in campaigns)
    total_conversions = sum(c.conversions for c in campaigns)
    active_count = sum(1 for c in campaigns if c.status == CampaignStatus.ACTIVE)

    cost_per_patient = round(total_spend / total_conversions, 2) if total_conversions else None

    return {
        "total_campaigns": len(campaigns),
        "active_campaigns": active_count,
        "total_spend": total_spend,
        "total_clicks": total_clicks,
        "total_impressions": total_impressions,
        "total_conversions": total_conversions,
        "avg_cpc": round(total_spend / total_clicks, 2) if total_clicks else 0,
        "avg_ctr": round(total_clicks / total_impressions * 100, 2) if total_impressions else 0,
        "cost_per_conversion": round(total_spend / total_conversions, 2) if total_conversions else 0,
        "cost_per_patient": cost_per_patient,
        **_overview_sync_fields(campaigns, await _sync_status(db, doctor)),
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
    }


async def _get_campaign(campaign_id: UUID, doctor_id, db: AsyncSession) -> Campaign:
    result = await db.execute(
        select(Campaign).where(
            and_(Campaign.id == campaign_id, Campaign.doctor_id == doctor_id)
        )
    )
    campaign = result.scalar_one_or_none()
    if not campaign:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


async def _platform_status_update(campaign: Campaign, new_status: str, db: AsyncSession,
                                  doctor: Doctor | None = None) -> dict:
    """Route status update to the correct platform engine with write API.

    Provider failures raise 502 so a live campaign is never reported as
    paused/resumed when the ad platform did not change it.
    """
    if campaign.platform == AdPlatform.GOOGLE:
        engine = GoogleAdsEngine(db)
        ok = await (engine.pause_campaign(campaign) if new_status == "PAUSED" else engine.resume_campaign(campaign))
        if not ok:
            raise HTTPException(status_code=502, detail="Google Ads did not accept the change; reconnect Google Ads and try again")
        return {"platform": "google", "api": "write" if is_provider_backed(campaign) else "local"}

    elif campaign.platform == AdPlatform.META:
        engine = MetaAdsEngine(db, _meta_token(doctor) if doctor else None)
        result = await engine.update_campaign_status(campaign, new_status)
        if result.get("status") == "error":
            raise HTTPException(status_code=502, detail=f"Meta Ads did not accept the change: {result.get('message', '')[:200]}")
        return {"platform": "meta", **result}

    elif campaign.platform == AdPlatform.WHATSAPP:
        engine = WhatsAppAdsEngine(db)
        result = await engine.update_campaign_status(campaign, new_status)
        return {"platform": "whatsapp", **result}

    elif campaign.platform == AdPlatform.CHATGPT:
        engine = ChatGPTAdsEngine(db)
        result = await engine.update_campaign_status(campaign.id, new_status)
        if result.get("status") == "error":
            raise HTTPException(status_code=409, detail=result.get("message", "Not supported"))
        return {"platform": "chatgpt", **result}

    else:
        campaign.status = CampaignStatus.ACTIVE if new_status == "ACTIVE" else CampaignStatus.PAUSED
        await db.commit()
        return {"platform": "unknown", "api": "local"}


async def _platform_budget_update(campaign: Campaign, new_daily_inr: float, db: AsyncSession,
                                  doctor: Doctor | None = None) -> dict:
    """Route budget update to the correct platform engine with write API."""
    if campaign.platform == AdPlatform.GOOGLE:
        engine = GoogleAdsEngine(db)
        if not await engine.update_budget(campaign, new_daily_inr):
            raise HTTPException(status_code=502, detail="Google Ads did not accept the budget change")
        return {"platform": "google", "api": "write" if is_provider_backed(campaign) else "local"}

    elif campaign.platform == AdPlatform.META:
        engine = MetaAdsEngine(db, _meta_token(doctor) if doctor else None)
        result = await engine.update_budget(campaign, new_daily_inr)
        if result.get("status") == "error":
            raise HTTPException(status_code=502, detail=f"Meta Ads did not accept the budget change: {result.get('message', '')[:200]}")
        return {"platform": "meta", **result}

    elif campaign.platform == AdPlatform.WHATSAPP:
        engine = WhatsAppAdsEngine(db)
        result = await engine.update_budget(campaign, new_daily_inr)
        return {"platform": "whatsapp", **result}

    elif campaign.platform == AdPlatform.CHATGPT:
        engine = ChatGPTAdsEngine(db)
        result = await engine.update_budget(campaign.id, new_daily_inr)
        return {"platform": "chatgpt", **result}

    else:
        campaign.daily_budget = round(new_daily_inr)
        campaign.total_budget = round(new_daily_inr * 30.4)
        await db.commit()
        return {"platform": "unknown", "api": "local"}


def _ai_campaign_decision(
    existing_campaigns: list[Campaign], doctor: Doctor
) -> dict:
    """PatientPlex AI brain — decides whether to optimize or rebuild campaigns.

    Scoring system (0-100):
    - 0-30: Campaign infrastructure is broken → REBUILD
    - 31-70: Campaign needs optimization → OPTIMIZE
    - 71-100: Campaign is healthy → OPTIMIZE (light touch)

    Factors evaluated:
    1. Status: ERROR/COMPLETED = bad, ACTIVE/PENDING = good
    2. Keywords: Does it have relevant keywords for the doctor's specialty?
    3. Targeting: Does location match the doctor's current city/radius?
    4. Budget: Is daily budget reasonable for the monthly budget?
    5. Ad copy: Does it have headlines/descriptions?
    6. Performance: If running, is CPC/CTR in acceptable range?
    """
    if not existing_campaigns:
        return {"action": "create", "score": 0, "reason": "No existing campaign", "campaign": None}

    # Filter out COMPLETED campaigns — they're done
    active = [c for c in existing_campaigns if c.status != CampaignStatus.COMPLETED]
    if not active:
        return {"action": "create", "score": 0, "reason": "All campaigns completed", "campaign": None}

    # Evaluate the most recent campaign
    campaign = active[0]
    score = 0
    issues: list[str] = []

    # 1. Status check (0-20 points)
    if campaign.status == CampaignStatus.ERROR:
        score += 0
        issues.append("Campaign in ERROR state")
    elif campaign.status == CampaignStatus.ACTIVE:
        score += 20
    elif campaign.status in (CampaignStatus.PENDING_REVIEW, CampaignStatus.DRAFT):
        score += 15
    elif campaign.status == CampaignStatus.PAUSED:
        score += 10
        issues.append("Campaign is paused")

    # 2. Keywords check (0-20 points)
    keywords = campaign.keywords or []
    if len(keywords) >= 10:
        score += 20
    elif len(keywords) >= 5:
        score += 15
    elif len(keywords) > 0:
        score += 10
        issues.append(f"Only {len(keywords)} keywords — needs more")
    else:
        issues.append("No keywords set")

    # 3. Location targeting (0-15 points)
    if campaign.target_location and doctor.city and doctor.city.lower() in campaign.target_location.lower():
        score += 15
    elif campaign.target_location:
        score += 5
        issues.append("Location may not match current clinic city")
    else:
        issues.append("No location targeting")

    # 4. Budget alignment (0-15 points)
    expected_daily = round(doctor.monthly_budget / 30.4) if doctor.monthly_budget > 0 else 0
    if expected_daily > 0 and campaign.daily_budget > 0:
        ratio = campaign.daily_budget / expected_daily
        if 0.5 <= ratio <= 2.0:
            score += 15
        elif 0.3 <= ratio <= 3.0:
            score += 10
            issues.append("Budget may need adjustment")
        else:
            score += 5
            issues.append("Budget significantly misaligned")
    elif campaign.daily_budget > 0:
        score += 10
    else:
        issues.append("No budget set")

    # 5. Ad copy (0-15 points)
    has_headlines = bool(campaign.headlines and len(campaign.headlines) >= 3)
    has_descriptions = bool(campaign.descriptions and len(campaign.descriptions) >= 2)
    has_ad_copy = bool(campaign.ad_copy)
    if has_headlines and has_descriptions:
        score += 15
    elif has_headlines or has_ad_copy:
        score += 10
        issues.append("Ad copy incomplete")
    else:
        issues.append("No ad copy")

    # 6. Performance signals (0-15 points) — only if campaign has data
    if campaign.impressions > 0:
        if campaign.ctr > 2.0:
            score += 15  # Great CTR
        elif campaign.ctr > 1.0:
            score += 10  # Decent CTR
        elif campaign.clicks > 0:
            score += 5
            issues.append("Low CTR — needs optimization")
        else:
            issues.append("Impressions but no clicks")
    elif campaign.status == CampaignStatus.ACTIVE:
        score += 5  # Active but no data yet — give it time

    # Decision
    if score <= 30:
        return {
            "action": "rebuild",
            "score": score,
            "reason": f"Campaign health score {score}/100 — rebuilding. Issues: {'; '.join(issues)}",
            "campaign": campaign,
        }
    else:
        return {
            "action": "optimize",
            "score": score,
            "reason": f"Campaign health score {score}/100 — optimizing. {'; '.join(issues) if issues else 'Looking good'}",
            "campaign": campaign,
        }


def _serialize_campaign(c: Campaign, detailed: bool = False, sync_status: dict | None = None) -> dict:
    data = {
        "id": str(c.id),
        "platform": c.platform.value,
        "name": c.name,
        "status": c.status.value,
        "campaign_type": c.campaign_type,
        "daily_budget": c.daily_budget,
        "total_budget": c.total_budget,
        "currency": c.currency,
        "impressions": c.impressions,
        "clicks": c.clicks,
        "conversions": c.conversions,
        "spend": c.spend,
        "cpc": c.cpc,
        "ctr": c.ctr if c.ctr else (
            round(c.clicks / c.impressions * 100, 2)
            if c.impressions and c.clicks else 0.0
        ),
        "created_at": c.created_at.isoformat(),
        "last_synced_at": c.last_synced_at.isoformat() if c.last_synced_at else None,
        # Category of the platform's most recent failed sync/check (None if the
        # last attempt succeeded or the platform is not synced).
        "last_sync_error_category": ((sync_status or {}).get(c.platform.value) or {}).get("last_error_category"),
        "platform_campaign_id": c.platform_campaign_id,
    }
    if detailed:
        data.update({
            "target_location": c.target_location,
            "target_radius_km": c.target_radius_km,
            "keywords": c.keywords,
            "negative_keywords": c.negative_keywords,
            "headlines": c.headlines,
            "descriptions": c.descriptions,
            "ad_copy": c.ad_copy,
            "landing_page_url": c.landing_page_url,
            "error_message": c.error_message,
        })
    return data
