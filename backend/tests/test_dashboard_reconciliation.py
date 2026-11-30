"""Every owner-dashboard total must equal the source rows for the same clinic
and period, and another clinic's rows must never leak in.

Two synthetic clinics get different row sets. Clinic B has *more* of
everything, so any leak of B into A changes A's totals. Records sit at ages
(2, 10, 45 days) well inside/outside the 7- and 30-day windows; separate
tests pin the clinic-timezone day boundary.
"""

import uuid
from datetime import datetime, time, timedelta, timezone

import pytest

from app.models.call_log import CallDirection, CallLog, CallStatus, ConversionEvent, ConversionStage
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient
from app.services.reporting_period import clinic_today, clinic_tz

NOW = datetime.now(timezone.utc)
AGES = (2, 10, 45)

A = "A"
B = "B"

# Per clinic: rows by age. (status, revenue_amount) for appointments.
SPEC = {
    A: {
        "leads": {2: 2, 10: 3, 45: 1},
        "appointments": {
            2: [(AppointmentStatus.ATTENDED, 1500.0), (AppointmentStatus.NO_SHOW, None)],
            10: [(AppointmentStatus.ATTENDED, 2500.0), (AppointmentStatus.ATTENDED, None),
                 (AppointmentStatus.CANCELLED, None)],
            45: [(AppointmentStatus.ATTENDED, 9000.0)],
        },
        "events": {  # (stage, channel): count
            2: {(ConversionStage.AD_CLICK, "google_ads"): 5, (ConversionStage.BOOKING_CONFIRMED, "google_ads"): 1},
            10: {(ConversionStage.WHATSAPP_STARTED, "whatsapp"): 4, (ConversionStage.PATIENT_ATTENDED, "meta_ads"): 2},
            45: {(ConversionStage.AD_CLICK, "meta_ads"): 7},
        },
        "calls": {  # (status, followup_sent)
            2: [(CallStatus.ANSWERED, False), (CallStatus.WHATSAPP_TRIGGERED, True)],
            10: [(CallStatus.MISSED, False), (CallStatus.BUSY, False)],
            45: [(CallStatus.MISSED, False)],
        },
        "campaigns": [(AdPlatform.GOOGLE, 12000, 300, 9000, 12), (AdPlatform.META, 3000, 80, 4000, 2)],
    },
    B: {
        "leads": {2: 11, 10: 13, 45: 17},
        "appointments": {
            2: [(AppointmentStatus.ATTENDED, 70000.0)] * 4,
            10: [(AppointmentStatus.NO_SHOW, None)] * 5,
            45: [(AppointmentStatus.ATTENDED, 50000.0)] * 3,
        },
        "events": {
            2: {(ConversionStage.AD_CLICK, "google_ads"): 40, (ConversionStage.BOOKING_CONFIRMED, "meta_ads"): 9},
            10: {(ConversionStage.PATIENT_ATTENDED, "google_ads"): 6},
            45: {(ConversionStage.AD_CLICK, "google_ads"): 30},
        },
        "calls": {
            2: [(CallStatus.ANSWERED, False)] * 6,
            10: [(CallStatus.MISSED, False)] * 3,
            45: [],
        },
        "campaigns": [(AdPlatform.GOOGLE, 999999, 5000, 90000, 400)],
    },
}


def _in(age: int, days: int) -> bool:
    return age < days


def _expected(clinic: str, days: int) -> dict:
    s = SPEC[clinic]
    appts = [a for age, rows in s["appointments"].items() if _in(age, days) for a in rows]
    attended = [r for st, r in appts if st == AppointmentStatus.ATTENDED]
    events: dict = {}
    for age, evs in s["events"].items():
        if _in(age, days):
            for key, n in evs.items():
                events[key] = events.get(key, 0) + n
    calls = [c for age, rows in s["calls"].items() if _in(age, days) for c in rows]
    missed = [c for c in calls if c[0] in (CallStatus.MISSED, CallStatus.BUSY, CallStatus.WHATSAPP_TRIGGERED)]
    return {
        "leads": sum(n for age, n in s["leads"].items() if _in(age, days)),
        "booked": len(appts),
        "attended": len(attended),
        "no_show": sum(1 for st, _ in appts if st == AppointmentStatus.NO_SHOW),
        "cancelled": sum(1 for st, _ in appts if st == AppointmentStatus.CANCELLED),
        "revenue": sum(r for r in attended if r is not None),
        "revenue_recorded": sum(1 for r in attended if r is not None),
        "events": events,
        "calls": len(calls),
        "answered": sum(1 for c in calls if c[0] == CallStatus.ANSWERED),
        "missed": len(missed),
        "followup": sum(1 for c in missed if c[1]),
        "spend": sum(c[1] for c in s["campaigns"]),
        "clicks": sum(c[2] for c in s["campaigns"]),
        "impressions": sum(c[3] for c in s["campaigns"]),
        "conversions": sum(c[4] for c in s["campaigns"]),
    }


