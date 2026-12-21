"""Isolated regression tests for retired seeding, tenant counts and cron guards."""
import uuid

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.call_log import ConversionEvent
from app.models.campaign import Campaign
from app.models.conversation import Appointment, Conversation
from app.models.doctor import Doctor
from app.models.patient import Patient


async def test_retired_seed_is_read_only_and_counts_are_tenant_scoped(
    client, auth_headers, db_session
):
    first = await db_session.scalar(select(Doctor))
    email = f"seed-isolation-{uuid.uuid4().hex}@patientplex.ai"
    response = await client.post("/api/v1/auth/signup", json={
        "full_name": "Synthetic Clinic Two",
        "email": email,
        "phone": "+919000000001",
        "password": "OnlyForIsolatedTests123!",
    })
    assert response.status_code == 201
    other_headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    second = await db_session.scalar(select(Doctor).where(Doctor.email == email))
    db_session.add(Patient(doctor_id=first.id, name="Synthetic test fixture", phone="0000000000"))
    await db_session.commit()

    models = (Patient, Campaign, Conversation, Appointment, ConversionEvent)
    async def counts():
        return [await db_session.scalar(select(func.count()).select_from(model)) for model in models]
    before = await counts()

    assert (await client.post("/api/v1/seed/initialize")).status_code == 401
    for headers, expected in ((auth_headers, 1), (other_headers, 0)):
        for _ in range(2):
            result = await client.post("/api/v1/seed/initialize", headers=headers)
            assert result.status_code == 410
        status = await client.get("/api/v1/seed/status", headers=headers)
        assert status.status_code == 200
        assert status.json()["patients"] == expected
        assert status.json()["provenance"] == "unverified"
        assert status.json()["synthetic_initialization_enabled"] is False
        assert status.json()["campaigns"] == 0
        assert status.json()["appointments"] == 0
    assert await counts() == before
    assert first.id != second.id
    patient_id = await db_session.scalar(
        select(Patient.id).where(Patient.doctor_id == first.id)
    )
    assert patient_id is not None
    url = f"/api/v1/patients/{patient_id}"
    assert (await client.get(url, headers=auth_headers)).status_code == 200
    for suffix in ("", "/appointments/export"):
        denied = await client.get(url + suffix, headers=other_headers)
        missing = await client.get(
            f"/api/v1/patients/{uuid.uuid4()}{suffix}", headers=other_headers
        )
        assert denied.status_code == missing.status_code == 404
        assert denied.json() == missing.json()
        assert "Synthetic test fixture" not in denied.text



@pytest.mark.parametrize("endpoint", [
    "reminders", "slot-filler", "win-back", "review-requests",
    "doctor-digest", "campaign-sync", "lead-sync",
])
async def test_cron_rejects_missing_or_wrong_secret(client, monkeypatch, endpoint):
    url = f"/api/v1/cron/{endpoint}"
    monkeypatch.setattr(settings, "CRON_SECRET", "")
    assert (await client.post(url)).status_code == 503
    monkeypatch.setattr(settings, "CRON_SECRET", "synthetic-test-only-secret")
    assert (await client.post(url)).status_code == 403
    assert (await client.post(url, headers={"X-Cron-Key": "wrong"})).status_code == 403
    assert (await client.post(url, headers=[(b"X-Cron-Key", b"caf\xe9")])).status_code == 403


@pytest.mark.parametrize("endpoint", ["twilio", "telephony"])
async def test_diagnostics_rejects_query_keys_and_fails_closed(client, monkeypatch, endpoint):
    url = f"/api/v1/diagnostics/{endpoint}"
    monkeypatch.setattr(settings, "CRON_SECRET", "")
    assert (await client.get(url)).status_code == 503
    monkeypatch.setattr(settings, "SECRET_KEY", "synthetic-jwt-signing-key")
    monkeypatch.setattr(settings, "CRON_SECRET", "synthetic-cron-secret")
    assert (await client.get(url, params={"key": settings.SECRET_KEY})).status_code == 403
    assert (await client.get(url, params={"key": settings.CRON_SECRET})).status_code == 403
    assert (await client.get(url, headers={"X-Cron-Key": settings.SECRET_KEY})).status_code == 403

