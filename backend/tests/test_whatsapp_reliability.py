"""WhatsApp reliability regression tests.

All Meta responses are simulated with httpx.MockTransport. Phone numbers are
synthetic. Covers: failure categorisation, the read-only connection check,
delivery tracking from status webhooks, duplicate-send protection, inbound
clinic routing, reminder timing in clinic time, and truthful Settings status.
"""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.models.message_delivery import MessageDelivery
from app.services import whatsapp as wa
from app.services.whatsapp import DeliveryContext, WhatsAppService, classify_meta_error

PHONE_ID = "111222333"
WABA_ID = "999888777"
TOKEN = "synthetic-token-value-xyz"
BUSINESS_NUMBER = "+91 99999 99999"
_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest.fixture
def meta_config(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", TOKEN)
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", PHONE_ID)
    monkeypatch.setattr(settings, "WHATSAPP_BUSINESS_ACCOUNT_ID", "")
    monkeypatch.setattr(settings, "META_APP_ID", "app-id")
    monkeypatch.setattr(settings, "META_APP_SECRET", "app-secret")
    monkeypatch.setattr(settings, "WHATSAPP_REMINDER_TEMPLATE", "")
    monkeypatch.setattr(settings, "WHATSAPP_CONFIRMATION_TEMPLATE", "")


def install_meta(monkeypatch, handler):
    """Route the WhatsApp service's HTTP calls to ``handler``."""
    calls: list[httpx.Request] = []
    real = _REAL_ASYNC_CLIENT

    def factory(*args, **kwargs):
        def wrapped(request):
            calls.append(request)
            return handler(request)
        kwargs["transport"] = httpx.MockTransport(wrapped)
        return real(*args, **kwargs)

    monkeypatch.setattr(wa.httpx, "AsyncClient", factory)
    return calls


def healthy_meta(*, token_valid=True, scopes=("whatsapp_business_messaging", "whatsapp_business_management"),
                 subscribed=True, display="+91 99999 99999", platform="CLOUD_API", phone_error=None,
                 send_response=None):
    def handler(request: httpx.Request):
        path = request.url.path
        if path.endswith("/debug_token"):
            data = {"is_valid": token_valid, "type": "SYSTEM_USER", "expires_at": 0, "scopes": list(scopes),
                    "granular_scopes": [{"scope": "whatsapp_business_management", "target_ids": [WABA_ID]}]}
            if not token_valid:
                data["error"] = {"code": 190, "subcode": 463, "message": "Session has expired"}
            return httpx.Response(200, json={"data": data})
        if path.endswith(f"/{WABA_ID}/subscribed_apps"):
            return httpx.Response(200, json={"data": [{"whatsapp_business_api_data": {"id": "app"}}] if subscribed else []})
        if path.endswith(f"/{PHONE_ID}/messages"):
            status, body = send_response or (200, {"messages": [{"id": f"wamid.{uuid.uuid4().hex}"}]})
            return httpx.Response(status, json=body)
        if path.endswith(f"/{PHONE_ID}"):
            if phone_error:
                return httpx.Response(phone_error[0], json={"error": phone_error[1]})
            return httpx.Response(200, json={
                "display_phone_number": display, "verified_name": "Synthetic Dental",
                "platform_type": platform, "status": "CONNECTED", "name_status": "APPROVED",
                "quality_rating": "GREEN", "id": PHONE_ID,
            })
        return httpx.Response(404, json={"error": {"code": 100}})
    return handler


async def make_doctor(db, whatsapp_number="+919999999999", **extra) -> Doctor:
    doctor = Doctor(
        id=uuid.uuid4(), email=f"wa-{uuid.uuid4().hex[:6]}@example.test", full_name="Synthetic Doc",
        phone="+910000000001", password_hash="x", whatsapp_number=whatsapp_number,
        clinic_name="Synthetic Clinic", services=["Cleaning"], **extra,
    )
    db.add(doctor)
    await db.flush()
    return doctor


async def make_appointment(db, doctor, appt_date, appt_time, **extra) -> Appointment:
    appt = Appointment(
        id=uuid.uuid4(), doctor_id=doctor.id, patient_name="Synthetic Patient",
        patient_phone="919000000123", treatment="Cleaning",
        appointment_date=appt_date, appointment_time=appt_time,
        status=AppointmentStatus.CONFIRMED, **extra,
    )
    db.add(appt)
    await db.flush()
    return appt


# --------------------------------------------------------------- categories

@pytest.mark.parametrize("http_status,error,category", [
    (401, {"code": 190, "error_subcode": 463}, "token_expired"),
    (401, {"code": 190}, "token_invalid"),
    (403, {"code": 10}, "permission_denied"),
    (403, {"code": 200}, "permission_denied"),
    (400, {"code": 100, "error_subcode": 33}, "phone_number_not_found"),
    (400, {"code": 131030}, "recipient_not_allowed"),
    (400, {"code": 131047}, "outside_service_window"),
    (400, {"code": 132001}, "template_error"),
    (400, {"code": 131031}, "account_restricted"),
    (400, {"code": 131042}, "payment_required"),
    (400, {"code": 133010}, "number_not_registered"),
    (429, {"code": 130429}, "rate_limited"),
    (500, {}, "provider_unavailable"),
])
def test_meta_errors_map_to_specific_recovery(http_status, error, category):
    info = classify_meta_error(http_status, error)
    assert info["category"] == category
    assert info["action"]
    assert info["retryable"] is (category == "rate_limited")


# ------------------------------------------------------ connection check

@pytest.mark.asyncio
async def test_check_reports_missing_configuration(monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")
    monkeypatch.setattr(settings, "WHATSAPP_PHONE_NUMBER_ID", "")
    result = await WhatsAppService().check_connection()
    assert result["ok"] is False and result["category"] == "not_configured"
    assert "WHATSAPP_API_TOKEN" in result["checks"][0]["detail"]


@pytest.mark.asyncio
async def test_check_detects_expired_token_without_sending(monkeypatch, meta_config):
    calls = install_meta(monkeypatch, healthy_meta(token_valid=False))
    result = await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    assert result["ok"] is False and result["category"] == "token_expired"
    assert all(r.method == "GET" for r in calls), "connection check must be read-only"


@pytest.mark.asyncio
async def test_check_detects_missing_scope(monkeypatch, meta_config):
    install_meta(monkeypatch, healthy_meta(scopes=("whatsapp_business_messaging",)))
    result = await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    assert result["category"] == "permission_denied"


@pytest.mark.asyncio
async def test_check_detects_wrong_phone_number_id(monkeypatch, meta_config):
    install_meta(monkeypatch, healthy_meta(phone_error=(400, {"code": 100, "error_subcode": 33})))
    result = await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    assert result["category"] == "phone_number_not_found"
    assert "WHATSAPP_PHONE_NUMBER_ID" in result["action"]


@pytest.mark.asyncio
async def test_check_detects_unregistered_number(monkeypatch, meta_config):
    install_meta(monkeypatch, healthy_meta(platform="NOT_APPLICABLE"))
    result = await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    assert result["category"] == "number_not_registered"


@pytest.mark.asyncio
async def test_check_detects_inbound_routing_mismatch(monkeypatch, meta_config):
    install_meta(monkeypatch, healthy_meta(display="+1 555-183-2868"))
    result = await WhatsAppService().check_connection(expected_number="+919999999999")
    assert result["ok"] is False and result["category"] == "routing_mismatch"


@pytest.mark.asyncio
async def test_check_passes_and_warns_when_webhook_not_subscribed(monkeypatch, meta_config):
    install_meta(monkeypatch, healthy_meta(subscribed=False))
    result = await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    assert result["ok"] is True
    assert "webhook_not_subscribed" in result["warnings"]


@pytest.mark.asyncio
async def test_check_uses_token_header_not_query_for_graph_calls(monkeypatch, meta_config):
    calls = install_meta(monkeypatch, healthy_meta())
    await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    phone_calls = [c for c in calls if c.url.path.endswith(f"/{PHONE_ID}")]
    assert phone_calls and TOKEN not in str(phone_calls[0].url)


# --------------------------------------------------- verify endpoint/badge

@pytest.mark.asyncio
async def test_verify_endpoint_sets_and_clears_verified_flag(client, onboarded_doctor, monkeypatch, meta_config):
    calls = install_meta(monkeypatch, healthy_meta())
    resp = await client.post("/api/v1/integrations/whatsapp/verify", headers=onboarded_doctor)
    assert resp.status_code == 200 and resp.json()["status"] == "verified"
    assert not any(c.method == "POST" for c in calls), "verification must not send a message"
    status = (await client.get("/api/v1/auth/integrations", headers=onboarded_doctor)).json()["whatsapp"]
    assert status["status"] == "connected"

    # Token later expires: the next check must turn the badge off.
    install_meta(monkeypatch, healthy_meta(token_valid=False))
    resp = await client.post("/api/v1/integrations/whatsapp/verify", headers=onboarded_doctor)
    assert resp.json()["status"] == "error" and resp.json()["category"] == "token_expired"
    status = (await client.get("/api/v1/auth/integrations", headers=onboarded_doctor)).json()["whatsapp"]
    assert status["status"] == "pending"


@pytest.mark.asyncio
async def test_badge_not_connected_when_server_credentials_missing(client, onboarded_doctor, db_session, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")
    doctor = (await db_session.execute(select(Doctor))).scalars().first()
    doctor.whatsapp_verified = True  # stale flag from an earlier deploy
    await db_session.commit()
    status = (await client.get("/api/v1/auth/integrations", headers=onboarded_doctor)).json()["whatsapp"]
    assert status["status"] == "not_connected"
    assert "WHATSAPP_API_TOKEN" in status["detail"]


# -------------------------------------------------- delivery tracking

@pytest.mark.asyncio
async def test_rejected_send_is_recorded_with_category(db_session, monkeypatch, meta_config):
    install_meta(monkeypatch, healthy_meta(send_response=(401, {"error": {"code": 190, "error_subcode": 463}})))
    doctor = await make_doctor(db_session)
    appt = await make_appointment(db_session, doctor, date.today(), time(10, 0))
    result = await WhatsAppService().send_message(
        "919000000123", "synthetic", delivery=DeliveryContext(
            db=db_session, doctor_id=doctor.id, purpose="confirmation", appointment_id=appt.id),
    )
    assert result["category"] == "token_expired"
    row = await db_session.scalar(select(MessageDelivery))
    assert (row.status, row.error_category, row.recipient_last4) == ("rejected", "token_expired", "0123")


@pytest.mark.asyncio
async def test_duplicate_confirmation_is_not_resent(db_session, monkeypatch, meta_config):
    calls = install_meta(monkeypatch, healthy_meta())
    doctor = await make_doctor(db_session)
    appt = await make_appointment(db_session, doctor, date.today(), time(10, 0))
    service = WhatsAppService()
    for _ in range(2):
        await service.send_message("919000000123", "synthetic", delivery=DeliveryContext(
            db=db_session, doctor_id=doctor.id, purpose="confirmation", appointment_id=appt.id, dedupe=True))
    assert len([c for c in calls if c.method == "POST"]) == 1


def _signed(body: dict, secret: str) -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"X-Hub-Signature-256": f"sha256={sig}", "Content-Type": "application/json"}


def _status_payload(wamid: str, status: str, errors=None) -> dict:
    item = {"id": wamid, "status": status, "recipient_id": "919000000123", "timestamp": "1"}
    if errors:
        item["errors"] = errors
    return {"entry": [{"changes": [{"value": {"statuses": [item]}}]}]}


@pytest.mark.asyncio
async def test_status_webhook_updates_delivery_and_ignores_regressions(db_session):
    from app.services.whatsapp_delivery import apply_statuses, extract_statuses

    doctor = await make_doctor(db_session)
    row = MessageDelivery(doctor_id=doctor.id, purpose="reminder_24h", provider_message_id="wamid.A", status="accepted")
    db_session.add(row)
    await db_session.commit()

    await apply_statuses(db_session, extract_statuses(_status_payload("wamid.A", "delivered")))
    await apply_statuses(db_session, extract_statuses(_status_payload("wamid.A", "sent")))  # late, out of order
    await db_session.refresh(row)
    assert row.status == "delivered"

    row2 = MessageDelivery(doctor_id=doctor.id, purpose="reminder_24h", provider_message_id="wamid.B", status="sent")
    db_session.add(row2)
    await db_session.commit()
    await apply_statuses(db_session, extract_statuses(_status_payload(
        "wamid.B", "failed", [{"code": 131047, "title": "Re-engagement message"}])))
    await db_session.refresh(row2)
    assert (row2.status, row2.error_category, row2.error_code) == ("failed", "outside_service_window", 131047)


@pytest.mark.asyncio
async def test_legacy_status_webhook_requires_signature(client, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_SECRET", "synthetic-secret")
    raw, headers = _signed(_status_payload("wamid.X", "delivered"), "wrong-secret")
    resp = await client.post("/api/v1/webhooks/whatsapp/status", content=raw, headers=headers)
    assert resp.status_code == 403
    raw, headers = _signed(_status_payload("wamid.X", "delivered"), "synthetic-secret")
    resp = await client.post("/api/v1/webhooks/whatsapp/status", content=raw, headers=headers)
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_deliveries_endpoint_lists_problems_for_own_clinic_only(client, onboarded_doctor, db_session):
    me = (await db_session.execute(select(Doctor))).scalars().first()
    other = await make_doctor(db_session, whatsapp_number="+918888888888")
    db_session.add_all([
        MessageDelivery(doctor_id=me.id, purpose="reminder_24h", status="failed", error_category="outside_service_window"),
        MessageDelivery(doctor_id=me.id, purpose="confirmation", status="delivered", provider_message_id="wamid.ok"),
        MessageDelivery(doctor_id=other.id, purpose="confirmation", status="failed"),
    ])
    await db_session.commit()
    data = (await client.get("/api/v1/whatsapp/deliveries?problems_only=true", headers=onboarded_doctor)).json()
    assert data["count"] == 1
    assert data["deliveries"][0]["error_category"] == "outside_service_window"


# ---------------------------------------------------- inbound routing

@pytest.mark.asyncio
async def test_inbound_routing_exact_and_ambiguous(db_session):
    from app.api.v1.whatsapp import _find_doctor_by_whatsapp

    a = await make_doctor(db_session, whatsapp_number="+91 99999 11111")
    meta = {"metadata": {"phone_number_id": PHONE_ID, "display_phone_number": "919999911111"}}
    assert (await _find_doctor_by_whatsapp(db_session, meta)).id == a.id

    await make_doctor(db_session, whatsapp_number="9999911111")
    assert await _find_doctor_by_whatsapp(db_session, meta) is None  # ambiguous: never guess a clinic

    meta_other = {"metadata": {"phone_number_id": PHONE_ID, "display_phone_number": "15551832868"}}
    assert await _find_doctor_by_whatsapp(db_session, meta_other) is None


# ------------------------------------------------------------ reminders

@pytest.mark.asyncio
async def test_two_hour_reminder_uses_clinic_time_and_honours_rejection(db_session, monkeypatch, meta_config):
    from app.services.reminder_service import ReminderService

    monkeypatch.setattr(settings, "CLINIC_TIMEZONE", "Asia/Kolkata")
    install_meta(monkeypatch, healthy_meta(send_response=(401, {"error": {"code": 190}})))
    ist = ZoneInfo("Asia/Kolkata")
    in_two_hours = (datetime.now(ist) + timedelta(hours=2)).replace(second=0, microsecond=0)
    doctor = await make_doctor(db_session)
    appt = await make_appointment(db_session, doctor, in_two_hours.date(), in_two_hours.time(),
                                  reminder_24h_sent=True)
    await db_session.commit()

    summary = await ReminderService().check_and_send_reminders(db_session)
    await db_session.refresh(appt)
    # Found in the 2h window using IST wall-clock time...
    assert appt.reminder_2h_sent is True
    # ...but Meta rejected it, so the appointment is NOT marked reminded.
    assert appt.status == AppointmentStatus.CONFIRMED
    assert summary["2h_sent"] == 0 and summary["errors"] == 1
    row = await db_session.scalar(select(MessageDelivery).where(MessageDelivery.appointment_id == appt.id))
    assert row.status == "rejected" and row.error_category == "token_invalid"


@pytest.mark.asyncio
async def test_reminder_sends_template_when_configured(db_session, monkeypatch, meta_config):
    from app.services.reminder_service import ReminderService

    monkeypatch.setattr(settings, "WHATSAPP_REMINDER_TEMPLATE", "appointment_reminder")
    calls = install_meta(monkeypatch, healthy_meta())
    ist = ZoneInfo("Asia/Kolkata")
    in_24h = (datetime.now(ist) + timedelta(hours=24)).replace(second=0, microsecond=0)
    doctor = await make_doctor(db_session)
    appt = await make_appointment(db_session, doctor, in_24h.date(), in_24h.time())
    await db_session.commit()

    await ReminderService().check_and_send_reminders(db_session)
    await ReminderService().check_and_send_reminders(db_session)  # second run must not resend
    posts = [c for c in calls if c.method == "POST"]
    assert len(posts) == 1
    body = json.loads(posts[0].content)
    assert body["type"] == "template" and body["template"]["name"] == "appointment_reminder"
    await db_session.refresh(appt)
    assert appt.status == AppointmentStatus.REMINDED


# ----------------------------------------------------------------- logs

@pytest.mark.asyncio
async def test_failure_logs_contain_no_token_or_phone(db_session, monkeypatch, meta_config, caplog):
    install_meta(monkeypatch, healthy_meta(send_response=(400, {"error": {"code": 131030}})))
    with caplog.at_level(logging.DEBUG):
        await WhatsAppService().send_message("919000000123", "private synthetic body")
    text = caplog.text
    assert TOKEN not in text and "919000000123" not in text and "private synthetic body" not in text


# ------------------------------------------------- webhook verification

@pytest.mark.asyncio
async def test_webhook_verification_echoes_challenge_and_rejects_empty_token(client, monkeypatch):
    monkeypatch.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "")
    resp = await client.get("/api/v1/whatsapp/webhook", params={
        "hub.mode": "subscribe", "hub.verify_token": "", "hub.challenge": "123"})
    assert resp.status_code == 403

    monkeypatch.setattr(settings, "WHATSAPP_VERIFY_TOKEN", "synthetic-verify")
    resp = await client.get("/api/v1/whatsapp/webhook", params={
        "hub.mode": "subscribe", "hub.verify_token": "synthetic-verify", "hub.challenge": "abc123"})
    assert resp.status_code == 200 and resp.text == "abc123"

    resp = await client.get("/api/v1/whatsapp/webhook", params={
        "hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "abc123"})
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_unsigned_webhook_rejected_outside_development(client, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_SECRET", "")
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    resp = await client.post("/api/v1/whatsapp/webhook", json={"entry": []})
    assert resp.status_code == 503


@pytest.mark.asyncio
async def test_webhook_accepts_whatsapp_app_secret_separate_from_ads_app(client, monkeypatch):
    monkeypatch.setattr(settings, "META_APP_SECRET", "ads-app-secret")
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "whatsapp-app-secret")
    for secret, expected in (("whatsapp-app-secret", 200), ("ads-app-secret", 200), ("other", 403)):
        raw, headers = _signed({"entry": []}, secret)
        resp = await client.post("/api/v1/whatsapp/webhook", content=raw, headers=headers)
        assert resp.status_code == expected, secret


@pytest.mark.asyncio
async def test_token_introspection_uses_whatsapp_app(monkeypatch, meta_config):
    monkeypatch.setattr(settings, "WHATSAPP_APP_ID", "wa-app")
    monkeypatch.setattr(settings, "WHATSAPP_APP_SECRET", "wa-secret")
    calls = install_meta(monkeypatch, healthy_meta())
    await WhatsAppService().check_connection(expected_number=BUSINESS_NUMBER)
    dbg = [c for c in calls if c.url.path.endswith("/debug_token")]
    assert dbg and dbg[0].url.params["access_token"] == "wa-app|wa-secret"


@pytest.mark.parametrize("raw,expected", [
    ("9876543210", "+919876543210"),
    ("+91 98765 43210", "+919876543210"),
    ("+1 555-183-2868", "+15551832868"),
    ("0015551832868", "+15551832868"),
])
def test_whatsapp_business_number_accepts_international(raw, expected):
    from app.schemas.doctor import ProfileUpdate
    assert ProfileUpdate(whatsapp_number=raw).whatsapp_number == expected


@pytest.mark.parametrize("raw", ["12345", "+0123456789", "abcdefghij"])
def test_whatsapp_business_number_rejects_invalid(raw):
    from pydantic import ValidationError
    from app.schemas.doctor import ProfileUpdate
    with pytest.raises(ValidationError):
        ProfileUpdate(whatsapp_number=raw)


@pytest.mark.asyncio
async def test_settings_can_change_whatsapp_number_and_resets_verification(client, onboarded_doctor, db_session):
    doctor = (await db_session.execute(select(Doctor))).scalars().first()
    doctor.whatsapp_verified = True
    await db_session.commit()
    resp = await client.put("/api/v1/auth/profile", headers=onboarded_doctor, json={"whatsapp_number": "+1 555 183 2868"})
    assert resp.status_code == 200, resp.text
    await db_session.refresh(doctor)
    assert doctor.whatsapp_number == "+15551832868"
    assert doctor.whatsapp_verified is False
