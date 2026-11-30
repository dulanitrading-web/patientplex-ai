"""Google Calendar OAuth callback must only accept our signed state token."""

from unittest.mock import AsyncMock

from app.api.v1.integrations import _create_oauth_state
from app.services.google_calendar import google_calendar_service


async def test_raw_doctor_id_state_is_rejected(client, two_clinics, monkeypatch):
    handle = AsyncMock(return_value={"connected": True})
    monkeypatch.setattr(google_calendar_service, "handle_callback", handle)

    victim = two_clinics["B"]["doctor_id"]
    resp = await client.get(
        "/api/v1/onboarding/google-calendar/callback",
        params={"code": "attacker-code", "state": victim},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    handle.assert_not_awaited()


async def test_state_for_other_provider_is_rejected(client, two_clinics, monkeypatch):
    handle = AsyncMock(return_value={"connected": True})
    monkeypatch.setattr(google_calendar_service, "handle_callback", handle)

    state = _create_oauth_state("google_ads", two_clinics["B"]["doctor_id"])
    resp = await client.get(
        "/api/v1/onboarding/google-calendar/callback",
        params={"code": "c", "state": state},
        follow_redirects=False,
    )
    assert resp.status_code == 400
    handle.assert_not_awaited()


async def test_signed_state_binds_to_its_clinic(client, two_clinics, monkeypatch):
    handle = AsyncMock(return_value={"connected": True})
    monkeypatch.setattr(google_calendar_service, "handle_callback", handle)

    a = two_clinics["A"]["doctor_id"]
    state = _create_oauth_state("google_calendar", a)
    resp = await client.get(
        "/api/v1/onboarding/google-calendar/callback",
        params={"code": "c", "state": state},
        follow_redirects=False,
    )
    assert resp.status_code in (302, 307)
    assert handle.await_args.kwargs["doctor_id"] == a