async def _seed(db, doctor_id: uuid.UUID, clinic: str) -> None:
    s = SPEC[clinic]
    today = clinic_today()
    n = 0
    for age, count in s["leads"].items():
        for _ in range(count):
            n += 1
            db.add(Patient(doctor_id=doctor_id, name=f"{clinic} lead {n}", phone=f"+9170{n:08d}",
                           source="Google Ads" if n % 2 else "WhatsApp",
                           created_at=NOW - timedelta(days=age)))
    for age, rows in s["appointments"].items():
        for status, revenue in rows:
            n += 1
            db.add(Appointment(doctor_id=doctor_id, patient_name=f"{clinic} P{n}",
                               patient_phone=f"+9170{n:08d}", treatment="Cleaning",
                               appointment_date=today - timedelta(days=age), appointment_time=time(10, 0),
                               status=status, revenue_amount=revenue,
                               created_at=NOW - timedelta(days=age)))
    for age, evs in s["events"].items():
        for (stage, channel), count in evs.items():
            for _ in range(count):
                db.add(ConversionEvent(doctor_id=doctor_id, stage=stage, source_channel=channel,
                                       timestamp=NOW - timedelta(days=age)))
    for age, rows in s["calls"].items():
        for status, sent in rows:
            n += 1
            ts = NOW - timedelta(days=age)
            db.add(CallLog(doctor_id=doctor_id, caller_phone=f"+9170{n:08d}", clinic_phone="+919999999999",
                           direction=CallDirection.INBOUND,
                           status=status, whatsapp_followup_sent=sent, started_at=ts, created_at=ts))
    for platform, spend, clicks, impressions, conversions in s["campaigns"]:
        db.add(Campaign(doctor_id=doctor_id, platform=platform, name=f"{clinic} {platform.value}",
                        status=CampaignStatus.ACTIVE, spend=spend, clicks=clicks,
                        impressions=impressions, conversions=conversions,
                        last_synced_at=NOW - timedelta(hours=3)))
    await db.commit()


@pytest.fixture
async def clinics(two_clinics, db_session):
    for label in (A, B):
        await _seed(db_session, uuid.UUID(two_clinics[label]["doctor_id"]), label)
    return two_clinics


async def _get(client, clinics, clinic, url):
    resp = await client.get(url, headers=clinics[clinic]["owner"])
    assert resp.status_code == 200, f"{url}: {resp.status_code} {resp.text}"
    return resp.json()


CLINICS_AND_DAYS = [(c, d) for c in (A, B) for d in (7, 30)]


@pytest.mark.parametrize("clinic,days", CLINICS_AND_DAYS)
async def test_analytics_dashboard_reconciles(client, clinics, clinic, days):
    exp = _expected(clinic, days)
    data = await _get(client, clinics, clinic, f"/api/v1/analytics/dashboard?days={days}")
    m = data["metrics"]
    assert data["period_days"] == days
    assert data["timezone"] == str(clinic_tz())
    assert m["crm_leads"] == exp["leads"]
    assert m["total_bookings"] == exp["booked"]
    assert m["total_attended"] == exp["attended"]
    assert m["revenue"] == exp["revenue"]
    assert m["revenue_recorded_count"] == exp["revenue_recorded"]
    # Spend is stored in INR: no paise division, no date filter (lifetime).
    ad = data["ad_platform"]
    assert ad["scope"] == "lifetime"
    assert ad["spend"] == m["total_spend"] == exp["spend"]
    assert ad["clicks"] == exp["clicks"] and ad["impressions"] == exp["impressions"]
    assert ad["conversions"] == exp["conversions"]
    assert ad["last_synced_at"] is not None
    assert m["cost_per_attended"] is None and m["roi_percent"] is None


