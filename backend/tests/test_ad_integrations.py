"""Google Ads / Meta Ads connection, sync and status truthfulness.

All provider traffic goes through httpx.MockTransport (ad_sync._http_client is
replaced); no real Google or Meta API is contacted. Synthetic data only.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.campaign import AdPlatform, AdPlatformSync, Campaign, CampaignStatus
from app.models.doctor import Doctor
from app.services import ad_sync

API = "/api/v1"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _ads_env(monkeypatch):
    monkeypatch.setattr(settings, "ADS_ENABLED", True)
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(settings, "GOOGLE_ADS_DEVELOPER_TOKEN", "test-dev-token")
    monkeypatch.setattr(settings, "META_APP_ID", "123456")
    monkeypatch.setattr(settings, "META_APP_SECRET", "test-meta-secret")
    # A server-wide Meta token must never be used for a clinic.
    monkeypatch.setattr(settings, "META_ACCESS_TOKEN", "SERVER-WIDE-TOKEN", raising=False)


def _install(monkeypatch, handler):
    calls = []

    def recording(request: httpx.Request):
        calls.append(request)
        return handler(request)

    monkeypatch.setattr(
        ad_sync, "_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(recording)),
    )
    return calls


async def _clinic(client, db_session, label: str, *, google=None, meta=None) -> tuple[dict, Doctor]:
    resp = await client.post(f"{API}/auth/signup", json={
        "full_name": f"Dr Synthetic {label}",
        "email": f"ads-{label}-{uuid.uuid4().hex[:6]}@synthetic.example.com",
        "phone": "+919000000000",
        "password": "SyntheticTest123!",
    })
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    me = (await client.get(f"{API}/auth/me", headers=headers)).json()
    doctor = (await db_session.execute(select(Doctor).where(Doctor.id == uuid.UUID(me["id"])))).scalar_one()
    if google:
        doctor.google_ads_refresh_token = google["refresh_token"]
        doctor.google_ads_customer_id = google["customer_id"]
        doctor.google_ads_connected = True
    if meta:
        doctor.meta_ads_access_token = meta["token"]
        doctor.meta_ads_account_id = meta["account_id"]
        doctor.meta_ads_connected = True
    await db_session.commit()
    return headers, doctor


GOOGLE_CUSTOMER = {"customer": {"id": "1112223334", "descriptiveName": "Synthetic Dental",
                                "currencyCode": "INR", "timeZone": "Asia/Kolkata", "manager": False}}


def google_handler(campaigns=None, metrics=None, *, token_status=200, token_body=None,
                   search_status=200, search_body="", refresh_tokens=None):
    campaigns = campaigns if campaigns is not None else [
        {"campaign": {"id": "101", "name": "Root Canal Search", "status": "ENABLED",
                      "advertisingChannelType": "SEARCH"}, "campaignBudget": {"amountMicros": "500000000"}},
        {"campaign": {"id": "102", "name": "Braces PMax", "status": "PAUSED",
                      "advertisingChannelType": "PERFORMANCE_MAX"}, "campaignBudget": {"amountMicros": "300000000"}},
    ]
    metrics = metrics if metrics is not None else [
        {"campaign": {"id": "101"}, "metrics": {"impressions": "1000", "clicks": "50", "costMicros": "2500000000",
                                                "conversions": 4.0, "ctr": 0.05, "averageCpc": "50000000"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            form = parse_qs(request.content.decode())
            if refresh_tokens is not None:
                refresh_tokens.append(form["refresh_token"][0])
            if token_status != 200:
                return httpx.Response(token_status, json=token_body or {"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "ya29.synthetic"})
        assert request.url.host == "googleads.googleapis.com"
        if search_status != 200:
            return httpx.Response(search_status, text=search_body or "upstream failure")
        query = json.loads(request.content)["query"]
        if "FROM customer" in query:
            return httpx.Response(200, json=[{"results": [GOOGLE_CUSTOMER]}])
        if "segments.date" in query:
            return httpx.Response(200, json=[{"results": metrics}])
        return httpx.Response(200, json=[{"results": campaigns}])

    return handler


def _no_calls(request):  # pragma: no cover - asserting it is never called
    raise AssertionError(f"provider must not be called: {request.url}")


async def _campaigns(db_session, doctor_id, platform=AdPlatform.GOOGLE):
    return (await db_session.execute(
        select(Campaign).where(Campaign.doctor_id == doctor_id, Campaign.platform == platform)
        .execution_options(populate_existing=True)
    )).scalars().all()


async def _reload(db_session, doctor_id) -> Doctor:
    return (await db_session.execute(
        select(Doctor).where(Doctor.id == doctor_id).execution_options(populate_existing=True)
    )).scalar_one()


# ---------------------------------------------------------------------------
# connected
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_google_import_persists_campaigns_metrics_currency_and_status(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "g1",
                                    google={"refresh_token": "rt-A", "customer_id": "111-222-3334"})
    calls = _install(monkeypatch, google_handler())

    resp = await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "success"
    assert body["created"] == 2 and body["updated"] == 0
    assert body["currency"] == "INR" and body["timezone"] == "Asia/Kolkata"

    # metrics requested for the last 30 complete days in the ACCOUNT timezone
    since, until = ad_sync.metrics_window("Asia/Kolkata")
    metric_queries = [json.loads(c.content)["query"] for c in calls
                      if c.url.host == "googleads.googleapis.com" and "segments.date" in json.loads(c.content)["query"]]
    assert metric_queries and f"BETWEEN '{since}' AND '{until}'" in metric_queries[0]
    assert body["metrics_since"] == since.isoformat() and body["metrics_until"] == until.isoformat()

    rows = {c.platform_campaign_id: c for c in await _campaigns(db_session, doctor.id)}
    assert set(rows) == {"101", "102"}
    active = rows["101"]
    assert (active.impressions, active.clicks, active.conversions, active.spend) == (1000, 50, 4, 2500)
    assert active.ctr == 5.0 and active.cpc == 50.0 and active.daily_budget == 500
    assert active.status == CampaignStatus.ACTIVE and active.currency == "INR"
    assert active.last_synced_at is not None
    # no metrics row in the window is a real zero, not an invention
    assert (rows["102"].impressions, rows["102"].spend) == (0, 0)
    assert rows["102"].campaign_type == "PMAX"

    listing = (await client.get(f"{API}/campaigns/", headers=headers)).json()
    assert listing["count"] == 2 and listing["ads_enabled"] is True
    assert listing["sync_status"]["GOOGLE"]["status"] == "connected"
    assert listing["sync_status"]["GOOGLE"]["last_successful_sync"]
    assert listing["campaigns"][0]["last_synced_at"]

    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()
    assert integ["google_ads"]["status"] == "connected"
    assert integ["google_ads"]["currency"] == "INR"


@pytest.mark.asyncio
async def test_check_endpoint_is_read_only_and_verifies(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "chk",
                                    google={"refresh_token": "rt-C", "customer_id": "1112223334"})
    calls = _install(monkeypatch, google_handler())

    before = (await client.get(f"{API}/auth/integrations", headers=headers)).json()["google_ads"]
    assert before["status"] == "unverified"  # a stored token alone is not "connected"

    resp = await client.get(f"{API}/integrations/google-ads/check", headers=headers)
    assert resp.status_code == 200 and resp.json()["ok"] is True
    queries = [json.loads(c.content)["query"] for c in calls if c.url.host == "googleads.googleapis.com"]
    assert queries == [q for q in queries if "FROM customer" in q]  # only the account read
    assert await _campaigns(db_session, doctor.id) == []

    after = (await client.get(f"{API}/auth/integrations", headers=headers)).json()["google_ads"]
    assert after["status"] == "connected"


# ---------------------------------------------------------------------------
# empty / dedupe
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_empty_account_is_a_real_zero(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "empty",
                                    google={"refresh_token": "rt-E", "customer_id": "1112223334"})
    _install(monkeypatch, google_handler(campaigns=[], metrics=[]))

    resp = await client.post(f"{API}/integrations/google-ads/resync-all", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["campaign_count"] == 0
    assert "no campaigns" in resp.json()["message"]
    assert await _campaigns(db_session, doctor.id) == []
    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()
    assert integ["google_ads"]["status"] == "empty"


@pytest.mark.asyncio
async def test_resync_dedupes_on_provider_id_and_upserts_metrics(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "dedupe",
                                    google={"refresh_token": "rt-D", "customer_id": "1112223334"})
    _install(monkeypatch, google_handler())
    assert (await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=headers)).status_code == 200

    new_metrics = [{"campaign": {"id": "101"}, "metrics": {"impressions": "1500", "clicks": "70",
                                                           "costMicros": "3000000000", "conversions": 6.0,
                                                           "ctr": 0.0466, "averageCpc": "42857142"}}]
    _install(monkeypatch, google_handler(metrics=new_metrics))
    for path in ("resync-all", "import-campaigns", "resync-all"):
        resp = await client.post(f"{API}/integrations/google-ads/{path}", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["created"] == 0 and resp.json()["updated"] == 2

    rows = await _campaigns(db_session, doctor.id)
    assert len(rows) == 2
    row = next(r for r in rows if r.platform_campaign_id == "101")
    assert (row.impressions, row.clicks, row.conversions, row.spend) == (1500, 70, 6, 3000)


# ---------------------------------------------------------------------------
# disabled
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_disabled_blocks_provider_calls_and_says_so(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "off",
                                    google={"refresh_token": "rt-O", "customer_id": "1112223334"},
                                    meta={"token": "mt-O", "account_id": "act_999"})
    db_session.add(Campaign(doctor_id=doctor.id, platform=AdPlatform.GOOGLE, name="Kept",
                            platform_campaign_id="555", impressions=10))
    await db_session.commit()
    _install(monkeypatch, _no_calls)
    monkeypatch.setattr(settings, "ADS_ENABLED", False)

    assert (await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=headers)).status_code == 403
    assert (await client.post(f"{API}/integrations/meta-ads/resync-all", headers=headers)).status_code == 403
    assert (await client.get(f"{API}/integrations/google-ads/connect", headers=headers)).status_code == 403
    check = (await client.get(f"{API}/integrations/meta-ads/check", headers=headers)).json()
    assert check["status"] == "disabled" and check["ok"] is False

    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()
    assert integ["google_ads"]["status"] == "disabled"
    assert integ["meta_ads"]["status"] == "disabled"
    assert "ADS_ENABLED" in integ["meta_ads"]["detail"]

    listing = (await client.get(f"{API}/campaigns/", headers=headers)).json()
    assert listing["ads_enabled"] is False and listing["count"] == 1  # reads still work
    campaign_id = listing["campaigns"][0]["id"]
    assert (await client.post(f"{API}/campaigns/{campaign_id}/sync", headers=headers)).status_code == 403


# ---------------------------------------------------------------------------
# expired / revoked credentials + reconnect
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_google_invalid_grant_clears_token_keeps_data_and_reconnect_recovers(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "exp",
                                    google={"refresh_token": "rt-dead", "customer_id": "1112223334"})
    synced_at = datetime(2026, 11, 1, tzinfo=timezone.utc)
    db_session.add(Campaign(doctor_id=doctor.id, platform=AdPlatform.GOOGLE, name="Existing",
                            platform_campaign_id="101", impressions=777, clicks=7, spend=70,
                            last_synced_at=synced_at))
    await db_session.commit()
    _install(monkeypatch, google_handler(token_status=400, token_body={"error": "invalid_grant"}))

    resp = await client.post(f"{API}/integrations/google-ads/resync-all", headers=headers)
    assert resp.status_code == 409
    body = resp.json()
    assert body["category"] == "auth_expired" and body["state"] == "expired"
    assert body["needs_reconnect"] is True
    assert "Reconnect" in body["detail"]

    refreshed = await _reload(db_session, doctor.id)
    assert refreshed.google_ads_refresh_token is None and refreshed.google_ads_connected is False
    assert refreshed.google_ads_customer_id == "1112223334"  # selection kept for reconnect
    row = (await _campaigns(db_session, doctor.id))[0]
    assert (row.impressions, row.spend) == (777, 70)  # failed sync never zeroes data
    assert row.last_synced_at.replace(tzinfo=timezone.utc) == synced_at

    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()["google_ads"]
    assert integ["status"] == "expired" and integ["needs_reconnect"] is True

    # Reconnect via the OAuth callback (provider calls mocked)
    import app.services.google_ads_oauth as oauth
    from app.api.v1.integrations import _create_oauth_state

    async def fake_exchange(code, redirect_uri):
        return {"access_token": "ya29.new", "refresh_token": "rt-new"}

    async def fake_customers(access_token):
        return [{"customer_id": "1112223334", "resource_name": "customers/1112223334"}]

    monkeypatch.setattr(oauth, "exchange_google_ads_code", fake_exchange)
    monkeypatch.setattr(oauth, "get_google_ads_customer_ids", fake_customers)
    state = _create_oauth_state("google_ads", str(doctor.id))
    cb = await client.get(f"{API}/integrations/google-ads/callback", params={"code": "c", "state": state})
    assert cb.status_code in (302, 307) and "google_ads=connected" in cb.headers["location"]

    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()["google_ads"]
    assert integ["status"] == "connected" and integ["last_error_category"] is None


@pytest.mark.asyncio
async def test_meta_code_190_marks_expired_and_clears_token(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "m190", meta={"token": "mt-dead", "account_id": "act_42"})

    def handler(request):
        return httpx.Response(400, json={"error": {"code": 190, "message": "Session has expired",
                                                   "type": "OAuthException"}})

    _install(monkeypatch, handler)
    resp = await client.get(f"{API}/integrations/meta-ads/check", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["ok"] is False and resp.json()["category"] == "auth_expired"
    refreshed = await _reload(db_session, doctor.id)
    assert refreshed.meta_ads_access_token is None and refreshed.meta_ads_connected is False
    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()
    assert integ["meta_ads"]["status"] == "expired"
    assert integ["whatsapp_ads"]["status"] == "not_connected"


@pytest.mark.asyncio
async def test_google_permission_denied_is_not_expiry(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "perm",
                                    google={"refresh_token": "rt-P", "customer_id": "1112223334"})
    _install(monkeypatch, google_handler(search_status=403, search_body='{"error":{"status":"PERMISSION_DENIED","details":[{"errors":[{"errorCode":{"authorizationError":"USER_PERMISSION_DENIED"}}]}]}}'))
    resp = await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=headers)
    assert resp.status_code == 409 and resp.json()["category"] == "permission"
    refreshed = await _reload(db_session, doctor.id)
    assert refreshed.google_ads_refresh_token == "rt-P"  # not a dead token; keep it
    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()["google_ads"]
    assert integ["status"] == "permission" and integ["needs_reconnect"] is True


# ---------------------------------------------------------------------------
# upstream failure / stale
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_upstream_5xx_is_an_error_not_zero_activity(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "5xx",
                                    google={"refresh_token": "rt-5", "customer_id": "1112223334"})
    db_session.add(Campaign(doctor_id=doctor.id, platform=AdPlatform.GOOGLE, name="Existing",
                            platform_campaign_id="101", impressions=300, clicks=30, spend=900))
    await db_session.commit()
    _install(monkeypatch, google_handler(search_status=503))

    resp = await client.post(f"{API}/integrations/google-ads/resync-all", headers=headers)
    assert resp.status_code == 502
    assert resp.json()["category"] == "upstream" and resp.json()["state"] == "upstream_error"
    row = (await _campaigns(db_session, doctor.id))[0]
    assert (row.impressions, row.clicks, row.spend) == (300, 30, 900)
    assert row.last_synced_at is None

    campaign_id = str(row.id)
    sync = await client.post(f"{API}/campaigns/{campaign_id}/sync", headers=headers)
    assert sync.status_code == 502

    listing = (await client.get(f"{API}/campaigns/", headers=headers)).json()
    assert listing["sync_status"]["GOOGLE"]["status"] == "upstream_error"
    assert listing["sync_status"]["GOOGLE"]["last_successful_sync"] is None


@pytest.mark.asyncio
async def test_stale_after_24h(client, db_session):
    _, doctor = await _clinic(client, db_session, "stale",
                              google={"refresh_token": "rt-S", "customer_id": "1112223334"})
    now = datetime.now(timezone.utc)
    state = AdPlatformSync(doctor_id=doctor.id, platform="GOOGLE", last_check_ok=True,
                           last_successful_sync=now - timedelta(hours=25), last_sync_campaign_count=3)
    assert ad_sync.describe_state(doctor, "GOOGLE", state, now=now)["status"] == "stale"
    state.last_successful_sync = now - timedelta(hours=2)
    assert ad_sync.describe_state(doctor, "GOOGLE", state, now=now)["status"] == "connected"


# ---------------------------------------------------------------------------
# Meta import
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_meta_import_with_paging_currency_timezone_and_conversions(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "meta", meta={"token": "mt-M", "account_id": "act_77"})
    seen_tokens = set()

    def handler(request: httpx.Request):
        params = parse_qs(urlparse(str(request.url)).query)
        seen_tokens.update(params.get("access_token", []))
        path = request.url.path
        if path.endswith("/act_77"):
            return httpx.Response(200, json={"id": "act_77", "name": "Synthetic Skin", "account_status": 1,
                                             "currency": "USD", "timezone_name": "America/New_York"})
        if path.endswith("/act_77/campaigns"):
            if "after" in params:
                return httpx.Response(200, json={"data": [
                    {"id": "m2", "name": "Awareness", "status": "PAUSED", "objective": "OUTCOME_AWARENESS"}]})
            return httpx.Response(200, json={
                "data": [{"id": "m1", "name": "Leads", "status": "ACTIVE", "objective": "OUTCOME_LEADS",
                          "daily_budget": "2500"}],
                "paging": {"next": "https://graph.facebook.com/v21.0/act_77/campaigns?access_token=mt-M&after=x"},
            })
        if path.endswith("/act_77/insights"):
            time_range = json.loads(params["time_range"][0])
            assert (time_range["since"], time_range["until"]) == tuple(
                d.isoformat() for d in ad_sync.metrics_window("America/New_York"))
            return httpx.Response(200, json={"data": [
                {"campaign_id": "m1", "impressions": "900", "clicks": "45", "spend": "30.50", "ctr": "5.0",
                 "cpc": "0.68", "actions": [{"action_type": "lead", "value": "3"},
                                            {"action_type": "link_click", "value": "45"}]}]})
        raise AssertionError(f"unexpected {request.url}")

    _install(monkeypatch, handler)
    resp = await client.post(f"{API}/integrations/meta-ads/import-campaigns", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["created"] == 2
    assert resp.json()["currency"] == "USD" and resp.json()["timezone"] == "America/New_York"
    assert seen_tokens == {"mt-M"}  # clinic token only, never the server-wide one

    rows = {c.platform_campaign_id: c for c in await _campaigns(db_session, doctor.id, AdPlatform.META)}
    m1 = rows["m1"]
    assert (m1.impressions, m1.clicks, m1.conversions, m1.spend, m1.daily_budget) == (900, 45, 3, 31, 25)
    assert m1.currency == "USD" and m1.campaign_type == "LEAD_GEN"
    assert (rows["m2"].impressions, rows["m2"].conversions) == (0, 0)

    # re-sync is idempotent: conversions are replaced, never accumulated
    await client.post(f"{API}/integrations/meta-ads/resync-all", headers=headers)
    rows = {c.platform_campaign_id: c for c in await _campaigns(db_session, doctor.id, AdPlatform.META)}
    assert len(rows) == 2 and rows["m1"].conversions == 3

    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()
    assert integ["meta_ads"]["status"] == "connected"
    assert integ["whatsapp_ads"]["status"] == "connected"


# ---------------------------------------------------------------------------
# isolation
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_two_clinics_isolated(client, db_session, monkeypatch):
    a_headers, a = await _clinic(client, db_session, "isoA", google={"refresh_token": "rt-A", "customer_id": "1112223334"})
    b_headers, b = await _clinic(client, db_session, "isoB", google={"refresh_token": "rt-B", "customer_id": "5556667778"})
    used = []
    _install(monkeypatch, google_handler(refresh_tokens=used))

    assert (await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=a_headers)).status_code == 200
    assert used == ["rt-A"]
    assert (await client.get(f"{API}/campaigns/", headers=b_headers)).json()["count"] == 0

    assert (await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=b_headers)).status_code == 200
    assert used == ["rt-A", "rt-B"]
    # same provider ids in two clinics -> two independent rows each
    assert len(await _campaigns(db_session, a.id)) == 2
    assert len(await _campaigns(db_session, b.id)) == 2

    a_list = (await client.get(f"{API}/campaigns/", headers=a_headers)).json()
    b_ids = {c["id"] for c in (await client.get(f"{API}/campaigns/", headers=b_headers)).json()["campaigns"]}
    assert not b_ids & {c["id"] for c in a_list["campaigns"]}
    cross = await client.get(f"{API}/campaigns/{a_list['campaigns'][0]['id']}", headers=b_headers)
    assert cross.status_code == 404

    # B's failure does not change A's status
    _install(monkeypatch, google_handler(token_status=400))
    await client.post(f"{API}/integrations/google-ads/resync-all", headers=b_headers)
    assert (await client.get(f"{API}/auth/integrations", headers=a_headers)).json()["google_ads"]["status"] == "connected"
    assert (await client.get(f"{API}/auth/integrations", headers=b_headers)).json()["google_ads"]["status"] == "expired"


# ---------------------------------------------------------------------------
# no fabricated data / truthful badges
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_no_fabricated_metrics_or_badges(client, db_session):
    from app.services.google_ads_engine import GoogleAdsEngine
    from app.services.meta_ads_engine import MetaAdsEngine

    headers, doctor = await _clinic(client, db_session, "nofake")

    engine = GoogleAdsEngine(db_session)
    engine.client = None
    data = await engine.get_campaign_metrics("1112223334")
    assert data["status"] == "not_connected" and data["campaigns"] == []
    assert not hasattr(GoogleAdsEngine, "_demo_metrics")

    # Env app credentials alone are not a clinic connection
    assert MetaAdsEngine(db_session).access_token is None
    integ = (await client.get(f"{API}/auth/integrations", headers=headers)).json()
    for key in ("google_ads", "meta_ads"):
        assert integ[key]["status"] == "not_connected"
        assert "Connected" not in integ[key]["detail"]

    # Unpublished drafts never get invented provider ids
    c = await MetaAdsEngine(db_session).create_campaign_from_onboarding(doctor)
    assert c.platform_campaign_id is None and c.status == CampaignStatus.DRAFT

    stats = (await client.get(f"{API}/campaigns/overview/stats", headers=headers)).json()
    assert "estimated_revenue" not in stats and "roi_percent" not in stats


@pytest.mark.asyncio
async def test_list_and_overview_expose_real_sync_time_and_error_category(client, db_session, monkeypatch):
    headers, doctor = await _clinic(client, db_session, "ovw",
                                    google={"refresh_token": "rt-OV", "customer_id": "1112223334"})
    _install(monkeypatch, google_handler())
    assert (await client.post(f"{API}/integrations/google-ads/import-campaigns", headers=headers)).status_code == 200

    for path in ("overview/stats", "overview/live"):
        body = (await client.get(f"{API}/campaigns/{path}", headers=headers)).json()
        assert body["scope"] == "lifetime"
        assert body["last_synced_at"] is not None
        assert body["metrics_windows"]["GOOGLE"]["timezone"] == "Asia/Kolkata"
        assert body["sync_status"]["GOOGLE"]["status"] == "connected"
        assert "estimated_revenue" not in body and "roi_percent" not in body

    listing = (await client.get(f"{API}/campaigns/", headers=headers)).json()
    assert all(c["last_synced_at"] and c["last_sync_error_category"] is None for c in listing["campaigns"])

    _install(monkeypatch, google_handler(search_status=500))
    assert (await client.post(f"{API}/integrations/google-ads/resync-all", headers=headers)).status_code == 502
    listing = (await client.get(f"{API}/campaigns/", headers=headers)).json()
    assert {c["last_sync_error_category"] for c in listing["campaigns"]} == {"upstream"}
    assert all(c["last_synced_at"] for c in listing["campaigns"])  # previous real sync time kept
    live = (await client.get(f"{API}/campaigns/overview/live", headers=headers)).json()
    assert live["sync_status"]["GOOGLE"]["last_error_category"] == "upstream"


@pytest.mark.asyncio
async def test_sync_state_creation_survives_concurrent_insert(db_session):
    """Another request created the row between our lookup and our insert."""
    from sqlalchemy import func, select as sa_select
    from app.models.campaign import AdPlatformSync
    from app.services import ad_sync

    doctor = Doctor(id=uuid.uuid4(), email=f"race-{uuid.uuid4().hex[:6]}@patientplex.ai",
                    full_name="Race Doc", phone="+910000000009", password_hash="x")
    db_session.add(doctor)
    await db_session.commit()

    # The competing request wins first.
    db_session.add(AdPlatformSync(doctor_id=doctor.id, platform="META"))
    await db_session.commit()

    real_execute = db_session.execute
    calls = {"n": 0}

    class _Empty:
        def scalar_one_or_none(self):
            return None

    async def racing_execute(stmt, *args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Empty()  # our lookup ran before the other insert committed
        return await real_execute(stmt, *args, **kwargs)

    db_session.execute = racing_execute
    try:
        row = await ad_sync.get_sync_state(db_session, doctor.id, "META", create=True)
    finally:
        db_session.execute = real_execute
    await db_session.commit()
    assert row.platform == "META"
    count = await db_session.scalar(
        sa_select(func.count()).select_from(AdPlatformSync).where(AdPlatformSync.doctor_id == doctor.id)
    )
    assert count == 1
