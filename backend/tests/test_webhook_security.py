"""Inbound webhook authentication: every webhook must fail closed."""

import hashlib
import hmac
import json
import uuid

import pytest

from app.api.v1.calls import _mask_phone
from app.core.config import settings
from app.models.campaign import AdPlatform, Campaign, CampaignStatus


# --- Google Ads ---------------------------------------------------------------

async def test_google_ads_webhook_unconfigured_is_503(client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_ADS_WEBHOOK_SECRET", "")
    resp = await client.post("/api/v1/webhooks/google-ads", json={"event_type": "X"},
                             headers={"x-webhook-secret": settings.SECRET_KEY})
    assert resp.status_code == 503


async def test_google_ads_webhook_rejects_jwt_key_and_query_secret(client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_ADS_WEBHOOK_SECRET", "synthetic-gads-secret")
    resp = await client.post("/api/v1/webhooks/google-ads", json={"event_type": "X"},
                             headers={"x-webhook-secret": settings.SECRET_KEY})
    assert resp.status_code == 401
    resp = await client.post("/api/v1/webhooks/google-ads?secret=synthetic-gads-secret", json={"event_type": "X"})
    assert resp.status_code == 401
    resp = await client.post("/api/v1/webhooks/google-ads", json={"event_type": "X"},
                             headers={"x-webhook-secret": "synthetic-gads-secret"})
    assert resp.status_code == 200


# --- Meta Marketing -----------------------------------------------------------

def _meta_sig(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


async def test_meta_webhook_unsigned_cannot_change_campaign(client, two_clinics, db_session, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_SECRET", "synthetic-meta-secret")
    campaign = Campaign(doctor_id=uuid.UUID(two_clinics["B"]["doctor_id"]), platform=AdPlatform.META,
                        name="B Meta", status=CampaignStatus.ACTIVE, platform_campaign_id="meta-123")
    db_session.add(campaign)
    await db_session.commit()
    body = json.dumps({"entry": [{"changes": [{"field": "campaign_status",
                                               "value": {"campaign_id": "meta-123", "effective_status": "PAUSED"}}]}]}).encode()

    resp = await client.post("/api/v1/webhooks/meta", content=body, headers={"Content-Type": "application/json"})
    assert resp.status_code == 403
    resp = await client.post("/api/v1/webhooks/meta", content=body,
                             headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=bad"})
    assert resp.status_code == 403
    await db_session.refresh(campaign)
    assert campaign.status == CampaignStatus.ACTIVE

    resp = await client.post("/api/v1/webhooks/meta", content=body, headers={
        "Content-Type": "application/json",
        "X-Hub-Signature-256": _meta_sig("synthetic-meta-secret", body),
    })
    assert resp.status_code == 200


async def test_meta_webhook_unconfigured_is_503(client, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_SECRET", "")
    resp = await client.post("/api/v1/webhooks/meta", json={"entry": []})
    assert resp.status_code == 503


async def test_meta_verify_rejects_empty_token(client, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "")
    resp = await client.get("/api/v1/webhooks/meta",
                            params={"hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "42"})
    assert resp.status_code == 403


# --- Razorpay (webhooks router) -----------------------------------------------

async def test_razorpay_webhook_router_fails_closed(client, monkeypatch):
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "synthetic-key-secret")
    resp = await client.post("/api/v1/webhooks/razorpay", json={"event": "payment.captured"})
    assert resp.status_code == 503

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "synthetic-webhook-secret")
    resp = await client.post("/api/v1/webhooks/razorpay", json={"event": "payment.captured"})
    assert resp.status_code == 401
    resp = await client.post("/api/v1/webhooks/razorpay", json={"event": "payment.captured"},
                             headers={"X-Razorpay-Signature": "bad"})
    assert resp.status_code == 400


# --- Voice providers ----------------------------------------------------------

@pytest.mark.parametrize("url", ["/api/v1/calls/incoming", "/api/v1/calls/status", "/api/v1/calls/status/recording"])
async def test_twilio_webhooks_fail_closed_outside_development(client, monkeypatch, url):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", "")
    resp = await client.post(url, data={"CallSid": "CA1", "RecordingUrl": "https://evil.example/x"})
    assert resp.status_code == 503


async def test_twilio_recording_callback_requires_signature(client, monkeypatch):
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", "synthetic-twilio-token")
    resp = await client.post("/api/v1/calls/status/recording",
                             data={"CallSid": "CA1", "RecordingUrl": "https://evil.example/x"})
    assert resp.status_code == 403


@pytest.mark.parametrize("url", ["/api/v1/calls/exotel/incoming", "/api/v1/calls/exotel/status"])
async def test_exotel_webhooks_verify_secret(client, monkeypatch, url):
    monkeypatch.setattr(settings, "CALL_PROVIDER", "exotel")
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(settings, "EXOTEL_WEBHOOK_SECRET", "")
    assert (await client.post(url, data={"CallSid": "x"})).status_code == 503

    monkeypatch.setattr(settings, "EXOTEL_WEBHOOK_SECRET", "synthetic-exotel-secret")
    assert (await client.post(url, data={"CallSid": "x"})).status_code == 401
    assert (await client.post(url + "?secret=wrong", data={"CallSid": "x"})).status_code == 401


def test_phone_numbers_are_masked_for_logs():
    assert _mask_phone("+91 98765 43210") == "***3210"
    assert _mask_phone("") == "-"
