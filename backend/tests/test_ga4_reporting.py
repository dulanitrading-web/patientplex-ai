"""GA4 Data API reporting: credentials, renewal and truthful status states.

All Google endpoints are mocked with httpx.MockTransport — no network.
"""

import base64
import json
import logging
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.core.config import settings
from app.services import ga4_credentials as creds_mod
from app.services.ga4_credentials import GA4_SCOPE, GOOGLE_TOKEN_URL, GA4CredentialProvider
from app.services.ga4_service import GA4_DATA_API_BASE, GA4Service

PROPERTY_ID = "123456789"
SA_EMAIL = "ga4-reader@test-project.iam.gserviceaccount.com"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
SA_INFO = {
    "type": "service_account",
    "project_id": "test-project",
    "private_key_id": "kid-1",
    "private_key": _PEM,
    "client_email": SA_EMAIL,
    "token_uri": GOOGLE_TOKEN_URL,
}
SA_JSON = json.dumps(SA_INFO)


# ─── Fixtures / helpers ───

class Clock:
    def __init__(self, t: float = 1_800_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(creds_mod, "now", c)
    return c


@pytest.fixture
def ga4_env(monkeypatch):
    """Reset all GA4 settings to empty; tests set what they need."""
    for name in (
        "GA4_PROPERTY_ID", "GA4_SERVICE_ACCOUNT_JSON", "GA4_OAUTH_REFRESH_TOKEN",
        "GA4_OAUTH_TOKEN", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET",
    ):
        monkeypatch.setattr(settings, name, "")

    def set_(**kw):
        for k, v in kw.items():
            monkeypatch.setattr(settings, k, v)
    return set_


class FakeGoogle:
    """Routes token + Data API requests to scripted responses and records calls."""

    def __init__(self):
        self.token_calls: list[dict] = []
        self.data_calls: list[httpx.Request] = []
        self.token_responses: list[httpx.Response] = []
        self.data_responses: list[httpx.Response] = []
        self._issued = 0

    def next_token(self, expires_in: int = 3600) -> httpx.Response:
        self._issued += 1
        return httpx.Response(
            200,
            json={"access_token": f"ya29.fake-token-{self._issued}", "expires_in": expires_in,
                  "token_type": "Bearer"},
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == GOOGLE_TOKEN_URL:
            self.token_calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
            if self.token_responses:
                return self.token_responses.pop(0)
            return self.next_token()
        if url.startswith(GA4_DATA_API_BASE):
            self.data_calls.append(request)
            if self.data_responses:
                return self.data_responses.pop(0)
            return httpx.Response(200, json=batch_response())
        raise AssertionError(f"unexpected request to {url}")

    def factory(self):
        return lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.handler))


def make_service(fake: FakeGoogle) -> GA4Service:
    creds = GA4CredentialProvider(client_factory=fake.factory())
    return GA4Service(credentials=creds, client_factory=fake.factory())


def _row(dims, mets):
    return {
        "dimensionValues": [{"value": d} for d in dims],
        "metricValues": [{"value": str(m)} for m in mets],
    }


def batch_response(empty: bool = False) -> dict:
    if empty:
        # GA4 omits "rows" entirely when nothing matched.
        return {"reports": [
            {"metadata": {"currencyCode": "INR"}, "kind": "analyticsData#runReport"},
            {"kind": "analyticsData#runReport"},
            {"kind": "analyticsData#runReport"},
            {"kind": "analyticsData#runReport"},
        ]}
    return {"reports": [
        {"rows": [_row([], [120, 150, 9, 45000, 95.4, 0.42])], "rowCount": 1,
         "metadata": {"currencyCode": "INR"}},
        {"rows": [_row(["google"], [80, 6]), _row(["(direct)"], [40, 3])], "rowCount": 2},
        {"rows": [_row(["/"], [300]), _row(["/book"], [90])], "rowCount": 2},
        {"rows": [_row(["ad_click"], [50]), _row(["booking_confirmed"], [10]),
                  _row(["patient_attended"], [5])], "rowCount": 3},
    ]}


def google_error(code: int, status: str, message: str, reason: str | None = None) -> httpx.Response:
    err = {"code": code, "status": status, "message": message}
    if reason:
        err["details"] = [{
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": reason, "domain": "googleapis.com",
        }]
    return httpx.Response(code, json={"error": err})


# ─── Missing config ───

