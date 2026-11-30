"""Google Analytics 4 integration — track events and pull reporting data.

Uses the GA4 Measurement Protocol for server-side event tracking
and the GA4 Data API for pulling analytics reports.

Server-side tracking ensures:
- Ad click -> WhatsApp -> Booking -> Attended conversion chain is tracked
- Events fire even when patient doesn't visit the website (WhatsApp-only flow)
- Revenue attribution works end-to-end

NOTE: The Data API (batchRunReports, runRealtimeReport) requires an OAuth 2.0
access token — NOT the Measurement Protocol API secret. Tokens are minted and
renewed by app.services.ga4_credentials from GA4_SERVICE_ACCOUNT_JSON
(preferred) or GA4_OAUTH_REFRESH_TOKEN. Reporting results always carry a
truthful ``status``; failures are never presented as zero metrics.
"""

import logging
from datetime import datetime, timezone
from typing import Callable

import httpx

from app.core.config import settings
from app.services.ga4_credentials import (
    SOURCE_LEGACY_ACCESS_TOKEN,
    SOURCE_SERVICE_ACCOUNT,
    STATE_CREDENTIAL_EXPIRED,
    STATE_CREDENTIAL_INVALID,
    STATE_NOT_CONFIGURED,
    STATE_PERMISSION_DENIED,
    STATE_PROVIDER_ERROR,
    GA4CredentialProvider,
    GA4Error,
    ga4_credentials,
)

logger = logging.getLogger(__name__)

GA4_MEASUREMENT_URL = "https://www.google-analytics.com/mp/collect"
# Current Data API version per developers.google.com/analytics/devguides/reporting/data/v1
GA4_DATA_API_BASE = "https://analyticsdata.googleapis.com/v1beta"


