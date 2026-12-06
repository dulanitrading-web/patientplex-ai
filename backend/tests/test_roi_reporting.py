"""ROI reporting endpoint — real data only, tenant-isolated.

Tests verify:
- Correct response structure for all channels
- Disconnected channels show connected=false with helpful source_note
- Empty database returns null/zero values, never invented data
- Sample data aggregates correctly per channel
- Date range filtering works (7d vs 30d give different results)
- Tenant isolation (doctor A cannot see doctor B's ROI data)
"""

import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.models.campaign import AdPlatform, AdPlatformSync, Campaign, CampaignStatus
from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient

NOW = datetime.now(timezone.utc)
TODAY = date.today()


# ─── helpers ────────────────────────────────────────────────────

async def _get_doctor_id(client, headers) -> uuid.UUID:
    me = await client.get("/api/v1/auth/me", headers=headers)
    return uuid.UUID(me.json()["id"])


def _days_ago_utc(days: int) -> datetime:
    return NOW - timedelta(days=days)


def _days_ago_date(days: int) -> date:
    return TODAY - timedelta(days=days)


# ─── fixtures ───────────────────────────────────────────────────

@pytest.fixture
async def doctor_id(client, auth_headers):
    return await _get_doctor_id(client, auth_headers)


@pytest.fixture
async def seeded_roi(client, auth_headers, db_session, doctor_id):
    """Seed realistic ROI data across channels and time ranges.

    Timeline:
    - 3 days ago: Google Ads patients + appointments (within 7d window)
    - 20 days ago: WhatsApp patients + Walk-in appointments (within 30d but not 7d)
    - 60 days ago: Old data (outside 30d window, within 90d)
    """
    # --- Ad platform sync: Google connected, Meta not ---
    db_session.add(AdPlatformSync(
        doctor_id=doctor_id,
        platform="GOOGLE",
        last_check_ok=True,
        last_check_at=NOW,
        last_successful_sync=NOW - timedelta(hours=2),
    ))
    # No Meta sync row => Meta not connected

    # --- Campaigns (Google Ads) ---
    # Campaign synced 3 days ago
    db_session.add(Campaign(
        doctor_id=doctor_id, platform=AdPlatform.GOOGLE,
        name="Google Search - Dental", status=CampaignStatus.ACTIVE,
        spend=5000, clicks=200, impressions=4000, conversions=8,
        last_synced_at=_days_ago_utc(3),
    ))
    # Campaign synced 20 days ago
    db_session.add(Campaign(
        doctor_id=doctor_id, platform=AdPlatform.GOOGLE,
        name="Google Search - Braces", status=CampaignStatus.ACTIVE,
        spend=10000, clicks=400, impressions=8000, conversions=15,
        last_synced_at=_days_ago_utc(20),
    ))
    # Campaign synced 60 days ago (outside 30d window)
    db_session.add(Campaign(
        doctor_id=doctor_id, platform=AdPlatform.GOOGLE,
        name="Old campaign", status=CampaignStatus.COMPLETED,
        spend=3000, clicks=100, impressions=2000, conversions=3,
        last_synced_at=_days_ago_utc(60),
    ))

    # --- Patients (leads) ---
    # Google Ads leads — 3 days ago
    for i in range(5):
        db_session.add(Patient(
            doctor_id=doctor_id, name=f"Google Lead {i}",
            phone=f"+91900010{i:04d}", source="Google Ads",
            utm_source="google", created_at=_days_ago_utc(3),
        ))
    # WhatsApp leads — 20 days ago
    for i in range(8):
        db_session.add(Patient(
            doctor_id=doctor_id, name=f"WA Lead {i}",
            phone=f"+91900020{i:04d}", source="WhatsApp",
            created_at=_days_ago_utc(20),
        ))
    # Walk-in leads — 3 days ago (walk_in patients have source="Walk-in")
    for i in range(3):
        db_session.add(Patient(
            doctor_id=doctor_id, name=f"WalkIn Lead {i}",
            phone=f"+91900030{i:04d}", source="Walk-in",
            created_at=_days_ago_utc(3),
        ))

    # --- Appointments ---
    # Google Ads appointments — 3 days ago
    for i in range(3):
        db_session.add(Appointment(
            doctor_id=doctor_id, patient_name=f"Google Appt {i}",
            patient_phone=f"+91900040{i:04d}", treatment="Cleaning",
            appointment_date=_days_ago_date(3), appointment_time=time(10, 0),
            status=AppointmentStatus.ATTENDED, source="google_ads",
            revenue_amount=3000.0,
        ))
    # 1 confirmed but not yet attended
    db_session.add(Appointment(
        doctor_id=doctor_id, patient_name="Google Appt Confirmed",
        patient_phone="+919000409999", treatment="Cleaning",
        appointment_date=_days_ago_date(3), appointment_time=time(14, 0),
        status=AppointmentStatus.CONFIRMED, source="google_ads",
    ))

    # WhatsApp appointments — 20 days ago
    for i in range(4):
        db_session.add(Appointment(
            doctor_id=doctor_id, patient_name=f"WA Appt {i}",
            patient_phone=f"+91900050{i:04d}", treatment="Root Canal",
            appointment_date=_days_ago_date(20), appointment_time=time(11, 0),
            status=AppointmentStatus.ATTENDED, source="whatsapp",
            revenue_amount=5000.0,
        ))

    # Walk-in appointments — 20 days ago
    for i in range(6):
        db_session.add(Appointment(
            doctor_id=doctor_id, patient_name=f"WalkIn Appt {i}",
            patient_phone=f"+91900060{i:04d}", treatment="Consultation",
            appointment_date=_days_ago_date(20), appointment_time=time(9, 0),
            status=AppointmentStatus.ATTENDED, source="Walk-in",
            revenue_amount=1000.0,
        ))

    # Old appointments (60 days ago — outside 30d)
    db_session.add(Appointment(
        doctor_id=doctor_id, patient_name="Old Patient",
        patient_phone="+919000700001", treatment="Cleaning",
        appointment_date=_days_ago_date(60), appointment_time=time(10, 0),
        status=AppointmentStatus.ATTENDED, source="google_ads",
        revenue_amount=2000.0,
    ))

    await db_session.commit()
    return doctor_id


