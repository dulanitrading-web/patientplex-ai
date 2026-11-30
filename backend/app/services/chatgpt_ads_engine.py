"""ChatGPT Ads — local campaign drafts plus a read-only credential check.

What exists upstream (checked 2026-11-30):
- OpenAI runs a beta self-serve Ads Manager
  (https://openai.com/index/new-ways-to-buy-chatgpt-ads/) and documents an
  Ads API at https://developers.openai.com/ads: base URL
  https://api.ads.openai.com/v1, ``Authorization: Bearer <Ads API key>``, each
  key scoped to one ad account, and ``GET /ad_account`` to confirm a key works.
- OpenAI's ad policies (https://openai.com/policies/ad-policies/) restrict
  regulated medical services: health advertisers may be approved case by case
  in the US only, and healthcare ads outside the US are generally prohibited.

What PatientPlex does:
- ``check_chatgpt_ads_status`` performs only ``GET /ad_account`` with
  CHATGPT_ADS_API_KEY (never OPENAI_API_KEY) and sends no request body, so no
  clinic, patient or appointment data reaches OpenAI from this module.
- Campaigns are local DRAFT records. PatientPlex does not create, launch, fund
  or activate campaigns on OpenAI.
"""

import hashlib
import logging
import time
from typing import Optional
from uuid import UUID

import httpx
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.doctor import Doctor

logger = logging.getLogger(__name__)

CHATGPT_ADS_DOCS_URL = "https://developers.openai.com/ads"
CHATGPT_ADS_POLICY_URL = "https://openai.com/policies/ad-policies/"
NOT_SUPPORTED_MESSAGE = (
    "PatientPlex does not create or launch ChatGPT Ads campaigns. This is a local "
    "draft only; create and fund campaigns in OpenAI Ads Manager."
)
HEALTHCARE_ELIGIBILITY_NOTE = (
    "OpenAI restricts regulated medical-services ads: health advertisers are approved "
    "case by case in the US only, and healthcare ads outside the US are generally prohibited."
)

_STATUS_CACHE_TTL_SECONDS = 300
_status_cache: dict[str, tuple[float, dict]] = {}


def _status(status: str, detail: str, **extra) -> dict:
    return {
        "status": status,
        "detail": detail,
        "credential_env_var": "CHATGPT_ADS_API_KEY",
        "credential_kind": "OpenAI Ads API key from OpenAI Ads Manager (not the OPENAI_API_KEY model key)",
        "credentials_configured": bool(settings.CHATGPT_ADS_API_KEY),
        "docs_url": CHATGPT_ADS_DOCS_URL,
        "policy_url": CHATGPT_ADS_POLICY_URL,
        "eligibility_note": HEALTHCARE_ELIGIBILITY_NOTE,
        "campaign_management_supported": False,
        **extra,
    }


