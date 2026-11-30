"""The selected date range must reach every analytics query.

Synthetic records are placed at known ages; two different ranges must give
different totals that reconcile exactly with the rows inside each window.
"""

import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.models.call_log import ConversionEvent, ConversionStage
from app.models.campaign import AdPlatform, Campaign
from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient

NOW = datetime.now(timezone.utc)
TODAY = date.today()

# (age_days, status) — appointment_date and created_at both at that age.
APPOINTMENTS = [
    (3, AppointmentStatus.ATTENDED),
    (3, AppointmentStatus.NO_SHOW),
    (20, AppointmentStatus.ATTENDED),
    (20, AppointmentStatus.ATTENDED),
    (20, AppointmentStatus.ATTENDED),
    (60, AppointmentStatus.ATTENDED),
]
LEAD_AGES = [3, 3, 20, 20, 20, 60]
# (age_days, stage, channel, count)
EVENTS = [
    (2, ConversionStage.AD_CLICK, "google_ads", 4),
    (2, ConversionStage.BOOKING_CONFIRMED, "google_ads", 1),
    (15, ConversionStage.AD_CLICK, "meta_ads", 6),
    (15, ConversionStage.BOOKING_CONFIRMED, "meta_ads", 2),
    (45, ConversionStage.AD_CLICK, "google_ads", 9),
]


def _in_window(age: int, days: int) -> bool:
    return age < days


@pytest.fixture
async def seeded(client, auth_headers, db_session):
    me = await client.get("/api/v1/auth/me", headers=auth_headers)
    doctor_id = uuid.UUID(me.json()["id"])

    for i, (age, status) in enumerate(APPOINTMENTS):
        db_session.add(Appointment(
            doctor_id=doctor_id, patient_name=f"P{i}", patient_phone=f"+91900000{i:04d}",
            treatment="Cleaning", appointment_date=TODAY - timedelta(days=age),
            appointment_time=time(10, 0), status=status,
            created_at=NOW - timedelta(days=age),
        ))
    for i, age in enumerate(LEAD_AGES):
        db_session.add(Patient(
            doctor_id=doctor_id, name=f"Lead {i}", phone=f"+91800000{i:04d}",
            source="WhatsApp", created_at=NOW - timedelta(days=age),
        ))
    for age, stage, channel, count in EVENTS:
        for _ in range(count):
            db_session.add(ConversionEvent(
                doctor_id=doctor_id, stage=stage, source_channel=channel,
                timestamp=NOW - timedelta(days=age),
            ))
    db_session.add(Campaign(
        doctor_id=doctor_id, platform=AdPlatform.GOOGLE, name="Lifetime campaign",
        spend=12000, clicks=300, impressions=9000, conversions=12,
    ))
    await db_session.commit()
    return doctor_id


@pytest.mark.parametrize("days", [7, 30])
async def test_appointment_stats_follow_range(client, auth_headers, seeded, days):
    rows = [(a, s) for a, s in APPOINTMENTS if _in_window(a, days)]
    resp = await client.get(f"/api/v1/appointments/stats?days={days}", headers=auth_headers)
    data = resp.json()
    assert data["period_days"] == days
    assert data["total_booked"] == len(rows)
    assert data["attended"] == sum(1 for _, s in rows if s == AppointmentStatus.ATTENDED)


async def test_appointment_totals_differ_between_ranges(client, auth_headers, seeded):
    a = (await client.get("/api/v1/appointments/stats?days=7", headers=auth_headers)).json()
    b = (await client.get("/api/v1/appointments/stats?days=30", headers=auth_headers)).json()
    assert (a["total_booked"], a["attended"]) == (2, 1)
    assert (b["total_booked"], b["attended"]) == (5, 4)


@pytest.mark.parametrize("period,days", [("7d", 7), ("30d", 30)])
async def test_lead_stats_follow_range(client, auth_headers, seeded, period, days):
    resp = await client.get(f"/api/v1/analytics/lead-stats?period={period}", headers=auth_headers)
    data = resp.json()
    assert data["period"] == period
    assert data["total_leads"] == sum(1 for a in LEAD_AGES if _in_window(a, days))
    assert sum(d["count"] for d in data["daily_trend"]) == data["total_leads"]


@pytest.mark.parametrize("days", [7, 30])
async def test_conversion_funnel_and_attribution_follow_range(client, auth_headers, seeded, days):
    expected: dict[str, int] = {}
    by_channel: dict[str, dict[str, int]] = {}
    for age, stage, channel, count in EVENTS:
        if _in_window(age, days):
            expected[stage.value] = expected.get(stage.value, 0) + count
            by_channel.setdefault(channel, {})
            by_channel[channel][stage.value] = by_channel[channel].get(stage.value, 0) + count

    funnel = (await client.get(f"/api/v1/conversions/funnel?days={days}", headers=auth_headers)).json()
    assert funnel["period_days"] == days
    got = {s["stage"]: s["count"] for s in funnel["funnel"] if s["count"]}
    assert got == expected
    assert funnel["total_stages_tracked"] == sum(expected.values())

    attr = (await client.get(f"/api/v1/conversions/attribution?days={days}", headers=auth_headers)).json()
    assert attr["period_days"] == days
    assert attr["by_channel"] == by_channel


async def test_dashboard_summary_honours_days_param(client, auth_headers, seeded):
    """Regression: period defaulted to "30d" and silently overrode ?days=."""
    a = (await client.get("/api/v1/analytics/dashboard?days=7", headers=auth_headers)).json()
    b = (await client.get("/api/v1/analytics/dashboard?days=30", headers=auth_headers)).json()
    assert a["period_days"] == 7 and b["period_days"] == 30
    assert a["metrics"]["total_bookings"] == 2
    assert b["metrics"]["total_bookings"] == 5
    # An explicit preset still wins.
    c = (await client.get("/api/v1/analytics/dashboard?period=7d&days=30", headers=auth_headers)).json()
    assert c["period_days"] == 7


async def test_campaign_overview_is_labelled_lifetime(client, auth_headers, seeded):
    data = (await client.get("/api/v1/campaigns/overview/stats", headers=auth_headers)).json()
    assert data["scope"] == "lifetime"
    assert data["total_spend"] == 12000