@pytest.mark.parametrize("clinic,days", CLINICS_AND_DAYS)
async def test_appointment_stats_reconcile(client, clinics, clinic, days):
    exp = _expected(clinic, days)
    data = await _get(client, clinics, clinic, f"/api/v1/appointments/stats?days={days}")
    assert data["total_booked"] == exp["booked"]
    assert data["attended"] == exp["attended"]
    assert data["no_show"] == exp["no_show"]
    assert data["cancelled"] == exp["cancelled"]
    assert data["total_revenue"] == exp["revenue"]
    assert data["revenue_recorded_count"] == exp["revenue_recorded"]
    assert data["attended_without_revenue"] == exp["attended"] - exp["revenue_recorded"]


@pytest.mark.parametrize("clinic,period,days", [(c, p, d) for c in (A, B) for p, d in (("7d", 7), ("30d", 30))])
async def test_lead_stats_and_trends_reconcile(client, clinics, clinic, period, days):
    exp = _expected(clinic, days)
    leads = await _get(client, clinics, clinic, f"/api/v1/analytics/lead-stats?period={period}")
    assert leads["total_leads"] == exp["leads"]
    assert sum(leads["by_source"].values()) == exp["leads"]
    assert sum(d["count"] for d in leads["daily_trend"]) == exp["leads"]
    assert len(leads["daily_trend"]) == days

    for metric, expected in (("leads", exp["leads"]), ("bookings", exp["booked"]), ("revenue", exp["revenue"])):
        trend = await _get(client, clinics, clinic, f"/api/v1/analytics/trend?metric={metric}&period={period}")
        assert trend["available"] is True
        assert sum(p["value"] for p in trend["data"]) == expected, metric

    spend = await _get(client, clinics, clinic, f"/api/v1/analytics/trend?metric=spend&period={period}")
    assert spend["available"] is False and spend["data"] == []


@pytest.mark.parametrize("clinic,days", CLINICS_AND_DAYS)
async def test_conversion_funnel_and_attribution_reconcile(client, clinics, clinic, days):
    exp = _expected(clinic, days)["events"]
    by_stage: dict = {}
    by_channel: dict = {}
    for (stage, channel), n in exp.items():
        by_stage[stage.value] = by_stage.get(stage.value, 0) + n
        by_channel.setdefault(channel, {})[stage.value] = by_channel.get(channel, {}).get(stage.value, 0) + n

    funnel = await _get(client, clinics, clinic, f"/api/v1/conversions/funnel?days={days}")
    assert funnel["total_stages_tracked"] == sum(by_stage.values())
    assert {s["stage"]: s["count"] for s in funnel["funnel"] if s["count"]} == by_stage

    attr = await _get(client, clinics, clinic, f"/api/v1/conversions/attribution?days={days}")
    assert attr["by_channel"] == by_channel

    channels = await _get(client, clinics, clinic, f"/api/v1/analytics/channels?days={days}")
    clicks = sum(n for (st, _), n in exp.items() if st == ConversionStage.AD_CLICK)
    assert sum(c["clicks"] for c in channels["channels"].values()) == clicks
    assert channels["spend_scope"] == "lifetime"
    assert sum(c["lifetime_spend"] for c in channels["channels"].values()) == _expected(clinic, days)["spend"]


@pytest.mark.parametrize("clinic,days", CLINICS_AND_DAYS)
async def test_call_stats_reconcile(client, clinics, clinic, days):
    exp = _expected(clinic, days)
    data = await _get(client, clinics, clinic, f"/api/v1/calls/stats?days={days}")
    assert data["total_calls"] == exp["calls"]
    assert data["answered"] == exp["answered"]
    # A missed call that received a WhatsApp follow-up is still a missed call.
    assert data["missed"] == exp["missed"]
    assert data["whatsapp_followup_sent"] == exp["followup"]
    assert data["whatsapp_followup_sent"] <= data["missed"]


@pytest.mark.parametrize("clinic", [A, B])
async def test_lifetime_and_patient_totals_reconcile(client, clinics, clinic):
    exp = _expected(clinic, 10_000)
    overview = await _get(client, clinics, clinic, "/api/v1/campaigns/overview/stats")
    assert overview["scope"] == "lifetime"
    assert overview["total_spend"] == exp["spend"]
    assert overview["total_clicks"] == exp["clicks"]

    patients = await _get(client, clinics, clinic, "/api/v1/patients/stats")
    assert patients["total_patients"] == exp["leads"]
    assert patients["attended_visits"] == exp["attended"]
    assert patients["total_revenue"] == exp["revenue"]

    cac = await _get(client, clinics, clinic, "/api/v1/analytics/cac?days=30")
    assert cac["total_spend"] == exp["spend"]
    assert cac["total_attended"] == exp["attended"]
    assert cac["overall_cac"] == round(exp["spend"] / exp["attended"], 2)

    perf = await _get(client, clinics, clinic, "/api/v1/analytics/campaigns")
    assert sum(c["spend_inr"] for c in perf["campaigns"]) == exp["spend"]