async def check_chatgpt_ads_status(*, use_cache: bool = True) -> dict:
    """Return the truthful ChatGPT Ads integration status.

    Statuses: not_configured, misconfigured, credentials_invalid, not_eligible,
    not_supported, error, connected. ``connected`` is returned only after a
    successful read-only ``GET /ad_account``.
    """
    key = settings.CHATGPT_ADS_API_KEY
    if not key:
        return _status(
            "not_configured",
            "Not configured: set CHATGPT_ADS_API_KEY to an OpenAI Ads API key from "
            "OpenAI Ads Manager. The OPENAI_API_KEY model key does not work here.",
        )
    if settings.OPENAI_API_KEY and key == settings.OPENAI_API_KEY:
        return _status(
            "misconfigured",
            "CHATGPT_ADS_API_KEY has the same value as OPENAI_API_KEY. ChatGPT Ads needs an "
            "Ads API key from OpenAI Ads Manager, not a model API key.",
        )

    cache_key = hashlib.sha256(f"{settings.CHATGPT_ADS_API_BASE}|{key}".encode()).hexdigest()
    cached = _status_cache.get(cache_key)
    if use_cache and cached and time.monotonic() - cached[0] < _STATUS_CACHE_TTL_SECONDS:
        return cached[1]

    url = f"{settings.CHATGPT_ADS_API_BASE.rstrip('/')}/ad_account"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5)) as client:
            resp = await client.get(url, headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    except httpx.TimeoutException:
        logger.warning("ChatGPT Ads status check timed out")
        return _status("error", "The OpenAI Ads API did not respond (timeout). Try again later.")
    except httpx.HTTPError as exc:
        logger.warning("ChatGPT Ads status check failed: %s", type(exc).__name__)
        return _status("error", "Could not reach the OpenAI Ads API.")

    if resp.status_code == 401:
        result = _status(
            "credentials_invalid",
            "OpenAI rejected CHATGPT_ADS_API_KEY (HTTP 401). Create a new Ads API key in OpenAI Ads Manager.",
        )
    elif resp.status_code == 403:
        result = _status(
            "not_eligible",
            "The Ads API key was recognised but has no access to an ad account (HTTP 403). "
            "Check the account's eligibility and status in OpenAI Ads Manager.",
        )
    elif resp.status_code == 404:
        result = _status(
            "not_supported",
            "The OpenAI Ads API endpoint was not found (HTTP 404); the API may not be available to this account.",
        )
    elif not resp.is_success:
        logger.warning("ChatGPT Ads status check: HTTP %s", resp.status_code)
        return _status("error", f"OpenAI Ads API error (HTTP {resp.status_code}). Try again later.")
    else:
        try:
            account = resp.json()
        except ValueError:
            account = None
        if not isinstance(account, dict):
            return _status("error", "The OpenAI Ads API returned an unreadable response.")
        review = account.get("review") if isinstance(account.get("review"), dict) else {}
        review_status = str(review.get("status") or "").lower() or None
        account_status = str(account.get("status") or "").lower() or None
        name = (
            account.get("account_name") or account.get("brand_name")
            or account.get("legal_name") or account.get("id") or "unnamed"
        )
        summary = {
            "account_id": account.get("id"),
            "account_name": name,
            "account_status": account_status,
            "review_status": review_status,
            "currency_code": account.get("currency_code"),
        }
        if review_status in ("rejected", "denied") or account_status in ("disabled", "suspended", "closed", "rejected"):
            result = _status(
                "not_eligible",
                f"Ad account '{name}' cannot run ads (review: {review_status or 'n/a'}, "
                f"status: {account_status or 'n/a'}).",
                account=summary,
            )
        else:
            result = _status(
                "connected",
                f"Ads API key verified for ad account '{name}' (read-only check). "
                "Campaigns are managed in OpenAI Ads Manager.",
                account=summary,
            )

    _status_cache[cache_key] = (time.monotonic(), result)
    return result


# Health-related query categories that ChatGPT users commonly ask
HEALTH_QUERY_CATEGORIES = {
    "dental": [
        "best dentist near me",
        "teeth whitening cost",
        "dental implant price",
        "root canal treatment",
        "braces cost in {city}",
        "cosmetic dentistry {city}",
        "tooth extraction near me",
        "dental clinic reviews",
    ],
    "dermatology": [
        "skin specialist near me",
        "laser hair removal cost",
        "acne treatment {city}",
        "hair fall treatment",
        "skin whitening treatment",
        "dermatologist near me",
        "PRP treatment cost",
        "chemical peel price",
    ],
    "ophthalmology": [
        "LASIK surgery cost",
        "eye doctor near me",
        "cataract surgery price",
        "best eye hospital {city}",
        "specs removal surgery",
        "glaucoma treatment",
    ],
    "orthopedics": [
        "knee replacement cost",
        "orthopedic doctor near me",
        "joint pain specialist",
        "sports injury doctor {city}",
        "physiotherapy near me",
        "back pain treatment",
    ],
    "gynecology": [
        "gynecologist near me",
        "IVF treatment cost",
        "fertility clinic {city}",
        "prenatal checkup",
        "PCOS treatment",
        "best IVF doctor {city}",
    ],
    "general": [
        "clinic near me",
        "doctor appointment online",
        "health checkup package",
        "full body checkup price",
        "best hospital {city}",
        "specialist doctor near me",
    ],
}

# Bid strategy presets for healthcare verticals
BID_STRATEGIES = {
    "aggressive": {"target_cpa": None, "max_cpc": 50.0, "strategy": "MAXIMIZE_CLICKS"},
    "balanced": {"target_cpa": 200.0, "max_cpc": 30.0, "strategy": "TARGET_CPA"},
    "conservative": {"target_cpa": 100.0, "max_cpc": 15.0, "strategy": "TARGET_CPA"},
}


class ChatGPTAdsEngine:
    """Local ChatGPT Ads campaign drafts for a clinic.

    Nothing here calls OpenAI. Every campaign lookup is scoped to the owning
    doctor. Drafts never leave DRAFT status from PatientPlex.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _get_campaign(self, campaign_id, doctor_id=None) -> Campaign | None:
        conditions = [Campaign.id == campaign_id, Campaign.platform == AdPlatform.CHATGPT]
        if doctor_id is not None:
            conditions.append(Campaign.doctor_id == doctor_id)
        result = await self.db.execute(select(Campaign).where(and_(*conditions)))
        return result.scalar_one_or_none()

    async def create_campaign(
        self,
        doctor: Doctor,
        campaign_type: str = "SPONSORED_ANSWER",
        bid_strategy: str = "balanced",
    ) -> Campaign:
        """Save a local ChatGPT Ads campaign draft (not sent to OpenAI)."""
        specialty = (
            doctor.specialty.value.replace("_", " ").title()
            if doctor.specialty
            else "Healthcare"
        )
        city = doctor.city or "India"

        # Planning figure only: 15% of the monthly budget. Nothing is spent.
        chatgpt_monthly = round(doctor.monthly_budget * 0.15)
        daily_budget = max(round(chatgpt_monthly / 30.4), 150)

        campaign_name = f"PP_CGT_{campaign_type}_{doctor.clinic_name}_{specialty}"
        keywords = self._get_keywords_for_specialty(specialty, city)
        sponsored_content = self._template_sponsored_content(doctor, specialty, city)

        targeting = {
            "query_categories": [specialty.lower().replace(" ", "_")],
            "keywords": keywords[:20],
            "locations": [{"city": city, "country": "IN"}],
            "languages": ["en", "hi"],
            "negative_keywords": ["free", "home remedy", "DIY", "self treatment"],
            "bid_strategy": bid_strategy,
            "bid_config": BID_STRATEGIES.get(bid_strategy, BID_STRATEGIES["balanced"]),
        }

        campaign = Campaign(
            doctor_id=doctor.id,
            platform=AdPlatform.CHATGPT,
            name=campaign_name,
            campaign_type=campaign_type,
            daily_budget=daily_budget,
            total_budget=chatgpt_monthly,
            currency=doctor.currency or "INR",
            target_location=city,
            target_radius_km=doctor.geo_radius_km,
            keywords=keywords,
            target_audiences=targeting,
            ad_copy=sponsored_content,
            landing_page_url=(
                f"https://{doctor.subdomain_slug}.patientplex.ai"
                if doctor.subdomain_slug
                else None
            ),
            status=CampaignStatus.DRAFT,
            error_message=NOT_SUPPORTED_MESSAGE,
        )
        self.db.add(campaign)
        await self.db.flush()
        logger.info("Saved local ChatGPT Ads draft %s", campaign.id)
        return campaign

    async def get_campaign_performance(self, campaign_id: UUID, doctor_id) -> dict:
        """Metrics stored locally. Never synced from OpenAI."""
        campaign = await self._get_campaign(campaign_id, doctor_id)
        if not campaign:
            return {"error": "Campaign not found"}

        ctr = (campaign.clicks / campaign.impressions * 100) if campaign.impressions else 0
        cpc = (campaign.spend / campaign.clicks) if campaign.clicks else 0
        conv_rate = (campaign.conversions / campaign.clicks * 100) if campaign.clicks else 0
        cost_per_conv = (campaign.spend / campaign.conversions) if campaign.conversions else 0

        return {
            "campaign_id": str(campaign.id),
            "campaign_name": campaign.name,
            "status": campaign.status.value if campaign.status else "unknown",
            "data_source": "local_only",
            "note": "ChatGPT Ads metrics are not synced from OpenAI.",
            "metrics": {
                "impressions": campaign.impressions or 0,
                "clicks": campaign.clicks or 0,
                "conversions": campaign.conversions or 0,
                "spend": float(campaign.spend or 0),
                "ctr_percent": round(ctr, 2),
                "cpc": round(cpc, 2),
                "conversion_rate_percent": round(conv_rate, 2),
                "cost_per_conversion": round(cost_per_conv, 2),
            },
            "top_queries": [],
            "last_synced": None,
        }

    async def optimize_keywords(self, campaign_id: UUID, doctor_id) -> dict:
        """Suggest extra keywords from the static specialty list (no performance data)."""
        campaign = await self._get_campaign(campaign_id, doctor_id)
        if not campaign:
            return {"error": "Campaign not found"}

        current_keywords = campaign.keywords or []
        suggestions: list[str] = []
        if campaign.target_location:
            specialty_key = self._detect_specialty_from_keywords(current_keywords)
            if specialty_key and specialty_key in HEALTH_QUERY_CATEGORIES:
                all_keywords = [
                    kw.replace("{city}", campaign.target_location)
                    for kw in HEALTH_QUERY_CATEGORIES[specialty_key]
                ]
                suggestions = [kw for kw in all_keywords if kw not in current_keywords][:5]

        return {
            "campaign_id": str(campaign.id),
            "current_keyword_count": len(current_keywords),
            "source": "template",
            "note": "Suggestions come from a static keyword list; no ChatGPT Ads performance data is available.",
            "recommendations": {"pause": [], "boost": [], "add": suggestions, "negative": []},
        }

    async def generate_sponsored_content(self, doctor: Doctor, treatment: str) -> dict:
        """Template sponsored-answer draft built from the doctor's own profile."""
        city = doctor.city or "your city"
        specialty = doctor.specialty.value.replace("_", " ").title() if doctor.specialty else "Specialist"
        return {
            "source": "template",
            "sponsored_answer": {
                "headline": f"{treatment} at {doctor.clinic_name}, {city}",
                "body": (
                    f"Dr. {doctor.full_name} at {doctor.clinic_name} offers "
                    f"{treatment.lower()} consultations. Book a consultation to discuss your "
                    f"treatment options and get a cost estimate."
                ),
                "cta_text": "Book Consultation",
                "cta_url": (
                    f"https://{doctor.subdomain_slug}.patientplex.ai/book"
                    if doctor.subdomain_slug
                    else None
                ),
            },
            "trust_signals": [f"Dr. {doctor.full_name} — {specialty}", f"Located in {city}"],
            "treatment": treatment,
            "eligibility_note": HEALTHCARE_ELIGIBILITY_NOTE,
        }

    async def pause_campaign(self, campaign_id: UUID, doctor_id) -> dict:
        campaign = await self._get_campaign(campaign_id, doctor_id)
        if not campaign:
            return {"error": "Campaign not found"}
        campaign.status = CampaignStatus.PAUSED
        await self.db.commit()
        return {"status": "paused", "campaign_id": str(campaign.id), "api": "local_only"}

    async def get_keyword_suggestions(
        self, specialty: str, location: Optional[str] = None
    ) -> list[dict]:
        """Get keyword suggestions for a given specialty and location."""
        specialty_key = specialty.lower().replace(" ", "_")
        city = location or "{city}"
        matching_keywords = []
        for key, keywords in HEALTH_QUERY_CATEGORIES.items():
            if key == specialty_key or specialty_key in key or key in specialty_key:
                matching_keywords.extend(
                    {"keyword": kw.replace("{city}", city), "category": key}
                    for kw in keywords
                )
        if "general" in HEALTH_QUERY_CATEGORIES:
            matching_keywords.extend(
                {"keyword": kw.replace("{city}", city), "category": "general"}
                for kw in HEALTH_QUERY_CATEGORIES["general"]
            )
        return matching_keywords

    async def calculate_roi(self, campaign_id: UUID, doctor_id) -> dict:
        campaign = await self._get_campaign(campaign_id, doctor_id)
        if not campaign:
            return {"error": "Campaign not found"}

        spend = float(campaign.spend or 0)
        conversions = campaign.conversions or 0
        avg_ltv = 8000  # Assumed average patient value (INR), not measured
        cost_per_conversion = spend / conversions if conversions > 0 else 0
        revenue_estimate = conversions * avg_ltv
        roi_percent = ((revenue_estimate - spend) / spend * 100) if spend > 0 else 0

        return {
            "campaign_id": str(campaign.id),
            "data_source": "local_only",
            "spend": spend,
            "conversions": conversions,
            "cost_per_conversion": round(cost_per_conversion, 2),
            "estimated_revenue": revenue_estimate,
            "roi_percent": round(roi_percent, 1),
            "avg_patient_ltv": avg_ltv,
            "avg_patient_ltv_is_assumption": True,
        }

    # ── Local edits used by /campaigns (never sent to OpenAI) ──────────────

    async def update_campaign_status(self, campaign_id, new_status: str) -> dict:
        campaign = await self._get_campaign(campaign_id)
        if not campaign:
            return {"status": "error", "message": "Campaign not found"}
        if new_status == "ACTIVE":
            return {"status": "error", "api": "not_supported", "message": NOT_SUPPORTED_MESSAGE}
        campaign.status = CampaignStatus.PAUSED
        await self.db.commit()
        return {"status": "success", "new_status": "PAUSED", "api": "local_only"}

    async def update_budget(self, campaign_id, new_daily_inr: float) -> dict:
        campaign = await self._get_campaign(campaign_id)
        if not campaign:
            return {"status": "error", "message": "Campaign not found"}
        campaign.daily_budget = round(new_daily_inr)
        campaign.total_budget = round(new_daily_inr * 30.4)
        await self.db.commit()
        return {
            "status": "success",
            "new_daily_budget_inr": new_daily_inr,
            "api": "local_only",
            "message": "Saved on the local draft only; nothing is spent on ChatGPT Ads.",
        }

    async def update_sponsored_content(
        self, campaign_id, headline: str, body: str, cta: str = "Book Consultation"
    ) -> dict:
        campaign = await self._get_campaign(campaign_id)
        if not campaign:
            return {"status": "error", "message": "Campaign not found"}
        campaign.ad_copy = {**(campaign.ad_copy or {}), "headline": headline, "body": body, "cta": cta}
        await self.db.commit()
        return {"status": "success", "ad_copy": campaign.ad_copy, "api": "local_only"}

    # ── Private helpers ─────────────────────────────────────────────────────

    def _get_keywords_for_specialty(self, specialty: str, city: str) -> list[str]:
        specialty_key = specialty.lower().replace(" ", "_")
        keywords = []
        for key, kw_list in HEALTH_QUERY_CATEGORIES.items():
            if key in specialty_key or specialty_key in key:
                keywords.extend(kw.replace("{city}", city) for kw in kw_list)
        keywords.extend(
            kw.replace("{city}", city) for kw in HEALTH_QUERY_CATEGORIES.get("general", [])
        )
        return list(dict.fromkeys(keywords))

    def _template_sponsored_content(self, doctor: Doctor, specialty: str, city: str) -> dict:
        return {
            "source": "template",
            "headline": f"{specialty} Care in {city}",
            "body": (
                f"{doctor.clinic_name} offers {specialty.lower()} services. "
                f"Book a consultation to discuss your treatment options."
            ),
            "cta": "Book Consultation",
            "clinic_name": doctor.clinic_name,
            "doctor_name": doctor.full_name,
            "format": "sponsored_answer",
        }

    def _detect_specialty_from_keywords(self, keywords: list[str]) -> Optional[str]:
        keyword_text = " ".join(keywords).lower()
        scores = {}
        for specialty, kw_list in HEALTH_QUERY_CATEGORIES.items():
            score = sum(1 for kw in kw_list if any(word in keyword_text for word in kw.split()))
            if score > 0:
                scores[specialty] = score
        return max(scores, key=scores.get) if scores else None
