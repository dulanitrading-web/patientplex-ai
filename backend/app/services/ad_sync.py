"""Clinic ad-platform connection checks and campaign sync (Google Ads, Meta Ads).

Every call uses the clinic's OWN OAuth credentials; there is no fallback to a
server-wide token or account. Results are recorded per clinic + platform in
``ad_platform_syncs`` so the UI can show what really happened:

- a successful sync with no campaigns/activity is a real zero ("empty");
- a failed sync never touches stored metrics and is never shown as zero;
- expired/revoked credentials (Google ``invalid_grant``, Meta code 190) clear
  the stored token so the clinic is asked to reconnect;
- data older than ``STALE_AFTER`` is flagged as stale.

Metrics are requested for the last 30 complete days computed in the ad
account's own timezone (as reported by the provider), mirroring the providers'
LAST_30_DAYS / last_30d presets, and money is recorded in the account currency.
"""

from __future__ import annotations

import uuid
import json
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.campaign import AdPlatform, AdPlatformSync, Campaign, CampaignStatus
from app.models.doctor import Doctor

logger = logging.getLogger(__name__)

PLATFORMS = ("GOOGLE", "META")
GOOGLE_ADS_API = "https://googleads.googleapis.com/v26"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
META_GRAPH = "https://graph.facebook.com/v21.0"
METRICS_WINDOW_DAYS = 30
STALE_AFTER = timedelta(hours=24)

# Error categories recorded in ad_platform_syncs.last_error_category
AUTH_EXPIRED = "auth_expired"
PERMISSION = "permission"
ACCOUNT_SELECTION = "account_selection"
UPSTREAM = "upstream"
RATE_LIMITED = "rate_limited"
NOT_CONFIGURED = "not_configured"

_PLATFORM_LABEL = {"GOOGLE": "Google Ads", "META": "Meta Ads"}

_ACTIONS = {
    AUTH_EXPIRED: "Reconnect the account in Settings.",
    PERMISSION: "Reconnect with a login that has access to the ad account, or grant the missing permission.",
    ACCOUNT_SELECTION: "Reconnect and choose an ad account (not a manager account) that this login can access.",
    UPSTREAM: "The ad platform did not respond correctly. Try again later.",
    RATE_LIMITED: "The ad platform is rate limiting requests. Try again later.",
    NOT_CONFIGURED: "The server is missing ad platform app credentials. Contact support.",
}


class AdSyncError(Exception):
    def __init__(self, category: str, detail: str):
        super().__init__(detail)
        self.category = category
        self.detail = detail[:255]


def _http_client() -> httpx.AsyncClient:
    """HTTP client for provider calls (tests replace this with a MockTransport)."""
    return httpx.AsyncClient(timeout=30)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def metrics_window(tz_name: str | None, now: datetime | None = None) -> tuple[date, date]:
    """Last 30 complete days in the account timezone (UTC if unknown/invalid)."""
    try:
        tz = ZoneInfo(tz_name) if tz_name else timezone.utc
    except Exception:
        tz = timezone.utc
    today = (now or _now()).astimezone(tz).date()
    return today - timedelta(days=METRICS_WINDOW_DAYS), today - timedelta(days=1)


# ---------------------------------------------------------------------------
# Google Ads
# ---------------------------------------------------------------------------

def _google_customer_id(doctor: Doctor) -> str:
    return (doctor.google_ads_customer_id or "").replace("-", "").strip()