@pytest.mark.parametrize("clinic", [A, B])
async def test_treatments_and_hourly_reconcile(client, clinics, clinic):
    exp = _expected(clinic, 30)
    treatments = await _get(client, clinics, clinic, "/api/v1/analytics/treatments?days=30")
    assert sum(t["bookings"] for t in treatments["treatments"]) == exp["booked"]
    assert sum(t["revenue_inr"] for t in treatments["treatments"]) == exp["revenue"]

    exp7 = _expected(clinic, 7)["events"]
    hourly = await _get(client, clinics, clinic, "/api/v1/analytics/hourly?days=7")
    clicks = sum(n for (st, _), n in exp7.items() if st == ConversionStage.AD_CLICK)
    assert sum(h["clicks"] for h in hourly["hourly"].values()) == clicks
    local_hour = (NOW - timedelta(days=2)).astimezone(clinic_tz()).hour
    assert hourly["hourly"][str(local_hour)]["clicks"] == clicks


async def test_clinic_a_never_sees_clinic_b(client, clinics):
    """A's numbers stay A's even though B has larger values everywhere."""
    a = await _get(client, clinics, A, "/api/v1/analytics/dashboard?days=30")
    assert a["metrics"]["revenue"] == 4000.0
    assert a["ad_platform"]["spend"] == 15000
    stats = await _get(client, clinics, A, "/api/v1/appointments/stats?days=30")
    assert stats["total_booked"] == 5
    calls = await _get(client, clinics, A, "/api/v1/calls/stats?days=30")
    assert calls["answered"] == 1


# ── Clinic-timezone day boundaries ─────────────────────────────────────


def _local_midnight_utc() -> datetime:
    today = clinic_today()
    return datetime.combine(today, time.min, tzinfo=clinic_tz()).astimezone(timezone.utc)


async def test_today_starts_at_clinic_midnight(client, auth_headers, db_session):
    me = await client.get("/api/v1/auth/me", headers=auth_headers)
    doctor_id = uuid.UUID(me.json()["id"])
    midnight = _local_midnight_utc()
    now = datetime.now(timezone.utc)
    just_after = min(midnight + timedelta(minutes=1), now - timedelta(seconds=1))
    just_before = midnight - timedelta(minutes=1)  # yesterday, clinic time
    for i, ts in enumerate((just_after, just_before)):
        db_session.add(Patient(doctor_id=doctor_id, name=f"Edge {i}", phone=f"+91600000000{i}",
                               source="WhatsApp", created_at=ts))
    await db_session.commit()

    today = (await client.get("/api/v1/analytics/lead-stats?period=today", headers=auth_headers)).json()
    assert today["total_leads"] == 1
    assert today["period_start"] == today["period_end"] == clinic_today().isoformat()
    week = (await client.get("/api/v1/analytics/lead-stats?period=7d", headers=auth_headers)).json()
    yesterday = (clinic_today() - timedelta(days=1)).isoformat()
    assert {d["date"]: d["count"] for d in week["daily_trend"]}[yesterday] == 1


async def test_today_appointments_use_clinic_date(client, auth_headers, db_session):
    me = await client.get("/api/v1/auth/me", headers=auth_headers)
    doctor_id = uuid.UUID(me.json()["id"])
    today = clinic_today()
    for i, d in enumerate((today, today - timedelta(days=1), today + timedelta(days=1))):
        db_session.add(Appointment(doctor_id=doctor_id, patient_name=f"T{i}", patient_phone=f"+91500000000{i}",
                                   treatment="Cleaning", appointment_date=d, appointment_time=time(9, 0)))
    await db_session.commit()

    data = (await client.get("/api/v1/appointments/today", headers=auth_headers)).json()
    assert data["date"] == today.isoformat()
    assert data["count"] == 1
    stats = (await client.get("/api/v1/appointments/stats?days=1", headers=auth_headers)).json()
    assert stats["total_booked"] == 1  # the future appointment is not "in the last day"
    assert stats["upcoming"] == 2  # today's and tomorrow's confirmed appointments