async def test_twilio_diagnostics_never_fetches_patient_history(client, monkeypatch):
    import httpx
    calls = []
    async def fake_get(self, url, **kwargs):
        calls.append(str(url))
        return httpx.Response(200, json={"incoming_phone_numbers": []})
    monkeypatch.setattr(settings, "CRON_SECRET", "test-only")
    monkeypatch.setattr(settings, "TWILIO_ACCOUNT_SID", "test-account")
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    response = await client.request("GET", "/api/v1/diagnostics/twilio",
                                    headers={"X-Cron-Key": "test-only"})
    assert response.status_code == 200
    assert len(calls) == 2
    assert all(url.endswith(("/test-account.json", "/IncomingPhoneNumbers.json")) for url in calls)
    assert not {"messages", "calls", "recent_messages", "recent_calls"}.intersection(response.json())


@pytest.mark.parametrize("path", ["seed/status", "patients/stats", "notifications"])
async def test_clinic_responses_not_stored(client, auth_headers, path):
    response = await client.get(f"/api/v1/{path}", headers=auth_headers)
    if path == "seed/status":
        assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]

def test_cron_rejects_blank_config_and_duplicate_keys(monkeypatch):
    from fastapi import HTTPException, Request
    from app.main import _verify_cron_secret

    def request(*keys):
        return Request({"type": "http", "headers": [(b"x-cron-key", key) for key in keys]})

    monkeypatch.setattr(settings, "CRON_SECRET", "   ")
    with pytest.raises(HTTPException) as error:
        _verify_cron_secret(request(b"   "))
    assert error.value.status_code == 503
    monkeypatch.setattr(settings, "CRON_SECRET", "fixture")
    for keys in [(b"fixture", b"wrong"), (b"wrong", b"fixture"), (b"fixture", b"fixture")]:
        with pytest.raises(HTTPException) as error:
            _verify_cron_secret(request(*keys))
        assert error.value.status_code == 403
    _verify_cron_secret(request(b"fixture"))


async def test_status_reads_one_consistent_snapshot():
    from unittest.mock import AsyncMock, Mock
    from types import SimpleNamespace
    from app.api.v1.seed import seed_status

    doctor = SimpleNamespace(id=uuid.uuid4(), full_name="Test", clinic_name="Test")
    result = Mock()
    result.one.return_value = (12, 3, 7)
    db = AsyncMock()
    db.execute.return_value = result
    data = await seed_status(db=db, doctor=doctor)
    db.execute.assert_awaited_once()
    statement = db.execute.await_args.args[0]
    assert list(statement.compile().params.values()) == [doctor.id] * 3
    assert (data["patients"], data["campaigns"], data["appointments"]) == (12, 3, 7)
    assert data["provenance"] == "unverified"


@pytest.mark.parametrize("term", ["%", "_", "!", "!_%", "a!_%"])
async def test_patient_search_literal_symbols(client, auth_headers, db_session, term):
    doctor = await db_session.scalar(select(Doctor))
    for i, name in enumerate(("A!_%", "Axyz")):
        db_session.add(Patient(doctor_id=doctor.id, name=name, phone=f"900000000{i}"))
    await db_session.commit()
    response = await client.get("/api/v1/patients/", headers=auth_headers, params={"search": term})
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == data["count"] == 1
    assert data["patients"][0]["name"] == "A!_%"


async def test_volume_never_verifies_patient_origin(client, auth_headers, db_session):
    owner = await db_session.scalar(select(Doctor))
    for index in range(11):
        if index:
            db_session.add(Patient(doctor_id=owner.id, name="Isolated fixture",
                                   phone=f"00000000{index:02d}"))
            await db_session.commit()
        if index in (0, 9, 10):
            response = await client.get("/api/v1/seed/status", headers=auth_headers)
            assert response.status_code == 200
            data = response.json()
            assert data["patients"] == index
            assert data["provenance"] == "unverified"
            assert data["synthetic_initialization_enabled"] is False


async def test_testing_lifespan_never_starts_scheduler(monkeypatch):
    from app import main

    monkeypatch.setattr(main, "_testing", True)
    monkeypatch.setattr(main, "_scheduler", None)
    async with main.lifespan(main.app):
        assert main._scheduler is None
    assert main._scheduler is None


async def test_disabled_ad_sync_stops_before_database(client, monkeypatch):
    from app.db import session

    def forbidden(*args, **kwargs):
        pytest.fail("Disabled campaign sync opened a database session")

    monkeypatch.setattr(session, "async_session_factory", forbidden)
    monkeypatch.setattr(settings, "ADS_ENABLED", False)
    monkeypatch.setattr(settings, "CRON_SECRET", "isolated-ad-test")
    url = "/api/v1/cron/campaign-sync"
    assert (await client.post(url)).status_code == 403
    response = await client.post(url, headers={"X-Cron-Key": "isolated-ad-test"})
    assert response.status_code == 503
    assert response.json()["detail"] == "Ad synchronization disabled"
