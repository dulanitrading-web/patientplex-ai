"""Google Ads campaign engine — production integration via google-ads SDK.

Creates Search campaigns from doctor onboarding data with:
- Healthcare-specific keyword targeting
- Geo-targeting based on clinic location + radius
- AI-generated RSA ad copy
- Automatic negative keyword exclusion
- Budget optimization

When Google Ads is not connected, nothing is fabricated: campaigns stay local
drafts without a provider id and metric reads report ``not_connected``.
Clinic campaign import/sync lives in app/services/ad_sync.py.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.doctor import Doctor
from app.schemas.specialty import SPECIALTY_CONFIGS
from app.services.ad_copy_generator import generate_google_ad_copy

logger = logging.getLogger(__name__)

# Provider ids that earlier code versions invented for unpublished drafts.
_LEGACY_DRAFT_PREFIXES = ("draft_", "meta_draft_", "wa_draft_")


def is_provider_backed(campaign: Campaign) -> bool:
    """True when the campaign exists on the ad platform (real provider id)."""
    pid = campaign.platform_campaign_id or ""
    return bool(pid) and not pid.startswith(_LEGACY_DRAFT_PREFIXES)

# Conditionally import google-ads SDK
try:
    from google.ads.googleads.client import GoogleAdsClient
    from google.ads.googleads.errors import GoogleAdsException

    GOOGLE_ADS_SDK_AVAILABLE = True
except ImportError:
    GOOGLE_ADS_SDK_AVAILABLE = False
    GoogleAdsClient = None
    GoogleAdsException = Exception
    logger.warning("google-ads SDK not installed — pip install google-ads")


def _build_google_ads_client() -> Optional["GoogleAdsClient"]:
    """Build a GoogleAdsClient from environment variables, or return None."""
    if not GOOGLE_ADS_SDK_AVAILABLE:
        return None

    dev_token = os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", "")
    # Fall back to the standard Google OAuth client ID/secret if Ads-specific ones aren't set
    client_id = os.getenv("GOOGLE_ADS_CLIENT_ID", "") or os.getenv("GOOGLE_CLIENT_ID", "")
    client_secret = os.getenv("GOOGLE_ADS_CLIENT_SECRET", "") or os.getenv("GOOGLE_CLIENT_SECRET", "")
    refresh_token = os.getenv("GOOGLE_ADS_REFRESH_TOKEN", "")
    login_customer_id = os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "")

    if not (dev_token and client_id and client_secret and refresh_token):
        logger.info("Server-level Google Ads credentials not set — SDK client disabled")
        return None

    try:
        config = {
            "developer_token": dev_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "use_proto_plus": True,
        }
        if login_customer_id:
            config["login_customer_id"] = login_customer_id

        client = GoogleAdsClient.load_from_dict(config)
        logger.info("Google Ads client initialised successfully")
        return client
    except Exception as exc:
        logger.error("Failed to initialise Google Ads client: %s", exc)
        return None


# Module-level client (singleton, reused across requests)
_ads_client: Optional["GoogleAdsClient"] = None
_ads_client_initialised = False


def _get_client() -> Optional["GoogleAdsClient"]:
    global _ads_client, _ads_client_initialised
    if not _ads_client_initialised:
        _ads_client = _build_google_ads_client()
        _ads_client_initialised = True
    return _ads_client


class GoogleAdsEngine:
    """Manages Google Ads campaign lifecycle for healthcare providers.

    When credentials are configured (GOOGLE_ADS_DEVELOPER_TOKEN etc.),
    every method calls the real Google Ads API v17+.
    Otherwise campaigns are kept as local drafts (no provider id) and
    provider reads/writes report that Google Ads is not connected.
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self.client = _get_client()
        self._rest_access_token: Optional[str] = None
        self._rest_developer_token: str = os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", "")

    @property
    def is_connected(self) -> bool:
        return bool(self._rest_access_token) or self.client is not None

    async def connect_with_refresh_token(self, refresh_token: str) -> bool:
        """Connect to Google Ads using a doctor's OAuth refresh token.

        Uses the REST API (no SDK needed) — gets an access token via OAuth refresh.
        """
        import httpx

        self._rest_access_token = None

        dev_token = os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", "")
        client_id = settings.GOOGLE_CLIENT_ID
        client_secret = settings.GOOGLE_CLIENT_SECRET

        if not (dev_token and client_id and client_secret and refresh_token):
            logger.warning("Missing credentials for Google Ads connect")
            return False

        # Get a fresh access token (REST path — no SDK needed)
        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    "https://oauth2.googleapis.com/token",
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    },
                    timeout=15,
                )
                if not resp.is_success:
                    try:
                        error = resp.json().get("error")
                    except (ValueError, AttributeError):
                        error = None
                    known_errors = (
                        "invalid_grant", "invalid_client", "unauthorized_client",
                        "invalid_request", "unsupported_grant_type", "invalid_scope",
                        "temporarily_unavailable",
                    )
                    logger.warning(
                        "Clinic Google Ads OAuth refresh rejected: HTTP %s, code=%s",
                        resp.status_code, error if error in known_errors else "unknown",
                    )
                    return False
                access_token = resp.json().get("access_token")
                if not isinstance(access_token, str) or not access_token:
                    logger.warning("Clinic Google Ads OAuth refresh returned no access token")
                    return False
                self._rest_access_token = access_token
                self._rest_developer_token = dev_token
                logger.info("Google Ads REST connection ready")
                return True
        except Exception as exc:
            logger.error("Clinic Google Ads OAuth refresh failed: %s", type(exc).__name__)
            return False

    # ------------------------------------------------------------------
    # PUBLIC: high-level methods used by the rest of the app
    # ------------------------------------------------------------------

    async def create_campaign_from_onboarding(self, doctor: Doctor) -> Campaign:
        """Create a complete Google Ads Search campaign from onboarding data."""
        from sqlalchemy import select, and_

        existing = (await self.db.execute(
            select(Campaign).where(and_(
                Campaign.doctor_id == doctor.id,
                Campaign.platform == AdPlatform.GOOGLE,
                Campaign.status.notin_([CampaignStatus.COMPLETED]),
            ))
        )).scalars().first()
        if existing:
            return existing

        specialty_key = doctor.specialty.value if doctor.specialty else "GENERAL_PHYSICIAN"
        config = SPECIALTY_CONFIGS.get(specialty_key, SPECIALTY_CONFIGS["GENERAL_PHYSICIAN"])

        ad_copy = await generate_google_ad_copy(doctor)

        daily_budget_inr = round(doctor.monthly_budget / 30.4)

        # Build keyword list
        keywords = list(config.default_keywords)
        for service in doctor.services or []:
            keywords.append(f"{service.lower()} near me")
            keywords.append(f"{service.lower()} in {doctor.city}")
            keywords.append(f"best {service.lower()} {doctor.city}")
        keywords = list(dict.fromkeys(keywords))

        campaign_name = f"PP_{doctor.clinic_name}_{specialty_key}_{doctor.city}"

        campaign = Campaign(
            doctor_id=doctor.id,
            platform=AdPlatform.GOOGLE,
            name=campaign_name,
            campaign_type="SEARCH",
            daily_budget=daily_budget_inr,
            total_budget=doctor.monthly_budget,
            currency=doctor.currency or "INR",
            target_location=f"{doctor.city}, {doctor.state}",
            target_radius_km=doctor.geo_radius_km,
            target_latitude=doctor.latitude,
            target_longitude=doctor.longitude,
            keywords=keywords,
            negative_keywords=config.negative_keywords,
            headlines=ad_copy.get("headlines", []),
            descriptions=ad_copy.get("descriptions", []),
            landing_page_url=(
                f"https://{doctor.subdomain_slug}.patientplex.ai"
                if doctor.subdomain_slug
                else None
            ),
            status=CampaignStatus.DRAFT,
        )

        try:
            platform_ids = await self._create_on_google_ads(campaign, doctor)
            campaign.platform_campaign_id = platform_ids.get("campaign_id")
            campaign.platform_ad_group_id = platform_ids.get("ad_group_id")
            campaign.status = CampaignStatus.PENDING_REVIEW
        except Exception as exc:
            logger.error("Google Ads API creation failed: %s", exc)
            campaign.error_message = str(exc)
            campaign.status = CampaignStatus.DRAFT

        self.db.add(campaign)
        await self.db.flush()

        logger.info(
            "Created Google Ads campaign '%s' for Dr. %s (%d keywords, ₹%d/day)",
            campaign_name,
            doctor.full_name,
            len(keywords),
            daily_budget_inr,
        )
        return campaign

    async def pause_campaign(self, campaign: Campaign) -> bool:
        """Pause an active campaign. False if the provider change did not happen."""
        if is_provider_backed(campaign) and not self.is_connected:
            return False
        if self.is_connected and is_provider_backed(campaign):
            customer_id = self._customer_id_for(campaign)
            result = await self._set_campaign_status_api(
                customer_id, campaign.platform_campaign_id, "PAUSED"
            )
            if result.get("status") == "error":
                logger.error("API pause failed: %s", result)
                return False
        campaign.status = CampaignStatus.PAUSED
        await self.db.commit()
        return True

    async def resume_campaign(self, campaign: Campaign) -> bool:
        """Resume a paused campaign. False if the provider change did not happen."""
        if is_provider_backed(campaign) and not self.is_connected:
            return False
        if self.is_connected and is_provider_backed(campaign):
            customer_id = self._customer_id_for(campaign)
            result = await self._set_campaign_status_api(
                customer_id, campaign.platform_campaign_id, "ENABLED"
            )
            if result.get("status") == "error":
                logger.error("API resume failed: %s", result)
                return False
        campaign.status = CampaignStatus.ACTIVE
        await self.db.commit()
        return True

    async def update_budget(self, campaign: Campaign, new_daily_budget: int) -> bool:
        """Update a campaign's daily budget. False if the provider change did not happen."""
        if is_provider_backed(campaign) and not self.is_connected:
            return False
        if self.is_connected and is_provider_backed(campaign):
            customer_id = self._customer_id_for(campaign)
            result = await self._update_budget_api(
                customer_id, campaign.platform_campaign_id, new_daily_budget
            )
            if result.get("status") == "error":
                logger.error("API budget update failed: %s", result)
                return False
        campaign.daily_budget = new_daily_budget
        campaign.total_budget = round(new_daily_budget * 30.4)
        await self.db.commit()
        return True

    async def sync_performance(self, campaign: Campaign) -> dict:
        """Sync one campaign's last-30-day metrics.

        Only a successful provider read updates metrics and last_synced_at; a
        failure leaves stored values untouched and reports ``status: error``.
        Prefer ad_sync.sync_campaigns, which syncs the whole clinic account.
        """
        if not (self.is_connected and is_provider_backed(campaign)):
            return {"status": "not_connected"}
        customer_id = self._customer_id_for(campaign)
        data = await self.get_campaign_metrics(
            customer_id, campaign.platform_campaign_id, days=30
        )
        if data.get("status") != "success":
            return {"status": "error", "message": data.get("message")}
        # The query filters on segments.date, so no row means no activity.
        m = data["campaigns"][0] if data.get("campaigns") else {}
        campaign.impressions = m.get("impressions", 0)
        campaign.clicks = m.get("clicks", 0)
        campaign.conversions = int(m.get("conversions", 0))
        campaign.spend = round(m.get("cost_inr", 0))
        campaign.cpc = m.get("avg_cpc_inr", 0)
        campaign.ctr = m.get("ctr", 0)
        campaign.cost_per_conversion = (
            round(campaign.spend / campaign.conversions, 2) if campaign.conversions else 0.0
        )
        campaign.last_synced_at = datetime.now(timezone.utc)
        await self.db.commit()

        return {
            "status": "success",
            "impressions": campaign.impressions,
            "clicks": campaign.clicks,
            "conversions": campaign.conversions,
            "spend": campaign.spend,
            "cpc": campaign.cpc,
            "ctr": campaign.ctr,
        }

    async def optimize_campaign(self, campaign: Campaign) -> dict:
        """Run optimization checks and apply improvements."""
        actions_taken: List[str] = []

        if self.is_connected and campaign.platform_campaign_id:
            customer_id = self._customer_id_for(campaign)

            # 1. Mine search terms for negatives
            st_data = await self.get_search_terms(
                customer_id, campaign.platform_campaign_id, days=14
            )
            if st_data.get("status") == "success":
                wasted = [
                    t for t in st_data.get("search_terms", []) if t.get("wasted")
                ]
                if wasted:
                    actions_taken.append(
                        f"Found {len(wasted)} wasted search terms "
                        f"(₹{st_data.get('wasted_spend_inr', 0)} wasted)"
                    )

            # 2. Check keyword performance
            kw_data = await self.get_keyword_performance(
                customer_id, campaign.platform_campaign_id, days=14
            )
            if kw_data.get("status") == "success":
                poor = [
                    k
                    for k in kw_data.get("keywords", [])
                    if k.get("clicks", 0) > 20 and k.get("conversions", 0) == 0
                ]
                if poor:
                    actions_taken.append(
                        f"{len(poor)} keywords with 20+ clicks but 0 conversions — consider pausing"
                    )

        return {
            "campaign_id": str(campaign.id),
            "connected": self.is_connected,
            "actions_taken": actions_taken,
            "recommendations": [
                "Monitor search terms report for irrelevant queries",
                "Test ad variations with different CTAs",
                "Consider adding call extensions for mobile users",
                "Review geographic performance and adjust radius if needed",
            ],
        }

    # ------------------------------------------------------------------
    # GOOGLE ADS API — low-level methods
    # ------------------------------------------------------------------

    async def _create_on_google_ads(
        self, campaign: Campaign, doctor: Doctor
    ) -> dict:
        """Create campaign + ad group + keywords + ad on the API."""
        if not self.is_connected:
            # Never invent provider ids: the campaign stays a local DRAFT.
            raise RuntimeError("Google Ads is not connected; campaign saved as a local draft")

        customer_id = self._customer_id_for(campaign)

        try:
            # Step 1 — budget
            budget_resource = self._create_budget(
                customer_id,
                f"PP Budget — {campaign.name}",
                campaign.daily_budget,
            )

            # Step 2 — campaign
            campaign_resource = self._create_campaign_resource(
                customer_id, campaign.name, budget_resource
            )
            campaign_id = campaign_resource.split("/")[-1]

            # Step 3 — ad group
            ag_resource = self._create_ad_group(
                customer_id, campaign_resource, f"{campaign.name}_AG"
            )
            ad_group_id = ag_resource.split("/")[-1]

            # Step 4 — keywords
            if campaign.keywords:
                self._add_keywords(customer_id, ag_resource, campaign.keywords)

            # Step 5 — negative keywords
            if campaign.negative_keywords:
                self._add_negative_keywords(
                    customer_id, campaign_resource, campaign.negative_keywords
                )

            # Step 6 — RSA
            if campaign.headlines and campaign.landing_page_url:
                self._create_rsa(
                    customer_id,
                    ag_resource,
                    campaign.headlines,
                    campaign.descriptions or [],
                    campaign.landing_page_url,
                )

            # Step 7 — location targeting
            if campaign.target_latitude and campaign.target_longitude:
                self._set_proximity_target(
                    customer_id,
                    campaign_resource,
                    campaign.target_latitude,
                    campaign.target_longitude,
                    campaign.target_radius_km or 5,
                )

            logger.info(
                "Google Ads resources created: campaign=%s, ad_group=%s",
                campaign_id,
                ad_group_id,
            )
            return {"campaign_id": campaign_id, "ad_group_id": ad_group_id}

        except GoogleAdsException as ex:
            errors = [
                {"message": err.message, "code": str(err.error_code)}
                for err in ex.failure.errors
            ]
            logger.error("Google Ads API error during creation: %s", errors)
            raise
        except Exception:
            logger.exception("Unexpected error during Google Ads creation")
            raise

    # ---- Budget ----

    def _create_budget(
        self, customer_id: str, name: str, daily_inr: int
    ) -> str:
        svc = self.client.get_service("CampaignBudgetService")
        op = self.client.get_type("CampaignBudgetOperation")
        b = op.create
        b.name = name
        b.amount_micros = daily_inr * 1_000_000
        b.delivery_method = self.client.enums.BudgetDeliveryMethodEnum.STANDARD
        resp = svc.mutate_campaign_budgets(
            customer_id=customer_id, operations=[op]
        )
        return resp.results[0].resource_name

    # ---- Campaign ----

    def _create_campaign_resource(
        self, customer_id: str, name: str, budget_resource: str
    ) -> str:
        svc = self.client.get_service("CampaignService")
        op = self.client.get_type("CampaignOperation")
        c = op.create
        c.name = name
        c.advertising_channel_type = (
            self.client.enums.AdvertisingChannelTypeEnum.SEARCH
        )
        c.status = self.client.enums.CampaignStatusEnum.PAUSED
        c.campaign_budget = budget_resource
        c.network_settings.target_google_search = True
        c.network_settings.target_search_network = True
        c.network_settings.target_content_network = False
        c.maximize_conversions.target_cpa_micros = 0  # let Google optimise
        resp = svc.mutate_campaigns(
            customer_id=customer_id, operations=[op]
        )
        return resp.results[0].resource_name

    # ---- Ad Group ----

    def _create_ad_group(
        self, customer_id: str, campaign_resource: str, name: str
    ) -> str:
        svc = self.client.get_service("AdGroupService")
        op = self.client.get_type("AdGroupOperation")
        ag = op.create
        ag.name = name
        ag.campaign = campaign_resource
        ag.status = self.client.enums.AdGroupStatusEnum.ENABLED
        ag.type_ = self.client.enums.AdGroupTypeEnum.SEARCH_STANDARD
        ag.cpc_bid_micros = 5_000_000  # ₹5 starting CPC
        resp = svc.mutate_ad_groups(
            customer_id=customer_id, operations=[op]
        )
        return resp.results[0].resource_name

    # ---- Keywords ----

    def _add_keywords(
        self, customer_id: str, ad_group_resource: str, keywords: List[str]
    ) -> int:
        svc = self.client.get_service("AdGroupCriterionService")
        ops = []
        for kw_text in keywords[:200]:  # API limit per request
            op = self.client.get_type("AdGroupCriterionOperation")
            criterion = op.create
            criterion.ad_group = ad_group_resource
            criterion.status = (
                self.client.enums.AdGroupCriterionStatusEnum.ENABLED
            )
            criterion.keyword.text = kw_text
            criterion.keyword.match_type = (
                self.client.enums.KeywordMatchTypeEnum.PHRASE
            )
            ops.append(op)
        resp = svc.mutate_ad_group_criteria(
            customer_id=customer_id, operations=ops
        )
        return len(resp.results)

    def _add_negative_keywords(
        self, customer_id: str, campaign_resource: str, negatives: List[str]
    ) -> int:
        svc = self.client.get_service("CampaignCriterionService")
        ops = []
        for neg in negatives[:500]:
            op = self.client.get_type("CampaignCriterionOperation")
            criterion = op.create
            criterion.campaign = campaign_resource
            criterion.negative = True
            criterion.keyword.text = neg
            criterion.keyword.match_type = (
                self.client.enums.KeywordMatchTypeEnum.BROAD
            )
            ops.append(op)
        resp = svc.mutate_campaign_criteria(
            customer_id=customer_id, operations=ops
        )
        return len(resp.results)

    # ---- RSA ----

    def _create_rsa(
        self,
        customer_id: str,
        ad_group_resource: str,
        headlines: List[str],
        descriptions: List[str],
        final_url: str,
    ) -> str:
        svc = self.client.get_service("AdGroupAdService")
        op = self.client.get_type("AdGroupAdOperation")
        aga = op.create
        aga.ad_group = ad_group_resource
        aga.status = self.client.enums.AdGroupAdStatusEnum.ENABLED

        ad = aga.ad
        ad.final_urls.append(final_url)

        rsa = ad.responsive_search_ad
        for h in headlines[:15]:
            asset = self.client.get_type("AdTextAsset")
            asset.text = h[:30]  # headline max 30 chars
            rsa.headlines.append(asset)

        for d in descriptions[:4]:
            asset = self.client.get_type("AdTextAsset")
            asset.text = d[:90]  # description max 90 chars
            rsa.descriptions.append(asset)

        resp = svc.mutate_ad_group_ads(
            customer_id=customer_id, operations=[op]
        )
        return resp.results[0].resource_name

    # ---- Location targeting ----

    def _set_proximity_target(
        self,
        customer_id: str,
        campaign_resource: str,
        lat: float,
        lng: float,
        radius_km: int,
    ):
        svc = self.client.get_service("CampaignCriterionService")
        op = self.client.get_type("CampaignCriterionOperation")
        criterion = op.create
        criterion.campaign = campaign_resource
        prox = criterion.proximity
        prox.geo_point.latitude_in_micro_degrees = int(lat * 1_000_000)
        prox.geo_point.longitude_in_micro_degrees = int(lng * 1_000_000)
        prox.radius = float(radius_km)
        prox.radius_units = (
            self.client.enums.ProximityRadiusUnitsEnum.KILOMETERS
        )
        svc.mutate_campaign_criteria(
            customer_id=customer_id, operations=[op]
        )

    # ------------------------------------------------------------------
    # GOOGLE ADS API — reporting / metrics
    # ------------------------------------------------------------------

    async def get_campaign_metrics(
        self,
        customer_id: str,
        campaign_id: Optional[str] = None,
        days: int = 30,
    ) -> Dict:
        """Pull campaign performance metrics via Google Ads REST API or SDK."""
        # Use REST API if we have an access token (from per-doctor OAuth)
        if self._rest_access_token and self._rest_developer_token:
            return await self._get_campaign_metrics_rest(customer_id, campaign_id, days)
        if not self.is_connected:
            return {"status": "not_connected", "campaigns": [],
                    "message": "Google Ads is not connected for this clinic"}

        try:
            ga_svc = self.client.get_service("GoogleAdsService")
            gaql_range_map = {7: "LAST_7_DAYS", 14: "LAST_14_DAYS", 30: "LAST_30_DAYS"}
            date_range = gaql_range_map.get(days, "LAST_30_DAYS")
            query = f"""
                SELECT
                    campaign.id,
                    campaign.name,
                    campaign.status,
                    metrics.impressions,
                    metrics.clicks,
                    metrics.cost_micros,
                    metrics.conversions,
                    metrics.ctr,
                    metrics.average_cpc,
                    metrics.cost_per_conversion,
                    metrics.conversion_rate
                FROM campaign
                WHERE segments.date DURING {date_range}
            """
            if campaign_id:
                query += f" AND campaign.id = {campaign_id}"

            response = ga_svc.search(customer_id=customer_id, query=query)
            campaigns = []
            for row in response:
                campaigns.append(
                    {
                        "campaign_id": str(row.campaign.id),
                        "name": row.campaign.name,
                        "status": row.campaign.status.name,
                        "impressions": row.metrics.impressions,
                        "clicks": row.metrics.clicks,
                        "cost_inr": round(row.metrics.cost_micros / 1e6, 2),
                        "conversions": round(row.metrics.conversions, 1),
                        "ctr": round(row.metrics.ctr * 100, 2),
                        "avg_cpc_inr": round(
                            row.metrics.average_cpc / 1e6, 2
                        ),
                        "cost_per_conversion_inr": (
                            round(row.metrics.cost_per_conversion / 1e6, 2)
                            if row.metrics.cost_per_conversion
                            else None
                        ),
                        "conversion_rate": round(
                            row.metrics.conversion_rate * 100, 2
                        ),
                    }
                )
            return {
                "status": "success",
                "campaigns": campaigns,
                "period_days": days,
            }
        except GoogleAdsException as ex:
            errors = [{"message": e.message} for e in ex.failure.errors]
            return {"status": "error", "errors": errors}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def _get_campaign_metrics_rest(
        self, customer_id: str, campaign_id: Optional[str] = None, days: int = 30,
    ) -> Dict:
        """Pull campaign metrics via Google Ads REST API (no SDK needed)."""
        import httpx

        gaql_range_map = {7: "LAST_7_DAYS", 14: "LAST_14_DAYS", 30: "LAST_30_DAYS"}
        date_range = gaql_range_map.get(days, "LAST_30_DAYS")
        query = (
            "SELECT campaign.id, campaign.name, campaign.status, "
            "campaign_budget.amount_micros, "
            "campaign.advertising_channel_type, "
            "metrics.impressions, metrics.clicks, metrics.cost_micros, "
            "metrics.conversions, metrics.ctr, metrics.average_cpc "
            f"FROM campaign WHERE segments.date DURING {date_range}"
        )
        if campaign_id:
            query += f" AND campaign.id = {campaign_id}"

        api_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/googleAds:searchStream"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }
        # NOTE: When using per-doctor OAuth (REST path with _rest_access_token),
        # do NOT include login-customer-id. The doctor's own token already has
        # direct access to their customer account. Including an MCC login-customer-id
        # when the doctor isn't an MCC client causes PERMISSION_DENIED errors.

        logger.info("Google Ads REST: calling searchStream for customer %s", customer_id)

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(api_url, headers=headers, json={"query": query}, timeout=30)
                if resp.status_code != 200:
                    error_body = resp.text
                    logger.error("Google Ads REST error %s: %s", resp.status_code, error_body[:500])

                    # Detect specific known errors and return helpful messages
                    if "CLOUD_PROJECT_NOT_APPROVED_FOR_PRODUCTION" in error_body:
                        return {
                            "status": "error",
                            "message": (
                                "Google Ads API developer token needs production approval. "
                                "The Google Cloud project is in test mode and can only access test accounts. "
                                "To fix: 1) Create a Google Ads Manager (MCC) account, "
                                "2) Link your clinic's Google Ads account to it, "
                                "3) Add the clinic as a test account in the MCC's API Center, "
                                "OR apply for Standard API access at ads.google.com/aw/apicenter."
                            ),
                        }
                    if "USER_PERMISSION_DENIED" in error_body:
                        return {
                            "status": "error",
                            "message": (
                                "Permission denied accessing this Google Ads account. "
                                "Please disconnect and reconnect Google Ads to refresh your access."
                            ),
                        }
                    return {"status": "error", "message": f"Google Ads API error {resp.status_code}: {error_body[:200]}"}
                data = resp.json()

            campaigns = []
            for batch in data:
                for result in batch.get("results", []):
                    camp = result.get("campaign", {})
                    metrics = result.get("metrics", {})
                    budget = result.get("campaignBudget", {})
                    daily_budget_micros = int(budget.get("amountMicros", 0))
                    channel_type = camp.get("advertisingChannelType", "SEARCH")

                    campaigns.append({
                        "campaign_id": str(camp.get("id", "")),
                        "name": camp.get("name", "Unknown"),
                        "status": camp.get("status", "UNKNOWN"),
                        "channel_type": channel_type,  # SEARCH, DISPLAY, VIDEO, SHOPPING, etc.
                        "daily_budget_inr": round(daily_budget_micros / 1e6, 2),
                        "impressions": int(metrics.get("impressions", 0)),
                        "clicks": int(metrics.get("clicks", 0)),
                        "cost_inr": round(int(metrics.get("costMicros", 0)) / 1e6, 2),
                        "conversions": round(float(metrics.get("conversions", 0)), 1),
                        "ctr": round(float(metrics.get("ctr", 0)) * 100, 2),
                        "avg_cpc_inr": round(int(metrics.get("averageCpc", 0)) / 1e6, 2),
                    })
            return {"status": "success", "campaigns": campaigns, "period_days": days}
        except Exception as e:
            logger.error("Google Ads REST API call failed: %s", e)
            return {"status": "error", "message": str(e)}

    async def get_keyword_performance(
        self, customer_id: str, campaign_id: str, days: int = 30
    ) -> Dict:
        """Keyword-level performance for a campaign."""
        if not self.is_connected:
            return {"status": "demo_mode", "keywords": []}

        try:
            ga_svc = self.client.get_service("GoogleAdsService")
            query = f"""
                SELECT
                    ad_group_criterion.keyword.text,
                    ad_group_criterion.keyword.match_type,
                    metrics.impressions,
                    metrics.clicks,
                    metrics.cost_micros,
                    metrics.conversions,
                    metrics.ctr,
                    metrics.average_cpc
                FROM keyword_view
                WHERE campaign.id = {campaign_id}
                    AND segments.date DURING LAST_{days}_DAYS
                ORDER BY metrics.cost_micros DESC
                LIMIT 50
            """
            response = ga_svc.search(customer_id=customer_id, query=query)
            keywords = []
            for row in response:
                keywords.append(
                    {
                        "keyword": row.ad_group_criterion.keyword.text,
                        "match_type": row.ad_group_criterion.keyword.match_type.name,
                        "impressions": row.metrics.impressions,
                        "clicks": row.metrics.clicks,
                        "cost_inr": round(row.metrics.cost_micros / 1e6, 2),
                        "conversions": round(row.metrics.conversions, 1),
                        "ctr": round(row.metrics.ctr * 100, 2),
                        "avg_cpc_inr": round(
                            row.metrics.average_cpc / 1e6, 2
                        ),
                    }
                )
            return {"status": "success", "keywords": keywords}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def get_search_terms(
        self, customer_id: str, campaign_id: str, days: int = 30
    ) -> Dict:
        """Search terms report — find wasted spend and negative keyword candidates."""
        if not self.is_connected:
            return {"status": "demo_mode", "search_terms": []}

        try:
            ga_svc = self.client.get_service("GoogleAdsService")
            query = f"""
                SELECT
                    search_term_view.search_term,
                    metrics.impressions,
                    metrics.clicks,
                    metrics.cost_micros,
                    metrics.conversions
                FROM search_term_view
                WHERE campaign.id = {campaign_id}
                    AND segments.date DURING LAST_{days}_DAYS
                ORDER BY metrics.cost_micros DESC
                LIMIT 100
            """
            response = ga_svc.search(customer_id=customer_id, query=query)
            terms = []
            for row in response:
                cost = row.metrics.cost_micros / 1e6
                terms.append(
                    {
                        "search_term": row.search_term_view.search_term,
                        "impressions": row.metrics.impressions,
                        "clicks": row.metrics.clicks,
                        "cost_inr": round(cost, 2),
                        "conversions": round(row.metrics.conversions, 1),
                        "wasted": cost > 0 and row.metrics.conversions == 0,
                    }
                )
            wasted_spend = sum(t["cost_inr"] for t in terms if t["wasted"])
            return {
                "status": "success",
                "search_terms": terms,
                "wasted_spend_inr": round(wasted_spend, 2),
            }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # GOOGLE ADS API — campaign status / budget mutations
    # ------------------------------------------------------------------

    async def _set_campaign_status_api(
        self, customer_id: str, campaign_id: str, status: str
    ) -> Dict:
        if not self.is_connected:
            return {"status": "demo_mode"}
        try:
            svc = self.client.get_service("CampaignService")
            op = self.client.get_type("CampaignOperation")
            c = op.update
            c.resource_name = svc.campaign_path(customer_id, campaign_id)
            c.status = getattr(self.client.enums.CampaignStatusEnum, status)
            self.client.copy_from(
                op.update_mask,
                self.client.get_type("FieldMask")(paths=["status"]),
            )
            svc.mutate_campaigns(customer_id=customer_id, operations=[op])
            return {"status": "success", "new_status": status}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def _update_budget_api(
        self, customer_id: str, campaign_id: str, new_daily_inr: float
    ) -> Dict:
        if not self.is_connected:
            return {"status": "demo_mode"}
        try:
            ga_svc = self.client.get_service("GoogleAdsService")
            query = f"""
                SELECT campaign.campaign_budget
                FROM campaign
                WHERE campaign.id = {campaign_id}
            """
            resp = ga_svc.search(customer_id=customer_id, query=query)
            budget_resource = None
            for row in resp:
                budget_resource = row.campaign.campaign_budget
                break
            if not budget_resource:
                return {"status": "error", "message": "Campaign not found"}

            bsvc = self.client.get_service("CampaignBudgetService")
            bop = self.client.get_type("CampaignBudgetOperation")
            b = bop.update
            b.resource_name = budget_resource
            b.amount_micros = int(new_daily_inr * 1_000_000)
            self.client.copy_from(
                bop.update_mask,
                self.client.get_type("FieldMask")(paths=["amount_micros"]),
            )
            bsvc.mutate_campaign_budgets(
                customer_id=customer_id, operations=[bop]
            )
            return {"status": "updated", "new_daily_budget_inr": new_daily_inr}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # REST WRITE APIS — Per-doctor OAuth (no SDK needed)
    # These allow PatientPlex to EDIT campaigns via the doctor's own OAuth
    # ------------------------------------------------------------------

    async def update_campaign_status_rest(
        self, customer_id: str, campaign_resource_name: str, new_status: str
    ) -> Dict:
        """Pause or enable a campaign via REST API using doctor's OAuth token.

        new_status: "ENABLED" or "PAUSED"
        """
        if not self._rest_access_token:
            return {"status": "error", "message": "No REST access token — doctor not connected via OAuth"}

        import httpx

        api_url = f"https://googleads.googleapis.com/v26/{campaign_resource_name}"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }
        body = {
            "updateMask": "status",
            "campaign": {
                "resourceName": campaign_resource_name,
                "status": new_status,
            },
        }

        try:
            async with httpx.AsyncClient() as client:
                # Use the mutate endpoint
                mutate_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/campaigns:mutate"
                mutate_body = {
                    "operations": [{
                        "updateMask": "status",
                        "update": {
                            "resourceName": campaign_resource_name,
                            "status": new_status,
                        },
                    }],
                }
                resp = await client.post(mutate_url, headers=headers, json=mutate_body, timeout=15)
                if resp.status_code == 200:
                    logger.info("REST: Campaign %s set to %s", campaign_resource_name, new_status)
                    return {"status": "success", "new_status": new_status}
                else:
                    error = resp.text[:300]
                    logger.error("REST campaign status update failed: %s", error)
                    return {"status": "error", "message": error}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def update_campaign_budget_rest(
        self, customer_id: str, budget_resource_name: str, new_daily_inr: float
    ) -> Dict:
        """Update a campaign's daily budget via REST API."""
        if not self._rest_access_token:
            return {"status": "error", "message": "No REST access token"}

        import httpx

        amount_micros = int(new_daily_inr * 1_000_000)
        mutate_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/campaignBudgets:mutate"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }
        body = {
            "operations": [{
                "updateMask": "amountMicros",
                "update": {
                    "resourceName": budget_resource_name,
                    "amountMicros": str(amount_micros),
                },
            }],
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(mutate_url, headers=headers, json=body, timeout=15)
                if resp.status_code == 200:
                    logger.info("REST: Budget %s updated to ₹%s/day", budget_resource_name, new_daily_inr)
                    return {"status": "updated", "new_daily_budget_inr": new_daily_inr}
                else:
                    error = resp.text[:300]
                    logger.error("REST budget update failed: %s", error)
                    return {"status": "error", "message": error}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def add_negative_keywords_rest(
        self, customer_id: str, campaign_id: str, negative_keywords: List[str]
    ) -> Dict:
        """Add negative keywords to a campaign via REST API."""
        if not self._rest_access_token:
            return {"status": "error", "message": "No REST access token"}

        import httpx

        operations = []
        for kw in negative_keywords:
            operations.append({
                "create": {
                    "campaign": f"customers/{customer_id}/campaigns/{campaign_id}",
                    "negative": True,
                    "keyword": {
                        "text": kw,
                        "matchType": "BROAD",
                    },
                },
            })

        mutate_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/campaignCriteria:mutate"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    mutate_url, headers=headers,
                    json={"operations": operations}, timeout=15,
                )
                if resp.status_code == 200:
                    logger.info("REST: Added %d negative keywords to campaign %s", len(negative_keywords), campaign_id)
                    return {"status": "success", "added": len(negative_keywords)}
                else:
                    error = resp.text[:300]
                    logger.error("REST negative keyword add failed: %s", error)
                    return {"status": "error", "message": error}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def get_keyword_performance_rest(
        self, customer_id: str, campaign_id: str, days: int = 30
    ) -> Dict:
        """Get keyword-level performance data via REST API.

        This is critical for optimization — shows which keywords are
        generating clicks and conversions.
        """
        if not self._rest_access_token:
            return {"status": "error", "message": "No REST access token"}

        import httpx

        gaql_range_map = {7: "LAST_7_DAYS", 14: "LAST_14_DAYS", 30: "LAST_30_DAYS"}
        date_range = gaql_range_map.get(days, "LAST_30_DAYS")

        query = (
            "SELECT "
            "ad_group_criterion.keyword.text, "
            "ad_group_criterion.keyword.match_type, "
            "metrics.impressions, metrics.clicks, metrics.ctr, "
            "metrics.average_cpc, metrics.cost_micros, metrics.conversions "
            "FROM keyword_view "
            f"WHERE campaign.id = {campaign_id} "
            f"AND segments.date DURING {date_range} "
            "ORDER BY metrics.cost_micros DESC "
            "LIMIT 100"
        )

        api_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/googleAds:searchStream"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(api_url, headers=headers, json={"query": query}, timeout=30)
                if resp.status_code != 200:
                    return {"status": "error", "message": resp.text[:300]}

                data = resp.json()
                keywords = []
                for batch in data:
                    for result in batch.get("results", []):
                        criterion = result.get("adGroupCriterion", {}).get("keyword", {})
                        metrics = result.get("metrics", {})
                        keywords.append({
                            "keyword": criterion.get("text", ""),
                            "match_type": criterion.get("matchType", ""),
                            "impressions": int(metrics.get("impressions", 0)),
                            "clicks": int(metrics.get("clicks", 0)),
                            "ctr": round(float(metrics.get("ctr", 0)) * 100, 2),
                            "avg_cpc_inr": round(int(metrics.get("averageCpc", 0)) / 1e6, 2),
                            "cost_inr": round(int(metrics.get("costMicros", 0)) / 1e6, 2),
                            "conversions": round(float(metrics.get("conversions", 0)), 1),
                        })
                return {"status": "success", "keywords": keywords, "campaign_id": campaign_id}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def get_search_terms_rest(
        self, customer_id: str, campaign_id: str, days: int = 30
    ) -> Dict:
        """Get search terms report — what people actually typed to trigger ads.

        This is GOLD for optimization:
        - Good search terms → add as keywords
        - Bad search terms → add as negative keywords
        """
        if not self._rest_access_token:
            return {"status": "error", "message": "No REST access token"}

        import httpx

        gaql_range_map = {7: "LAST_7_DAYS", 14: "LAST_14_DAYS", 30: "LAST_30_DAYS"}
        date_range = gaql_range_map.get(days, "LAST_30_DAYS")

        query = (
            "SELECT "
            "search_term_view.search_term, "
            "metrics.impressions, metrics.clicks, metrics.ctr, "
            "metrics.cost_micros, metrics.conversions "
            "FROM search_term_view "
            f"WHERE campaign.id = {campaign_id} "
            f"AND segments.date DURING {date_range} "
            "ORDER BY metrics.cost_micros DESC "
            "LIMIT 200"
        )

        api_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/googleAds:searchStream"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(api_url, headers=headers, json={"query": query}, timeout=30)
                if resp.status_code != 200:
                    return {"status": "error", "message": resp.text[:300]}

                data = resp.json()
                terms = []
                for batch in data:
                    for result in batch.get("results", []):
                        stv = result.get("searchTermView", {})
                        metrics = result.get("metrics", {})
                        cost_inr = round(int(metrics.get("costMicros", 0)) / 1e6, 2)
                        clicks = int(metrics.get("clicks", 0))
                        conversions = round(float(metrics.get("conversions", 0)), 1)

                        # Auto-classify: is this a good or bad search term?
                        quality = "good"
                        if cost_inr > 500 and conversions == 0:
                            quality = "waste"
                        elif clicks == 0 and int(metrics.get("impressions", 0)) > 50:
                            quality = "low_relevance"

                        terms.append({
                            "search_term": stv.get("searchTerm", ""),
                            "impressions": int(metrics.get("impressions", 0)),
                            "clicks": clicks,
                            "ctr": round(float(metrics.get("ctr", 0)) * 100, 2),
                            "cost_inr": cost_inr,
                            "conversions": conversions,
                            "quality": quality,
                        })
                return {
                    "status": "success",
                    "search_terms": terms,
                    "waste_terms": [t for t in terms if t["quality"] == "waste"],
                    "suggested_negatives": [t["search_term"] for t in terms if t["quality"] == "waste"],
                }
        except Exception as e:
            return {"status": "error", "message": str(e)}

    async def update_ad_copy_rest(
        self, customer_id: str, ad_group_id: str,
        headlines: List[str], descriptions: List[str],
    ) -> Dict:
        """Create or update a Responsive Search Ad (RSA) in an ad group.

        RSAs need: 3-15 headlines (30 chars each), 2-4 descriptions (90 chars each).
        Google rotates and tests combinations automatically.
        """
        if not self._rest_access_token:
            return {"status": "error", "message": "No REST access token"}

        import httpx

        # Build RSA asset structure
        headline_assets = [{"text": h[:30]} for h in headlines[:15]]
        description_assets = [{"text": d[:90]} for d in descriptions[:4]]

        # First, create the ad
        mutate_url = f"https://googleads.googleapis.com/v26/customers/{customer_id}/adGroupAds:mutate"
        headers = {
            "Authorization": f"Bearer {self._rest_access_token}",
            "developer-token": self._rest_developer_token,
            "Content-Type": "application/json",
        }

        body = {
            "operations": [{
                "create": {
                    "adGroup": f"customers/{customer_id}/adGroups/{ad_group_id}",
                    "status": "ENABLED",
                    "ad": {
                        "responsiveSearchAd": {
                            "headlines": headline_assets,
                            "descriptions": description_assets,
                        },
                        "finalUrls": [],  # Will be set from landing page
                    },
                },
            }],
        }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(mutate_url, headers=headers, json=body, timeout=15)
                if resp.status_code == 200:
                    logger.info("REST: Created/updated RSA in ad group %s", ad_group_id)
                    return {"status": "success", "headlines": len(headlines), "descriptions": len(descriptions)}
                else:
                    error = resp.text[:300]
                    logger.error("REST ad copy update failed: %s", error)
                    return {"status": "error", "message": error}
        except Exception as e:
            return {"status": "error", "message": str(e)}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _customer_id_for(campaign: Campaign) -> str:
        """Resolve the Google Ads customer ID for a campaign's doctor.

        Uses the doctor's own connected Google Ads account if available,
        otherwise falls back to the MCC login_customer_id from env.
        """
        # Try doctor's own connected account first
        if hasattr(campaign, 'doctor') and campaign.doctor:
            if campaign.doctor.google_ads_customer_id:
                return campaign.doctor.google_ads_customer_id
        return os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "")