class GA4Service:
    """Manages Google Analytics 4 event tracking and reporting for clinics."""

    def __init__(
        self,
        credentials: GA4CredentialProvider | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ):
        self.measurement_id = settings.GA4_MEASUREMENT_ID
        self.api_secret = settings.GA4_API_SECRET
        self.credentials = credentials or ga4_credentials
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=15))

    # ─── Server-Side Event Tracking (Measurement Protocol) ───

    async def track_event(
        self,
        client_id: str,
        event_name: str,
        params: dict | None = None,
        user_id: str | None = None,
    ) -> dict:
        """Send a server-side event to GA4 via Measurement Protocol.

        Events tracked:
        - ad_click: Patient clicked a Google/Meta ad
        - whatsapp_start: Patient started WhatsApp conversation
        - slot_checked: AI checked calendar availability
        - booking_confirmed: Appointment booked
        - reminder_sent: WhatsApp reminder sent
        - patient_attended: Patient showed up
        - revenue_recorded: Treatment revenue attributed

        Args:
            client_id: GA4 client ID (from cookie or generated)
            event_name: GA4 event name
            params: Event parameters (treatment, revenue, source, etc.)
            user_id: Optional doctor/patient identifier
        """
        if not self.measurement_id or not self.api_secret:
            logger.debug("GA4 not configured — event %s skipped", event_name)
            return {"tracked": False, "reason": "GA4 not configured"}

        payload = {
            "client_id": client_id,
            "events": [
                {
                    "name": event_name,
                    "params": {
                        **(params or {}),
                        "engagement_time_msec": "1",
                    },
                }
            ],
        }
        if user_id:
            payload["user_id"] = user_id

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    GA4_MEASUREMENT_URL,
                    params={
                        "measurement_id": self.measurement_id,
                        "api_secret": self.api_secret,
                    },
                    json=payload,
                    timeout=10,
                )
                # GA4 Measurement Protocol returns 204 on success
                if resp.status_code in (200, 204):
                    logger.info("GA4 event tracked: %s", event_name)
                    return {"tracked": True, "event": event_name}
                else:
                    logger.warning("GA4 event failed: %s %s", resp.status_code, resp.text)
                    return {"tracked": False, "status": resp.status_code}
        except Exception as exc:
            logger.error("GA4 tracking error: %s", exc)
            return {"tracked": False, "error": str(exc)}

    # ─── Conversion Events ───

    async def track_ad_click(self, client_id: str, doctor_id: str, source: str, keyword: str = "") -> dict:
        return await self.track_event(client_id, "ad_click", {
            "source": source, "keyword": keyword, "doctor_id": doctor_id,
        })

    async def track_whatsapp_start(self, client_id: str, doctor_id: str, patient_phone: str) -> dict:
        return await self.track_event(client_id, "whatsapp_conversation_start", {
            "doctor_id": doctor_id, "patient_phone_hash": hash(patient_phone) % 10**8,
        })

    async def track_booking(self, client_id: str, doctor_id: str, treatment: str, value: float = 0) -> dict:
        return await self.track_event(client_id, "booking_confirmed", {
            "doctor_id": doctor_id, "treatment": treatment, "value": value, "currency": "INR",
        })

    async def track_patient_attended(self, client_id: str, doctor_id: str, treatment: str, revenue: float = 0) -> dict:
        return await self.track_event(client_id, "patient_attended", {
            "doctor_id": doctor_id, "treatment": treatment, "value": revenue, "currency": "INR",
        })

    async def track_revenue(self, client_id: str, doctor_id: str, treatment: str, amount: float) -> dict:
        """Track actual treatment revenue — the final conversion event."""
        return await self.track_event(client_id, "purchase", {
            "doctor_id": doctor_id, "transaction_id": f"rev_{doctor_id}_{int(datetime.now(timezone.utc).timestamp())}",
            "value": amount, "currency": "INR", "items": [{"item_name": treatment}],
        })


    # ─── GA4 Data API (Reporting) ───
    #
    # Every reporting call returns a dict with a truthful ``status``:
    #   ok | not_configured | credential_invalid | credential_expired |
    #   permission_denied | provider_error
    # Metrics are only present when status == "ok". Failures are never
    # reported as zeros, and no fallback/demo numbers are produced.

    async def _data_api_post(self, path: str, body: dict) -> dict:
        """POST to the Data API with a renewable token. Raises GA4Error."""
        missing = self.credentials.missing_config()
        if missing:
            raise GA4Error(
                STATE_NOT_CONFIGURED,
                "GA4 reporting is not configured.",
                missing=missing,
            )
        property_id = settings.GA4_PROPERTY_ID.strip()
        if property_id.startswith("properties/"):
            property_id = property_id.split("/", 1)[1]
        url = f"{GA4_DATA_API_BASE}/properties/{property_id}:{path}"

        for attempt in range(2):
            token, source = await self.credentials.get_access_token()
            try:
                async with self._client_factory() as client:
                    resp = await client.post(
                        url, json=body, headers={"Authorization": f"Bearer {token}"},
                    )
            except httpx.HTTPError as exc:
                logger.warning("GA4 Data API %s network error: %s", path, type(exc).__name__)
                raise GA4Error(
                    STATE_PROVIDER_ERROR,
                    "Could not reach the Google Analytics Data API.",
                    reason="network_error",
                )

            if resp.status_code == 200:
                return resp.json()

            if resp.status_code == 401 and source != SOURCE_LEGACY_ACCESS_TOKEN and attempt == 0:
                # Cached token was revoked/expired early: renew once and retry.
                self.credentials.invalidate()
                continue
            raise _classify_data_api_error(resp, source, path)

        raise GA4Error(STATE_PROVIDER_ERROR, "GA4 request failed.", reason="retry_exhausted")

    async def get_report(self, date_range: str = "30daysAgo") -> dict:
        """Pull the dashboard report (totals, sources, pages, funnel)."""
        date_ranges = [{"startDate": date_range, "endDate": "today"}]
        body = {
            "requests": [
                {
                    "dateRanges": date_ranges,
                    "metrics": [{"name": m} for m in TOTAL_METRICS],
                },
                {
                    "dateRanges": date_ranges,
                    "dimensions": [{"name": "sessionSource"}],
                    "metrics": [{"name": "activeUsers"}, {"name": "keyEvents"}],
                    "orderBys": [{"metric": {"metricName": "activeUsers"}, "desc": True}],
                    "limit": 10,
                },
                {
                    "dateRanges": date_ranges,
                    "dimensions": [{"name": "pagePath"}],
                    "metrics": [{"name": "screenPageViews"}],
                    "orderBys": [{"metric": {"metricName": "screenPageViews"}, "desc": True}],
                    "limit": 10,
                },
                {
                    "dateRanges": date_ranges,
                    "dimensions": [{"name": "eventName"}],
                    "metrics": [{"name": "eventCount"}],
                    "dimensionFilter": {
                        "filter": {
                            "fieldName": "eventName",
                            "inListFilter": {"values": list(FUNNEL_EVENTS.values())},
                        }
                    },
                },
            ]
        }
        try:
            data = await self._data_api_post("batchRunReports", body)
            return {"status": "ok", "period": date_range, **_shape_report(data)}
        except GA4Error as err:
            return self._failure(err)
        except Exception as exc:  # unexpected shape etc. - still truthful
            logger.error("GA4 report parsing failed: %s", type(exc).__name__)
            return self._failure(GA4Error(
                STATE_PROVIDER_ERROR, "Unexpected response from Google Analytics.",
                reason="unexpected_response",
            ))

    async def get_realtime_report(self) -> dict:
        """Active users in the last 30 minutes (runRealtimeReport)."""
        try:
            data = await self._data_api_post(
                "runRealtimeReport", {"metrics": [{"name": "activeUsers"}]},
            )
            rows = data.get("rows") or []
            active = sum(_num(r["metricValues"][0]["value"]) for r in rows)
            return {"status": "ok", "active_users": int(active)}
        except GA4Error as err:
            return self._failure(err)
        except Exception as exc:
            logger.error("GA4 realtime parsing failed: %s", type(exc).__name__)
            return self._failure(GA4Error(
                STATE_PROVIDER_ERROR, "Unexpected response from Google Analytics.",
                reason="unexpected_response",
            ))

    def status(self) -> dict:
        """Configuration summary (names only, no values, no network call)."""
        missing = self.credentials.missing_config()
        source = self.credentials.source()
        return {
            "configured": not missing,
            "missing": missing,
            "credential_source": source,
            "legacy_token_in_use": source == SOURCE_LEGACY_ACCESS_TOKEN,
        }

    def _failure(self, err: GA4Error) -> dict:
        logger.info(
            "GA4 reporting unavailable: state=%s reason=%s http=%s missing=%s",
            err.state, err.reason, err.http_status, ",".join(err.missing),
        )
        source = self.credentials.source()
        return {
            "status": err.state,
            "message": err.message,
            "reason": err.reason,
            "missing": err.missing,
            "credential_source": source,
            "action": _recovery_action(err, source),
        }