# ─── tests ──────────────────────────────────────────────────────

class TestROIEndpointStructure:
    """Response shape and required fields."""

    async def test_returns_correct_structure(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()

        # Top-level keys
        assert "period" in data
        assert "channels" in data
        assert "totals" in data
        assert "data_source" in data
        assert "last_updated" in data

        # Period shape
        assert "start" in data["period"]
        assert "end" in data["period"]
        assert "label" in data["period"]

        # Totals shape
        totals = data["totals"]
        for key in ("total_spend_inr", "total_leads", "total_bookings",
                     "total_visits", "total_revenue_inr", "overall_roi_percent"):
            assert key in totals

    async def test_all_channels_present(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi", headers=auth_headers)
        data = resp.json()
        channel_keys = {c["channel"] for c in data["channels"]}
        expected = {"google_ads", "meta_ads", "whatsapp", "walk_in", "booking_page"}
        assert channel_keys == expected

    async def test_each_channel_has_required_fields(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi", headers=auth_headers)
        required = {"channel", "label", "connected", "source_note"}
        for ch in resp.json()["channels"]:
            assert required.issubset(ch.keys()), f"Missing keys in {ch['channel']}: {required - ch.keys()}"


class TestROINoData:
    """With no data, channels report null/not connected — never invented figures."""

    async def test_no_data_all_channels_truthful(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()

        for ch in data["channels"]:
            if ch["channel"] in ("google_ads", "meta_ads"):
                # Ad channels without sync rows => not connected
                assert ch["connected"] is False
                assert ch["spend_inr"] is None
                assert ch["leads"] is None
                assert ch["revenue_inr"] is None
                assert "not connected" in ch["source_note"].lower() or "Connect" in ch["source_note"]
            else:
                # Organic channels are always connected but have zero data
                assert ch["connected"] is True
                assert ch["spend_inr"] == 0

        # Totals should be zero (not invented)
        totals = data["totals"]
        assert totals["total_spend_inr"] == 0
        assert totals["total_bookings"] == 0
        assert totals["total_revenue_inr"] == 0
        assert totals["overall_roi_percent"] is None


class TestROIWithData:
    """With seeded data, aggregation is correct per channel."""

    async def test_google_ads_connected_with_data(self, client, auth_headers, seeded_roi):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        data = resp.json()
        google = next(c for c in data["channels"] if c["channel"] == "google_ads")

        assert google["connected"] is True
        assert google["last_sync"] is not None
        # Spend: 5000 (3d ago) + 10000 (20d ago) = 15000 (both within 30d)
        assert google["spend_inr"] == 15000
        # Leads: 5 Google patients (3d ago, all within 30d)
        assert google["leads"] == 5
        # Bookings: 3 attended + 1 confirmed = 4 (source=google_ads, within 30d)
        assert google["bookings"] == 4
        # Visits: 3 attended
        assert google["visits"] == 3
        # Revenue: 3 * 3000 = 9000
        assert google["revenue_inr"] == 9000
        # ROI: (9000 - 15000) / 15000 * 100 = -40.0%
        assert google["roi_percent"] == -40.0
        assert "Google Ads API sync" in google["source_note"]

    async def test_meta_ads_not_connected(self, client, auth_headers, seeded_roi):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        data = resp.json()
        meta = next(c for c in data["channels"] if c["channel"] == "meta_ads")

        assert meta["connected"] is False
        assert meta["spend_inr"] is None
        assert meta["leads"] is None
        assert meta["revenue_inr"] is None
        assert "not connected" in meta["source_note"].lower()
        assert "Settings" in meta["source_note"]

    async def test_whatsapp_channel(self, client, auth_headers, seeded_roi):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        data = resp.json()
        wa = next(c for c in data["channels"] if c["channel"] == "whatsapp")

        assert wa["connected"] is True
        assert wa["spend_inr"] == 0
        assert wa["leads"] == 8  # 8 WhatsApp patients (20d ago)
        assert wa["bookings"] == 4  # 4 attended appointments
        assert wa["visits"] == 4
        assert wa["revenue_inr"] == 20000  # 4 * 5000

    async def test_walk_in_channel(self, client, auth_headers, seeded_roi):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        data = resp.json()
        walk = next(c for c in data["channels"] if c["channel"] == "walk_in")

        assert walk["connected"] is True
        assert walk["spend_inr"] == 0
        assert walk["leads"] == 3  # 3 Walk-in patients (3d ago)
        assert walk["bookings"] == 6  # 6 Walk-in appointments (20d ago)
        assert walk["visits"] == 6
        assert walk["revenue_inr"] == 6000  # 6 * 1000

    async def test_totals_aggregate_correctly(self, client, auth_headers, seeded_roi):
        resp = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)
        totals = resp.json()["totals"]

        assert totals["total_spend_inr"] == 15000  # Only Google Ads
        # Leads: 5 (google) + 8 (whatsapp) + 3 (walk-in) = 16
        assert totals["total_leads"] == 16
        # Bookings: 4 (google) + 4 (wa) + 6 (walk-in) = 14
        assert totals["total_bookings"] == 14
        # Visits: 3 (google) + 4 (wa) + 6 (walk-in) = 13
        assert totals["total_visits"] == 13
        # Revenue: 9000 + 20000 + 6000 = 35000
        assert totals["total_revenue_inr"] == 35000
        # ROI: (35000 - 15000) / 15000 * 100 = 133.3%
        assert totals["overall_roi_percent"] == 133.3


class TestROIDateRangeFiltering:
    """Different date ranges give different results (no stale cross-range data)."""

    async def test_7d_excludes_older_data(self, client, auth_headers, seeded_roi):
        resp = await client.get("/api/v1/analytics/roi?period=7d", headers=auth_headers)
        data = resp.json()

        google = next(c for c in data["channels"] if c["channel"] == "google_ads")
        # Only the campaign synced 3d ago (spend=5000) is in the 7d window
        assert google["spend_inr"] == 5000
        # Only 3d-ago Google leads
        assert google["leads"] == 5
        # Only 3d-ago Google appointments
        assert google["bookings"] == 4
        assert google["visits"] == 3

        # WhatsApp leads/appts were 20d ago — outside 7d
        wa = next(c for c in data["channels"] if c["channel"] == "whatsapp")
        assert wa["leads"] is None or wa["leads"] == 0
        assert wa["bookings"] == 0

    async def test_30d_vs_7d_differ(self, client, auth_headers, seeded_roi):
        resp7 = await client.get("/api/v1/analytics/roi?period=7d", headers=auth_headers)
        resp30 = await client.get("/api/v1/analytics/roi?period=30d", headers=auth_headers)

        totals7 = resp7.json()["totals"]
        totals30 = resp30.json()["totals"]

        # 30d window has more data than 7d
        assert totals30["total_bookings"] > totals7["total_bookings"]
        assert totals30["total_revenue_inr"] > totals7["total_revenue_inr"]

    async def test_period_label_matches_request(self, client, auth_headers):
        for period in ("7d", "14d", "30d", "90d"):
            resp = await client.get(f"/api/v1/analytics/roi?period={period}", headers=auth_headers)
            data = resp.json()
            assert "Last" in data["period"]["label"]
            assert data["period"]["start"] is not None
            assert data["period"]["end"] is not None


class TestROITenantIsolation:
    """Doctor A cannot see doctor B's ROI data."""

    async def test_tenant_isolation(self, client, two_clinics, db_session):
        clinic_a = two_clinics["A"]
        clinic_b = two_clinics["B"]
        doctor_a_id = uuid.UUID(clinic_a["doctor_id"])
        doctor_b_id = uuid.UUID(clinic_b["doctor_id"])

        # Seed data for doctor A only
        db_session.add(AdPlatformSync(
            doctor_id=doctor_a_id, platform="GOOGLE",
            last_check_ok=True, last_check_at=NOW,
            last_successful_sync=NOW,
        ))
        db_session.add(Campaign(
            doctor_id=doctor_a_id, platform=AdPlatform.GOOGLE,
            name="A's Campaign", spend=20000, clicks=500,
            impressions=10000, conversions=20,
            last_synced_at=_days_ago_utc(5),
        ))
        for i in range(10):
            db_session.add(Patient(
                doctor_id=doctor_a_id, name=f"A Patient {i}",
                phone=f"+91800010{i:04d}", source="Google Ads",
                utm_source="google", created_at=_days_ago_utc(5),
            ))
        for i in range(5):
            db_session.add(Appointment(
                doctor_id=doctor_a_id, patient_name=f"A Appt {i}",
                patient_phone=f"+91800020{i:04d}", treatment="Braces",
                appointment_date=_days_ago_date(5), appointment_time=time(10, 0),
                status=AppointmentStatus.ATTENDED, source="google_ads",
                revenue_amount=4000.0,
            ))
        await db_session.commit()

        # Doctor A sees their data
        resp_a = await client.get("/api/v1/analytics/roi?period=30d", headers=clinic_a["owner"])
        data_a = resp_a.json()
        assert resp_a.status_code == 200
        google_a = next(c for c in data_a["channels"] if c["channel"] == "google_ads")
        assert google_a["connected"] is True
        assert google_a["spend_inr"] == 20000
        assert google_a["leads"] == 10
        assert google_a["bookings"] == 5

        # Doctor B sees no data (all null/zero/not connected)
        resp_b = await client.get("/api/v1/analytics/roi?period=30d", headers=clinic_b["owner"])
        data_b = resp_b.json()
        assert resp_b.status_code == 200
        google_b = next(c for c in data_b["channels"] if c["channel"] == "google_ads")
        assert google_b["connected"] is False
        assert google_b["spend_inr"] is None
        assert google_b["leads"] is None
        assert data_b["totals"]["total_spend_inr"] == 0
        assert data_b["totals"]["total_bookings"] == 0


class TestROIDisconnectedChannels:
    """Disconnected channels show helpful messaging, not zeros."""

    async def test_disconnected_google_ads_shows_connect_message(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi", headers=auth_headers)
        google = next(c for c in resp.json()["channels"] if c["channel"] == "google_ads")
        assert google["connected"] is False
        assert "Connect in Settings" in google["source_note"]

    async def test_disconnected_meta_ads_shows_connect_message(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi", headers=auth_headers)
        meta = next(c for c in resp.json()["channels"] if c["channel"] == "meta_ads")
        assert meta["connected"] is False
        assert "Meta Ads not connected" in meta["source_note"]

    async def test_connected_but_check_failed_counts_as_disconnected(
        self, client, auth_headers, db_session, doctor_id
    ):
        """An AdPlatformSync row with last_check_ok=False is not connected."""
        db_session.add(AdPlatformSync(
            doctor_id=doctor_id, platform="GOOGLE",
            last_check_ok=False, last_check_at=NOW,
            last_error_category="auth_expired",
            last_error_detail="Token expired",
        ))
        await db_session.commit()

        resp = await client.get("/api/v1/analytics/roi", headers=auth_headers)
        google = next(c for c in resp.json()["channels"] if c["channel"] == "google_ads")
        assert google["connected"] is False
        assert google["spend_inr"] is None


class TestROICustomPeriod:
    """Custom date range validation."""

    async def test_custom_period_requires_dates(self, client, auth_headers):
        resp = await client.get("/api/v1/analytics/roi?period=custom", headers=auth_headers)
        assert resp.status_code == 422

    async def test_custom_period_end_before_start(self, client, auth_headers):
        resp = await client.get(
            "/api/v1/analytics/roi?period=custom&start_date=2026-12-01&end_date=2026-11-01",
            headers=auth_headers,
        )
        assert resp.status_code == 422