async def test_missing_everything_is_not_configured_and_names_vars(ga4_env):
    fake = FakeGoogle()
    result = await make_service(fake).get_report()
    assert result["status"] == "not_configured"
    assert result["missing"] == ["GA4_PROPERTY_ID", "GA4_SERVICE_ACCOUNT_JSON"]
    assert "metrics" not in result
    assert "GA4_PROPERTY_ID" in result["action"]
    assert fake.token_calls == [] and fake.data_calls == []


async def test_refresh_token_without_oauth_client_is_not_configured(ga4_env):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_OAUTH_REFRESH_TOKEN="1//refresh-secret")
    fake = FakeGoogle()
    result = await make_service(fake).get_realtime_report()
    assert result["status"] == "not_configured"
    assert result["missing"] == ["GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET"]
    assert fake.token_calls == []


async def test_credentials_without_property_id(ga4_env):
    ga4_env(GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    result = await make_service(FakeGoogle()).get_report()
    assert result["status"] == "not_configured"
    assert result["missing"] == ["GA4_PROPERTY_ID"]


# ─── Service account ───

async def test_service_account_mints_token_and_returns_real_report(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    result = await make_service(fake).get_report(date_range="7daysAgo")

    assert result["status"] == "ok"
    assert len(fake.token_calls) == 1
    form = fake.token_calls[0]
    assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    claims = jwt.decode(
        form["assertion"], _KEY.public_key(), algorithms=["RS256"],
        audience=GOOGLE_TOKEN_URL, options={"verify_exp": False, "verify_iat": False},
    )
    assert claims["iss"] == SA_EMAIL
    assert claims["scope"] == GA4_SCOPE
    assert jwt.get_unverified_header(form["assertion"])["kid"] == "kid-1"

    req = fake.data_calls[0]
    assert str(req.url) == f"{GA4_DATA_API_BASE}/properties/{PROPERTY_ID}:batchRunReports"
    assert req.headers["Authorization"] == "Bearer ya29.fake-token-1"
    body = json.loads(req.content)
    assert body["requests"][0]["dateRanges"] == [{"startDate": "7daysAgo", "endDate": "today"}]
    assert {"name": "keyEvents"} in body["requests"][0]["metrics"]

    assert result["has_data"] is True
    assert result["currency_code"] == "INR"
    assert result["metrics"] == {
        "active_users": 120, "sessions": 150, "conversions": 9, "total_revenue": 45000.0,
        "avg_session_duration": "1m 35s", "bounce_rate": "42.0%",
    }
    assert result["top_sources"][0] == {"source": "google", "users": 80, "conversions": 6}
    assert result["top_pages"][1] == {"page": "/book", "views": 90}
    assert result["conversion_funnel"] == {
        "ad_clicks": 50, "whatsapp_starts": 0, "bookings": 10, "attended": 5,
        "conversion_rate": "10.0%",
    }


async def test_base64_service_account_json_is_accepted(ga4_env, clock):
    encoded = base64.b64encode(SA_JSON.encode()).decode()
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=encoded)
    result = await make_service(FakeGoogle()).get_realtime_report()
    assert result["status"] == "ok"


async def test_malformed_service_account_json_is_credential_invalid(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON="{not json")
    fake = FakeGoogle()
    result = await make_service(fake).get_report()
    assert result["status"] == "credential_invalid"
    assert result["reason"] == "service_account_unparseable"
    assert fake.token_calls == []


async def test_cached_token_reused_until_near_expiry_then_renewed(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    svc = make_service(fake)

    assert (await svc.get_realtime_report())["status"] == "ok"
    clock.t += 1000  # well within the hour
    assert (await svc.get_realtime_report())["status"] == "ok"
    assert len(fake.token_calls) == 1
    assert fake.data_calls[1].headers["Authorization"] == "Bearer ya29.fake-token-1"

    clock.t += 2400  # 3400s elapsed: inside the renewal window before expiry
    assert (await svc.get_realtime_report())["status"] == "ok"
    assert len(fake.token_calls) == 2
    assert fake.data_calls[2].headers["Authorization"] == "Bearer ya29.fake-token-2"


async def test_401_on_cached_token_renews_once_and_retries(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    svc = make_service(fake)
    await svc.get_realtime_report()

    fake.data_responses = [
        google_error(401, "UNAUTHENTICATED", "Request had invalid authentication credentials."),
        httpx.Response(200, json={"rows": [_row([], [7])]}),
    ]
    result = await svc.get_realtime_report()
    assert result == {"status": "ok", "active_users": 7}
    assert len(fake.token_calls) == 2
    assert fake.data_calls[-1].headers["Authorization"] == "Bearer ya29.fake-token-2"


async def test_service_account_invalid_grant_is_credential_invalid(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.token_responses = [httpx.Response(400, json={
        "error": "invalid_grant", "error_description": "Invalid JWT Signature."})]
    result = await make_service(fake).get_report()
    assert result["status"] == "credential_invalid"
    assert result["reason"] == "invalid_grant"
    assert "GA4_SERVICE_ACCOUNT_JSON" in result["action"]
    assert fake.data_calls == []


# ─── OAuth refresh token ───

async def test_refresh_token_exchange_success(ga4_env, clock):
    ga4_env(
        GA4_PROPERTY_ID=PROPERTY_ID, GA4_OAUTH_REFRESH_TOKEN="1//refresh-secret",
        GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com", GOOGLE_CLIENT_SECRET="csecret",
    )
    fake = FakeGoogle()
    result = await make_service(fake).get_report()
    assert result["status"] == "ok"
    assert fake.token_calls == [{
        "grant_type": "refresh_token", "refresh_token": "1//refresh-secret",
        "client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret",
    }]
    assert fake.data_calls[0].headers["Authorization"] == "Bearer ya29.fake-token-1"


async def test_refresh_token_revoked_is_credential_expired(ga4_env, clock):
    ga4_env(
        GA4_PROPERTY_ID=PROPERTY_ID, GA4_OAUTH_REFRESH_TOKEN="1//refresh-secret",
        GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="csecret",
    )
    fake = FakeGoogle()
    fake.token_responses = [httpx.Response(400, json={
        "error": "invalid_grant", "error_description": "Token has been expired or revoked."})]
    result = await make_service(fake).get_report()
    assert result["status"] == "credential_expired"
    assert "metrics" not in result
    assert "GA4_OAUTH_REFRESH_TOKEN" in result["action"]


async def test_token_endpoint_5xx_is_provider_error(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.token_responses = [httpx.Response(503, text="unavailable")]
    result = await make_service(fake).get_report()
    assert result["status"] == "provider_error"
    assert result["reason"] == "token_endpoint_error"


# ─── Legacy access token ───

async def test_legacy_access_token_expired_reports_credential_expired(ga4_env):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_OAUTH_TOKEN="ya29.pasted-legacy")
    fake = FakeGoogle()
    fake.data_responses = [google_error(401, "UNAUTHENTICATED", "Request had invalid authentication credentials.")]
    svc = make_service(fake)
    assert svc.status()["legacy_token_in_use"] is True
    result = await svc.get_report()
    assert result["status"] == "credential_expired"
    assert result["reason"] == "legacy_access_token_expired"
    assert "GA4_SERVICE_ACCOUNT_JSON" in result["action"]
    assert fake.token_calls == []  # cannot be renewed; no exchange attempted
    assert len(fake.data_calls) == 1  # and no pointless retry


async def test_service_account_takes_priority_over_legacy_token(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON,
            GA4_OAUTH_TOKEN="ya29.pasted-legacy")
    fake = FakeGoogle()
    await make_service(fake).get_realtime_report()
    assert fake.data_calls[0].headers["Authorization"] == "Bearer ya29.fake-token-1"


# ─── Data API errors ───

async def test_permission_denied_no_property_access(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.data_responses = [google_error(
        403, "PERMISSION_DENIED", "User does not have sufficient permissions for this property.")]
    result = await make_service(fake).get_report()
    assert result["status"] == "permission_denied"
    assert result["reason"] == "no_property_access"
    assert "Property access management" in result["action"]
    assert "metrics" not in result


async def test_permission_denied_api_disabled(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.data_responses = [google_error(
        403, "PERMISSION_DENIED",
        "Google Analytics Data API has not been used in project 1234 before or it is disabled.",
        reason="SERVICE_DISABLED")]
    result = await make_service(fake).get_report()
    assert result["status"] == "permission_denied"
    assert result["reason"] == "api_disabled"
    assert "Google Analytics Data API" in result["action"]


async def test_insufficient_scope_is_credential_invalid(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.data_responses = [google_error(
        403, "PERMISSION_DENIED", "Request had insufficient authentication scopes.",
        reason="ACCESS_TOKEN_SCOPE_INSUFFICIENT")]
    result = await make_service(fake).get_report()
    assert result["status"] == "credential_invalid"
    assert result["reason"] == "insufficient_scope"


async def test_provider_5xx_is_provider_error_not_zeros(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.data_responses = [google_error(503, "UNAVAILABLE", "The service is currently unavailable.")]
    result = await make_service(fake).get_report()
    assert result["status"] == "provider_error"
    assert "metrics" not in result and "top_sources" not in result


async def test_network_error_is_provider_error(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()

    def boom(request):
        if str(request.url) == GOOGLE_TOKEN_URL:
            return fake.next_token()
        raise httpx.ConnectError("down", request=request)

    factory = lambda: httpx.AsyncClient(transport=httpx.MockTransport(boom))  # noqa: E731
    svc = GA4Service(credentials=GA4CredentialProvider(client_factory=factory), client_factory=factory)
    result = await svc.get_realtime_report()
    assert result["status"] == "provider_error"
    assert result["reason"] == "network_error"


async def test_date_range_reaches_every_ga4_request(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    svc = make_service(fake)
    r7 = await svc.get_report(date_range="7daysAgo")
    r90 = await svc.get_report(date_range="90daysAgo")
    assert (r7["period"], r90["period"]) == ("7daysAgo", "90daysAgo")
    for call, start in zip(fake.data_calls, ("7daysAgo", "90daysAgo")):
        for sub in json.loads(call.content)["requests"]:
            assert sub["dateRanges"] == [{"startDate": start, "endDate": "today"}]


# ─── Real empty data ───

async def test_empty_data_is_ok_with_real_zeros(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.data_responses = [httpx.Response(200, json=batch_response(empty=True))]
    result = await make_service(fake).get_report()
    assert result["status"] == "ok"
    assert result["has_data"] is False
    assert result["metrics"]["active_users"] == 0
    assert result["metrics"]["sessions"] == 0
    assert result["top_sources"] == [] and result["top_pages"] == []
    assert result["conversion_funnel"]["ad_clicks"] == 0
    assert result["conversion_funnel"]["conversion_rate"] is None


async def test_realtime_with_no_rows_is_zero_active_users(ga4_env, clock):
    ga4_env(GA4_PROPERTY_ID=PROPERTY_ID, GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake = FakeGoogle()
    fake.data_responses = [httpx.Response(200, json={"kind": "analyticsData#runRealtimeReport"})]
    assert await make_service(fake).get_realtime_report() == {"status": "ok", "active_users": 0}


# ─── Secrets never logged or returned ───

async def test_tokens_and_keys_never_logged_or_returned(ga4_env, clock, caplog):
    caplog.set_level(logging.DEBUG)
    ga4_env(
        GA4_PROPERTY_ID=PROPERTY_ID, GA4_OAUTH_REFRESH_TOKEN="1//refresh-secret",
        GOOGLE_CLIENT_ID="cid", GOOGLE_CLIENT_SECRET="csecret",
    )
    fake = FakeGoogle()
    fake.data_responses = [google_error(403, "PERMISSION_DENIED", "denied")]
    svc = make_service(fake)
    result = await svc.get_report()
    blob = caplog.text + json.dumps(result) + json.dumps(svc.status())
    for secret in ("ya29.fake-token-1", "1//refresh-secret", "csecret"):
        assert secret not in blob

    ga4_env(GA4_SERVICE_ACCOUNT_JSON=SA_JSON)
    fake.token_responses = [httpx.Response(400, json={"error": "invalid_grant"})]
    result = await svc.get_report()
    blob = caplog.text + json.dumps(result)
    assert "PRIVATE KEY" not in blob


# ─── HTTP routes ───

async def test_report_route_not_configured_is_no_store(client, auth_headers, ga4_env):
    resp = await client.get("/api/v1/ga4/report", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "not_configured"
    assert resp.headers["cache-control"] == "no-store"

    status = await client.get("/api/v1/ga4/status", headers=auth_headers)
    assert status.json() == {
        "configured": False,
        "missing": ["GA4_PROPERTY_ID", "GA4_SERVICE_ACCOUNT_JSON"],
        "credential_source": None,
        "legacy_token_in_use": False,
    }


async def test_report_route_rejects_arbitrary_date_range(client, auth_headers, ga4_env):
    resp = await client.get("/api/v1/ga4/report?date_range=2020-01-01", headers=auth_headers)
    assert resp.status_code == 422


async def test_report_route_requires_auth(client):
    resp = await client.get("/api/v1/ga4/report")
    assert resp.status_code in (401, 403)