# ─── Helpers ───

TOTAL_METRICS = [
    "activeUsers", "sessions", "keyEvents", "totalRevenue",
    "averageSessionDuration", "bounceRate",
]

# Funnel stage -> server-side event name sent by the track_* methods above.
FUNNEL_EVENTS = {
    "ad_clicks": "ad_click",
    "whatsapp_starts": "whatsapp_conversation_start",
    "bookings": "booking_confirmed",
    "attended": "patient_attended",
}


def _num(value) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _rows(report: dict) -> list[tuple[list[str], list[float]]]:
    out = []
    for row in report.get("rows") or []:
        dims = [d.get("value", "") for d in row.get("dimensionValues") or []]
        mets = [_num(m.get("value")) for m in row.get("metricValues") or []]
        out.append((dims, mets))
    return out


def _format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}m {seconds % 60:02d}s"


def _shape_report(data: dict) -> dict:
    """Convert a batchRunReports response into the dashboard shape.

    Zero values here are real zeros reported by GA4 (no traffic in period).
    """
    reports = data.get("reports")
    if not isinstance(reports, list) or len(reports) != 4:
        raise ValueError("unexpected batchRunReports shape")
    totals_r, sources_r, pages_r, funnel_r = reports

    totals_rows = _rows(totals_r)
    totals = totals_rows[0][1] if totals_rows else [0.0] * len(TOTAL_METRICS)
    t = dict(zip(TOTAL_METRICS, totals))

    funnel_counts = {name: 0 for name in FUNNEL_EVENTS.values()}
    for dims, mets in _rows(funnel_r):
        if dims and dims[0] in funnel_counts:
            funnel_counts[dims[0]] += int(mets[0]) if mets else 0
    funnel: dict = {stage: funnel_counts[ev] for stage, ev in FUNNEL_EVENTS.items()}
    funnel["conversion_rate"] = (
        f"{funnel['attended'] / funnel['ad_clicks'] * 100:.1f}%"
        if funnel["ad_clicks"] else None
    )

    has_data = bool(totals_rows) and (t["activeUsers"] > 0 or t["sessions"] > 0)
    return {
        "has_data": has_data,
        "currency_code": (totals_r.get("metadata") or {}).get("currencyCode"),
        "metrics": {
            "active_users": int(t["activeUsers"]),
            "sessions": int(t["sessions"]),
            "conversions": int(t["keyEvents"]),
            "total_revenue": round(t["totalRevenue"], 2),
            "avg_session_duration": _format_duration(t["averageSessionDuration"]),
            "bounce_rate": f"{t['bounceRate'] * 100:.1f}%",
        },
        "top_sources": [
            {"source": dims[0] or "(not set)", "users": int(mets[0]), "conversions": int(mets[1])}
            for dims, mets in _rows(sources_r)
        ],
        "top_pages": [
            {"page": dims[0], "views": int(mets[0])} for dims, mets in _rows(pages_r)
        ],
        "conversion_funnel": funnel,
    }


def _google_error(resp: httpx.Response) -> tuple[str, str, list[str]]:
    """Return (status, message, reasons) from a google.rpc.Status error body."""
    try:
        err = resp.json().get("error") or {}
    except (ValueError, AttributeError):
        return "", "", []
    if not isinstance(err, dict):
        return "", "", []
    reasons = []
    for d in err.get("details") or []:
        if isinstance(d, dict) and d.get("reason"):
            reasons.append(str(d["reason"]))
    for e in err.get("errors") or []:  # legacy error format
        if isinstance(e, dict) and e.get("reason"):
            reasons.append(str(e["reason"]))
    return str(err.get("status") or ""), str(err.get("message") or ""), reasons