def _google_error(resp: httpx.Response) -> AdSyncError:
    body = resp.text or ""
    status = resp.status_code
    if status == 401:
        return AdSyncError(AUTH_EXPIRED, "Google Ads rejected the access token")
    if status == 429 or "RESOURCE_EXHAUSTED" in body:
        return AdSyncError(RATE_LIMITED, "Google Ads rate limit reached")
    if status >= 500:
        return AdSyncError(UPSTREAM, f"Google Ads API error {status}")
    if "DEVELOPER_TOKEN" in body or "CLOUD_PROJECT_NOT_APPROVED" in body:
        return AdSyncError(PERMISSION, "Google Ads developer token is not approved for this account")
    if any(code in body for code in ("CUSTOMER_NOT_FOUND", "INVALID_CUSTOMER_ID", "CUSTOMER_NOT_ENABLED",
                                     "REQUESTED_METRICS_FOR_MANAGER")):
        return AdSyncError(ACCOUNT_SELECTION, "Selected Google Ads account is not usable (not found, disabled or a manager account)")
    if status == 403 or "PERMISSION_DENIED" in body or "NOT_ADS_USER" in body:
        return AdSyncError(PERMISSION, "This Google login has no access to the selected Google Ads account")
    return AdSyncError(UPSTREAM, f"Google Ads API error {status}")


async def _google_access_token(client: httpx.AsyncClient, refresh_token: str) -> str:
    if not (settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET and settings.GOOGLE_ADS_DEVELOPER_TOKEN):
        raise AdSyncError(NOT_CONFIGURED, "GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / GOOGLE_ADS_DEVELOPER_TOKEN not set on server")
    try:
        resp = await client.post(GOOGLE_TOKEN_URL, data={
            "client_id": settings.GOOGLE_CLIENT_ID,
            "client_secret": settings.GOOGLE_CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })
    except httpx.HTTPError as exc:
        raise AdSyncError(UPSTREAM, f"Could not reach Google OAuth ({type(exc).__name__})")
    if resp.status_code >= 500:
        raise AdSyncError(UPSTREAM, f"Google OAuth error {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if not resp.is_success:
        error = payload.get("error") if isinstance(payload, dict) else None
        if error == "invalid_grant":
            raise AdSyncError(AUTH_EXPIRED, "Google Ads authorization expired or was revoked (invalid_grant)")
        if error in ("invalid_client", "unauthorized_client"):
            raise AdSyncError(NOT_CONFIGURED, f"Google OAuth client rejected ({error})")
        raise AdSyncError(UPSTREAM, f"Google OAuth refresh failed (HTTP {resp.status_code})")
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise AdSyncError(UPSTREAM, "Google OAuth returned no access token")
    return token


async def _google_search(client: httpx.AsyncClient, access_token: str, customer_id: str, query: str) -> list[dict]:
    try:
        resp = await client.post(
            f"{GOOGLE_ADS_API}/customers/{customer_id}/googleAds:searchStream",
            headers={
                "Authorization": f"Bearer {access_token}",
                "developer-token": settings.GOOGLE_ADS_DEVELOPER_TOKEN,
                "Content-Type": "application/json",
            },
            json={"query": query},
        )
    except httpx.HTTPError as exc:
        raise AdSyncError(UPSTREAM, f"Could not reach Google Ads ({type(exc).__name__})")
    if resp.status_code != 200:
        logger.warning("Google Ads searchStream HTTP %s for customer %s", resp.status_code, customer_id)
        raise _google_error(resp)
    try:
        batches = resp.json()
    except ValueError:
        raise AdSyncError(UPSTREAM, "Google Ads returned an unreadable response")
    rows: list[dict] = []
    for batch in batches if isinstance(batches, list) else [batches]:
        rows.extend(batch.get("results", []) if isinstance(batch, dict) else [])
    return rows


async def _google_account(client: httpx.AsyncClient, access_token: str, customer_id: str) -> dict:
    rows = await _google_search(
        client, access_token, customer_id,
        "SELECT customer.id, customer.descriptive_name, customer.currency_code, "
        "customer.time_zone, customer.manager FROM customer LIMIT 1",
    )
    if not rows:
        raise AdSyncError(ACCOUNT_SELECTION, "Google Ads returned no customer record for the selected account")
    customer = rows[0].get("customer", {})
    if customer.get("manager"):
        raise AdSyncError(ACCOUNT_SELECTION, "Selected Google Ads account is a manager (MCC) account; choose a client account")
    return {
        "account_id": str(customer.get("id") or customer_id),
        "account_name": customer.get("descriptiveName"),
        "currency": customer.get("currencyCode"),
        "timezone": customer.get("timeZone"),
    }


_GOOGLE_STATUS = {"ENABLED": CampaignStatus.ACTIVE, "PAUSED": CampaignStatus.PAUSED, "REMOVED": CampaignStatus.COMPLETED}
_GOOGLE_TYPE = {
    "SEARCH": "SEARCH", "DISPLAY": "DISPLAY", "VIDEO": "VIDEO", "SHOPPING": "SHOPPING",
    "MULTI_CHANNEL": "PMAX", "PERFORMANCE_MAX": "PMAX",
}


async def _google_campaigns(client: httpx.AsyncClient, access_token: str, customer_id: str,
                            since: date, until: date) -> list[dict]:
    campaign_rows = await _google_search(
        client, access_token, customer_id,
        "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
        "campaign_budget.amount_micros FROM campaign WHERE campaign.status != 'REMOVED'",
    )
    metric_rows = await _google_search(
        client, access_token, customer_id,
        "SELECT campaign.id, metrics.impressions, metrics.clicks, metrics.cost_micros, "
        "metrics.conversions, metrics.ctr, metrics.average_cpc FROM campaign "
        f"WHERE segments.date BETWEEN '{since.isoformat()}' AND '{until.isoformat()}'",
    )
    metrics_by_id: dict[str, dict] = {}
    for row in metric_rows:
        cid = str(row.get("campaign", {}).get("id", ""))
        if cid:
            metrics_by_id[cid] = row.get("metrics", {})

    campaigns = []
    for row in campaign_rows:
        camp = row.get("campaign", {})
        cid = str(camp.get("id", ""))
        if not cid:
            continue
        m = metrics_by_id.get(cid, {})  # no metrics row in the window == no activity
        g_impressions = int(m.get("impressions", 0) or 0)
        g_clicks = int(m.get("clicks", 0) or 0)
        # Google returns CTR as a decimal (0.0217 for 2.17%).
        # Fall back to computing from clicks/impressions if the field is
        # missing or zero despite having delivery data.
        g_ctr = float(m.get("ctr", 0) or 0) * 100
        if g_ctr == 0.0 and g_impressions > 0 and g_clicks > 0:
            g_ctr = (g_clicks / g_impressions) * 100
        campaigns.append({
            "provider_id": cid,
            "name": camp.get("name") or f"Google Ads campaign {cid}",
            "status": _GOOGLE_STATUS.get(camp.get("status", "")),
            "campaign_type": _GOOGLE_TYPE.get(camp.get("advertisingChannelType", ""), "SEARCH"),
            "daily_budget": int(row.get("campaignBudget", {}).get("amountMicros", 0) or 0) / 1e6,
            "impressions": g_impressions,
            "clicks": g_clicks,
            "conversions": float(m.get("conversions", 0) or 0),
            "spend": int(m.get("costMicros", 0) or 0) / 1e6,
            "cpc": int(m.get("averageCpc", 0) or 0) / 1e6,
            "ctr": g_ctr,
        })
    return campaigns


async def _google_fetch(doctor: Doctor, with_campaigns: bool) -> tuple[dict, list[dict] | None, tuple[date, date] | None]:
    from app.core.encryption import decrypt_value

    customer_id = _google_customer_id(doctor)
    refresh_token = decrypt_value(doctor.google_ads_refresh_token) if doctor.google_ads_refresh_token else None
    if not refresh_token:
        raise AdSyncError(AUTH_EXPIRED, "No usable Google Ads authorization stored; reconnect")
    if not customer_id:
        raise AdSyncError(ACCOUNT_SELECTION, "No Google Ads customer account selected")
    async with _http_client() as client:
        access_token = await _google_access_token(client, refresh_token)
        account = await _google_account(client, access_token, customer_id)
        if not with_campaigns:
            return account, None, None
        window = metrics_window(account.get("timezone"))
        campaigns = await _google_campaigns(client, access_token, customer_id, *window)
    return account, campaigns, window


# ---------------------------------------------------------------------------
# Meta Ads
# ---------------------------------------------------------------------------

def _meta_error(resp: httpx.Response) -> AdSyncError:
    try:
        err = resp.json().get("error", {}) or {}
    except (ValueError, AttributeError):
        err = {}
    code = err.get("code")
    subcode = err.get("error_subcode")
    if code == 190:
        return AdSyncError(AUTH_EXPIRED, "Meta access token expired or was revoked (code 190)")
    if code in (4, 17, 32, 613) or (isinstance(code, int) and 80000 <= code <= 80014):
        return AdSyncError(RATE_LIMITED, f"Meta rate limit reached (code {code})")
    if code == 10 or (isinstance(code, int) and 200 <= code <= 299):
        return AdSyncError(PERMISSION, f"Meta permission missing (code {code})")
    if code == 100 and subcode == 33:
        return AdSyncError(ACCOUNT_SELECTION, "Selected Meta ad account does not exist or this login cannot access it")
    if resp.status_code >= 500 or code in (1, 2):
        return AdSyncError(UPSTREAM, f"Meta Graph API error (HTTP {resp.status_code}, code {code})")
    return AdSyncError(UPSTREAM, f"Meta Graph API error (HTTP {resp.status_code}, code {code})")


async def _meta_get(client: httpx.AsyncClient, url: str, params: dict | None) -> dict:
    try:
        resp = await client.get(url, params=params)
    except httpx.HTTPError as exc:
        raise AdSyncError(UPSTREAM, f"Could not reach Meta ({type(exc).__name__})")
    if resp.status_code != 200:
        logger.warning("Meta Graph HTTP %s", resp.status_code)
        raise _meta_error(resp)
    try:
        return resp.json()
    except ValueError:
        raise AdSyncError(UPSTREAM, "Meta returned an unreadable response")


async def _meta_paged(client: httpx.AsyncClient, url: str, params: dict) -> list[dict]:
    items: list[dict] = []
    next_url: str | None = url
    next_params: dict | None = params
    for _ in range(50):  # hard cap on pages
        page = await _meta_get(client, next_url, next_params)
        items.extend(page.get("data", []))
        next_url = (page.get("paging") or {}).get("next")
        next_params = None  # "next" already carries the query string
        if not next_url:
            break
    return items


def _meta_account_path(doctor: Doctor) -> str:
    account_id = (doctor.meta_ads_account_id or "").strip()
    return account_id if account_id.startswith("act_") else f"act_{account_id}"


_META_STATUS = {
    "ACTIVE": CampaignStatus.ACTIVE, "PAUSED": CampaignStatus.PAUSED,
    "DELETED": CampaignStatus.COMPLETED, "ARCHIVED": CampaignStatus.COMPLETED,
}
_META_TYPE = {"OUTCOME_LEADS": "LEAD_GEN", "LEAD_GENERATION": "LEAD_GEN", "OUTCOME_AWARENESS": "AWARENESS",
              "BRAND_AWARENESS": "AWARENESS", "REACH": "AWARENESS", "OUTCOME_TRAFFIC": "TRAFFIC",
              "MESSAGES": "MESSAGES", "OUTCOME_ENGAGEMENT": "ENGAGEMENT", "OUTCOME_SALES": "SALES"}
_META_CONVERSION_ACTIONS = ("lead", "onsite_conversion.messaging_conversation_started_7d")


async def _meta_fetch(doctor: Doctor, with_campaigns: bool) -> tuple[dict, list[dict] | None, tuple[date, date] | None]:
    from app.core.encryption import decrypt_value

    token = decrypt_value(doctor.meta_ads_access_token) if doctor.meta_ads_access_token else None
    if not token:
        raise AdSyncError(AUTH_EXPIRED, "No usable Meta Ads authorization stored; reconnect")
    if not doctor.meta_ads_account_id:
        raise AdSyncError(ACCOUNT_SELECTION, "No Meta ad account selected")
    act = _meta_account_path(doctor)
    async with _http_client() as client:
        info = await _meta_get(client, f"{META_GRAPH}/{act}", {
            "access_token": token, "fields": "id,name,account_status,currency,timezone_name",
        })
        account = {
            "account_id": info.get("id") or act,
            "account_name": info.get("name"),
            "currency": info.get("currency"),
            "timezone": info.get("timezone_name"),
            "account_status": info.get("account_status"),
        }
        if not with_campaigns:
            return account, None, None
        since, until = metrics_window(account.get("timezone"))
        raw_campaigns = await _meta_paged(client, f"{META_GRAPH}/{act}/campaigns", {
            "access_token": token, "fields": "id,name,status,objective,daily_budget", "limit": 200,
        })
        insights = await _meta_paged(client, f"{META_GRAPH}/{act}/insights", {
            "access_token": token, "level": "campaign",
            "fields": "campaign_id,impressions,clicks,spend,ctr,cpc,actions",
            "time_range": json.dumps({"since": since.isoformat(), "until": until.isoformat()}),
            "limit": 500,
        })
    by_id = {str(row.get("campaign_id")): row for row in insights if row.get("campaign_id")}
    campaigns = []
    for camp in raw_campaigns:
        cid = str(camp.get("id", ""))
        if not cid:
            continue
        m = by_id.get(cid, {})  # no insights row in the window == no delivery
        conversions = sum(
            float(a.get("value", 0) or 0) for a in (m.get("actions") or [])
            if a.get("action_type") in _META_CONVERSION_ACTIONS
        )
        impressions = int(m.get("impressions", 0) or 0)
        clicks = int(m.get("clicks", 0) or 0)
        # Meta returns CTR as a percentage string (e.g. "2.17" for 2.17%).
        # Fall back to computing from clicks/impressions if the field is
        # missing or zero despite having delivery data.
        raw_ctr = float(m.get("ctr", 0) or 0)
        if raw_ctr == 0.0 and impressions > 0 and clicks > 0:
            raw_ctr = (clicks / impressions) * 100
        campaigns.append({
            "provider_id": cid,
            "name": camp.get("name") or f"Meta campaign {cid}",
            "status": _META_STATUS.get(camp.get("status", "")),
            "campaign_type": _META_TYPE.get(camp.get("objective", ""), (camp.get("objective") or "META")[:50]),
            # Meta budgets are in the currency's minor unit (cents/paise)
            "daily_budget": int(camp.get("daily_budget") or 0) / 100,
            "impressions": impressions,
            "clicks": clicks,
            "conversions": conversions,
            "spend": float(m.get("spend", 0) or 0),
            "cpc": float(m.get("cpc", 0) or 0),
            "ctr": raw_ctr,
        })
    return account, campaigns, (since, until)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def is_connected_locally(doctor: Doctor, platform: str) -> bool:
    """The clinic has stored its own OAuth credentials for this platform."""
    if platform == "GOOGLE":
        return bool(doctor.google_ads_refresh_token)
    return bool(doctor.meta_ads_access_token)


async def get_sync_state(db: AsyncSession, doctor_id, platform: str, create: bool = False) -> AdPlatformSync | None:
    query = select(AdPlatformSync).where(
        AdPlatformSync.doctor_id == doctor_id, AdPlatformSync.platform == platform
    )
    row = (await db.execute(query)).scalar_one_or_none()
    if row is None and create:
        # Concurrent requests (double clicks, import + re-sync, the scheduler)
        # can all reach this point; create the row atomically and re-read it
        # instead of failing on uq_ad_platform_syncs_doctor_platform.
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as dialect_insert
        else:
            from sqlalchemy.dialects.sqlite import insert as dialect_insert
        await db.execute(
            dialect_insert(AdPlatformSync)
            .values(id=uuid.uuid4(), doctor_id=doctor_id, platform=platform)
            .on_conflict_do_nothing(index_elements=["doctor_id", "platform"])
        )
        row = (await db.execute(query)).scalar_one()
    return row


def _apply_account(state: AdPlatformSync, account: dict) -> None:
    for key in ("account_id", "account_name", "currency", "timezone"):
        value = account.get(key)
        if value:
            setattr(state, key, str(value)[:255])


def _clear_credentials(doctor: Doctor, platform: str) -> None:
    """Drop a token the provider has declared dead so the UI asks to reconnect.

    The selected account id is kept so reconnecting restores the same account.
    """
    if platform == "GOOGLE":
        doctor.google_ads_refresh_token = None
        doctor.google_ads_connected = False
    else:
        doctor.meta_ads_access_token = None
        doctor.meta_ads_connected = False


async def _record_error(db: AsyncSession, doctor: Doctor, platform: str, state: AdPlatformSync,
                        err: AdSyncError, *, is_check: bool) -> None:
    now = _now()
    state.last_error_category = err.category
    state.last_error_detail = err.detail
    state.last_error_at = now
    if is_check:
        state.last_check_at = now
        state.last_check_ok = False
    if err.category == AUTH_EXPIRED and (
        "invalid_grant" in err.detail or "code 190" in err.detail
    ):
        _clear_credentials(doctor, platform)
    await db.commit()
    logger.warning("%s %s failed for clinic %s: %s",
                   _PLATFORM_LABEL[platform], "check" if is_check else "sync", doctor.id, err.category)


def _error_payload(platform: str, err: AdSyncError) -> dict:
    return {
        "ok": False,
        "platform": platform,
        "category": err.category,
        "message": err.detail,
        "action": _ACTIONS.get(err.category),
    }


async def _fetch(doctor: Doctor, platform: str, with_campaigns: bool):
    if platform == "GOOGLE":
        return await _google_fetch(doctor, with_campaigns)
    return await _meta_fetch(doctor, with_campaigns)


async def check_connection(db: AsyncSession, doctor: Doctor, platform: str) -> dict:
    """Read-only call to the provider confirming the stored credentials work."""
    if not is_connected_locally(doctor, platform):
        state = await get_sync_state(db, doctor.id, platform)
        return {"ok": False, "platform": platform, **describe_state(doctor, platform, state)}
    state = await get_sync_state(db, doctor.id, platform, create=True)
    try:
        account, _, _ = await _fetch(doctor, platform, with_campaigns=False)
    except AdSyncError as err:
        await _record_error(db, doctor, platform, state, err, is_check=True)
        return {**_error_payload(platform, err), **describe_state(doctor, platform, state)}
    now = _now()
    _apply_account(state, account)
    state.last_check_at = now
    state.last_check_ok = True
    state.last_error_category = None
    state.last_error_detail = None
    state.last_error_at = None
    if platform == "GOOGLE":
        doctor.google_ads_connected = True
    else:
        doctor.meta_ads_connected = True
    await db.commit()
    return {"ok": True, "platform": platform, "account": account, **describe_state(doctor, platform, state)}


def _round_money(value: float) -> int:
    return int(Decimal(str(value or 0)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


async def _upsert_campaigns(db: AsyncSession, doctor: Doctor, platform: str,
                            account: dict, items: list[dict]) -> tuple[int, int]:
    enum_platform = AdPlatform(platform)
    existing = (await db.execute(
        select(Campaign).where(Campaign.doctor_id == doctor.id, Campaign.platform == enum_platform)
        .order_by(Campaign.created_at)
    )).scalars().all()
    by_provider_id: dict[str, Campaign] = {}
    for row in existing:
        if row.platform_campaign_id:
            by_provider_id.setdefault(row.platform_campaign_id, row)

    now = _now()
    created = updated = 0
    for item in items:
        row = by_provider_id.get(item["provider_id"])
        if row is None:
            row = Campaign(
                doctor_id=doctor.id,
                platform=enum_platform,
                platform_campaign_id=item["provider_id"],
                name=item["name"][:255],
                status=item["status"] or CampaignStatus.DRAFT,
                campaign_type=item["campaign_type"],
                target_location=f"{doctor.city}, {doctor.state}" if doctor.city else None,
                target_radius_km=doctor.geo_radius_km or 5,
            )
            db.add(row)
            by_provider_id[item["provider_id"]] = row
            created += 1
        else:
            updated += 1
            row.name = item["name"][:255]
            if item["status"] is not None:
                row.status = item["status"]
            row.campaign_type = item["campaign_type"]
        if account.get("currency"):
            row.currency = str(account["currency"])[:3]
        row.daily_budget = _round_money(item["daily_budget"])
        row.total_budget = _round_money(item["daily_budget"] * 30.4)
        row.impressions = item["impressions"]
        row.clicks = item["clicks"]
        row.conversions = int(round(item["conversions"]))
        row.spend = _round_money(item["spend"])
        row.cpc = round(item["cpc"], 2)
        # CTR stored as percentage; recompute from clicks/impressions if the
        # source value is zero but delivery occurred (guards against API gaps).
        ctr_value = item["ctr"]
        if ctr_value == 0.0 and item["impressions"] > 0 and item["clicks"] > 0:
            ctr_value = (item["clicks"] / item["impressions"]) * 100
        row.ctr = round(ctr_value, 2)
        row.cost_per_conversion = round(item["spend"] / item["conversions"], 2) if item["conversions"] else 0.0
        row.last_synced_at = now
        row.error_message = None
    return created, updated


async def sync_campaigns(db: AsyncSession, doctor: Doctor, platform: str) -> dict:
    """Import new and refresh existing campaigns + 30-day metrics for one platform.

    On any provider failure nothing is written to campaigns; the failure is
    recorded on the clinic's sync state and returned with ``ok: False``.
    """
    if not is_connected_locally(doctor, platform):
        state = await get_sync_state(db, doctor.id, platform)
        return {"ok": False, "platform": platform, **describe_state(doctor, platform, state)}
    state = await get_sync_state(db, doctor.id, platform, create=True)
    state.last_sync_attempt_at = _now()
    try:
        account, items, window = await _fetch(doctor, platform, with_campaigns=True)
    except AdSyncError as err:
        await _record_error(db, doctor, platform, state, err, is_check=False)
        return {**_error_payload(platform, err), **describe_state(doctor, platform, state)}

    created, updated = await _upsert_campaigns(db, doctor, platform, account, items or [])
    now = _now()
    _apply_account(state, account)
    state.last_check_at = now
    state.last_check_ok = True
    state.last_successful_sync = now
    state.last_sync_campaign_count = len(items or [])
    state.metrics_since, state.metrics_until = (d.isoformat() for d in window)
    state.last_error_category = None
    state.last_error_detail = None
    state.last_error_at = None
    if platform == "GOOGLE":
        doctor.google_ads_connected = True
    else:
        doctor.meta_ads_connected = True
    await db.commit()
    return {
        "ok": True,
        "platform": platform,
        "created": created,
        "updated": updated,
        "campaign_count": len(items or []),
        "currency": state.currency,
        "timezone": state.timezone,
        "metrics_since": state.metrics_since,
        "metrics_until": state.metrics_until,
        **describe_state(doctor, platform, state),
    }


async def sync_all_connected(db: AsyncSession) -> dict:
    """Cron entry point: sync every clinic that has its own ad credentials."""
    if not settings.ADS_ENABLED:
        return {"skipped": "ADS_ENABLED is false", "clinics": 0, "synced": 0, "failed": 0, "errors": []}
    doctors = (await db.execute(
        select(Doctor).where(
            (Doctor.google_ads_refresh_token.isnot(None)) | (Doctor.meta_ads_access_token.isnot(None))
        )
    )).scalars().all()
    summary = {"clinics": len(doctors), "synced": 0, "failed": 0, "errors": []}
    for doctor in doctors:
        for platform in PLATFORMS:
            if not is_connected_locally(doctor, platform):
                continue
            try:
                result = await sync_campaigns(db, doctor, platform)
            except Exception as exc:  # never let one clinic stop the run
                await db.rollback()
                logger.exception("Ad sync crashed for clinic %s %s", doctor.id, platform)
                result = {"ok": False, "category": UPSTREAM, "message": type(exc).__name__}
            if result.get("ok"):
                summary["synced"] += 1
            else:
                summary["failed"] += 1
                summary["errors"].append({
                    "clinic": str(doctor.id), "platform": platform, "category": result.get("category"),
                })
    return summary


# ---------------------------------------------------------------------------
# State for the UI
# ---------------------------------------------------------------------------

def server_configured(platform: str) -> bool:
    if platform == "GOOGLE":
        return bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET and settings.GOOGLE_ADS_DEVELOPER_TOKEN)
    return bool(settings.META_APP_ID and settings.META_APP_SECRET)


def describe_state(doctor: Doctor, platform: str, state: AdPlatformSync | None, now: datetime | None = None) -> dict:
    """Truthful connection state for one clinic + platform.

    connected is reported only when the clinic's own credentials exist AND the
    most recent provider call (check or sync) succeeded.
    """
    now = now or _now()
    label = _PLATFORM_LABEL[platform]
    last_success = _aware(state.last_successful_sync) if state else None
    last_check_at = _aware(state.last_check_at) if state else None
    last_error_at = _aware(state.last_error_at) if state else None
    category = state.last_error_category if state else None
    base = {
        "last_successful_sync": last_success.isoformat() if last_success else None,
        "last_check_at": last_check_at.isoformat() if last_check_at else None,
        "last_error_category": category,
        "last_error_detail": state.last_error_detail if state else None,
        "account_id": (state.account_id if state else None)
        or (doctor.google_ads_customer_id if platform == "GOOGLE" else doctor.meta_ads_account_id),
        "account_name": state.account_name if state else None,
        "currency": state.currency if state else None,
        "timezone": state.timezone if state else None,
        "metrics_since": state.metrics_since if state else None,
        "metrics_until": state.metrics_until if state else None,
        "campaign_count": state.last_sync_campaign_count if state else None,
        "needs_reconnect": False,
    }

    def out(status: str, detail: str, **extra) -> dict:
        return {**base, "status": status, "detail": detail, **extra}

    if not settings.ADS_ENABLED:
        return out("disabled", f"{label} is turned off on this server (ADS_ENABLED is false)")
    if not is_connected_locally(doctor, platform):
        if category == AUTH_EXPIRED:
            return out("expired", f"{label} authorization expired or was revoked — reconnect", needs_reconnect=True)
        if not server_configured(platform):
            missing = ("GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_ADS_DEVELOPER_TOKEN"
                       if platform == "GOOGLE" else "META_APP_ID, META_APP_SECRET")
            return out("not_connected", f"Server is missing {label} app credentials ({missing})")
        return out("not_connected", f"Click Connect to link your clinic's {label} account")

    if category:
        mapping = {
            AUTH_EXPIRED: ("expired", f"{label} authorization expired or was revoked — reconnect", True),
            PERMISSION: ("permission", f"{label} permission problem: {base['last_error_detail']}", True),
            ACCOUNT_SELECTION: ("account_selection", f"{label} account problem: {base['last_error_detail']}", True),
            NOT_CONFIGURED: ("not_connected", f"{label} server configuration problem: {base['last_error_detail']}", False),
        }
        status, detail, reconnect = mapping.get(
            category, ("upstream_error", f"Last {label} sync failed: {base['last_error_detail']}", False)
        )
        return out(status, detail, needs_reconnect=reconnect)

    verified = bool(state and state.last_check_ok)
    if not verified and not last_success:
        return out("unverified", f"{label} credentials stored but not verified yet — run Check connection")
    account = base["account_name"] or base["account_id"]
    connected = f"Connected — {account}" if account else "Connected"
    if last_success and now - last_success > STALE_AFTER:
        return out("stale", f"{label} data last synced {last_success.strftime('%Y-%m-%d %H:%M UTC')} (over 24h ago)")
    if last_success is None:
        return out("connected", f"{connected}; campaigns not imported yet")
    if not state.last_sync_campaign_count:
        return out("empty", f"{connected}; the account has no campaigns")
    return out("connected", connected)