def _classify_data_api_error(resp: httpx.Response, source: str, path: str) -> GA4Error:
    code = resp.status_code
    status, message, reasons = _google_error(resp)
    logger.warning(
        "GA4 Data API %s failed: http=%s status=%s reasons=%s",
        path, code, status or "-", ",".join(reasons) or "-",
    )
    if code == 401:
        if source == SOURCE_LEGACY_ACCESS_TOKEN:
            return GA4Error(
                STATE_CREDENTIAL_EXPIRED,
                "GA4_OAUTH_TOKEN is a short-lived OAuth access token and Google "
                "rejected it (expired). It cannot be renewed automatically.",
                reason="legacy_access_token_expired", http_status=code,
            )
        return GA4Error(
            STATE_CREDENTIAL_INVALID,
            "Google rejected a freshly issued access token.",
            reason=status or "unauthenticated", http_status=code,
        )
    if code == 403:
        lowered = message.lower()
        if (
            "SERVICE_DISABLED" in reasons or "accessNotConfigured" in reasons
            or "has not been used in project" in lowered or "it is disabled" in lowered
        ):
            return GA4Error(
                STATE_PERMISSION_DENIED,
                "The Google Analytics Data API is not enabled in the Google Cloud "
                "project that owns the credential.",
                reason="api_disabled", http_status=code,
            )
        if "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons or "insufficient authentication scopes" in lowered:
            return GA4Error(
                STATE_CREDENTIAL_INVALID,
                "The credential lacks the analytics.readonly scope.",
                reason="insufficient_scope", http_status=code,
            )
        return GA4Error(
            STATE_PERMISSION_DENIED,
            "The credential has no access to this GA4 property.",
            reason="no_property_access", http_status=code,
        )
    if code == 404:
        return GA4Error(
            STATE_PROVIDER_ERROR,
            "GA4 property not found - check GA4_PROPERTY_ID (numeric property ID, not G-XXXX).",
            reason="property_not_found", http_status=code,
        )
    if code == 400:
        return GA4Error(
            STATE_PROVIDER_ERROR,
            "Google Analytics rejected the request (check GA4_PROPERTY_ID is the numeric property ID).",
            reason="invalid_argument", http_status=code,
        )
    if code == 429:
        return GA4Error(
            STATE_PROVIDER_ERROR,
            "Google Analytics quota exhausted. Try again later.",
            reason="quota_exhausted", http_status=code,
        )
    return GA4Error(
        STATE_PROVIDER_ERROR,
        f"Google Analytics returned HTTP {code}.",
        reason=status or "upstream_error", http_status=code,
    )


def _recovery_action(err: GA4Error, source: str | None) -> str:
    if err.state == STATE_NOT_CONFIGURED:
        names = ", ".join(err.missing) or "the GA4 settings"
        return (
            f"Set {names} in the backend environment (Render > Environment) and redeploy. "
            "See INTEGRATION_SETUP_GUIDE.md, section 'Google Analytics 4 reporting'."
        )
    if err.state == STATE_CREDENTIAL_EXPIRED:
        if source == SOURCE_LEGACY_ACCESS_TOKEN:
            return (
                "Do not paste access tokens. Set GA4_SERVICE_ACCOUNT_JSON (recommended) "
                "and delete GA4_OAUTH_TOKEN, then redeploy."
            )
        return (
            "Issue a new refresh token and update GA4_OAUTH_REFRESH_TOKEN, or switch to "
            "GA4_SERVICE_ACCOUNT_JSON (recommended)."
        )
    if err.state == STATE_CREDENTIAL_INVALID:
        if err.reason == "insufficient_scope":
            return (
                "Re-issue the credential with the "
                "https://www.googleapis.com/auth/analytics.readonly scope."
            )
        if source == SOURCE_SERVICE_ACCOUNT:
            return (
                "Create a new JSON key for the service account (Google Cloud > IAM & Admin > "
                "Service Accounts > Keys) and update GA4_SERVICE_ACCOUNT_JSON."
            )
        return (
            "Check that GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET and GA4_OAUTH_REFRESH_TOKEN "
            "belong to the same OAuth client."
        )
    if err.state == STATE_PERMISSION_DENIED:
        if err.reason == "api_disabled":
            return (
                "Enable 'Google Analytics Data API' in Google Cloud Console > APIs & Services > "
                "Library for the project that owns the credential, wait a few minutes, then retry."
            )
        return (
            "In GA4 Admin > Property > Property access management, add the service account "
            "email (client_email in the key) with the Viewer role, and confirm GA4_PROPERTY_ID "
            "is that property's numeric ID."
        )
    return "Google Analytics is temporarily unavailable. Retry in a few minutes."


ga4_service = GA4Service()
