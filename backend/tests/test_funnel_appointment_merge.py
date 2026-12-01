"""Regression: funnel stages must reflect Appointment-table counts.

The KPI tiles (dashboard summary) derive booked/attended from the Appointment
table, while the funnel historically read only ConversionEvent rows.  When no
ConversionEvent existed for BOOKING_CONFIRMED or PATIENT_ATTENDED, the funnel
showed 0 for those stages even though the tiles showed real numbers.

After the fix, get_funnel_drop_off() augments ConversionEvent counts with
Appointment-table counts (using `max()`) so the funnel is at least as large as
what the tiles display.
"""

import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest

from app.models.call_log import ConversionEvent, ConversionStage
from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient

NOW = datetime.now(timezone.utc)
TODAY = date.today()


@pytest.fixture
async def clinic_with_appointments_no_events(client, auth_headers, db_session):
    """Appointments exist but NO ConversionEvent rows for BOOKING/ATTENDED."""
    me = await client.get("/api/v1/auth/me", headers=auth_headers)
    doctor_id = uuid.UUID(me.json()["id"])

    for i in range(5):
        status = AppointmentStatus.ATTENDED if i < 3 else AppointmentStatus.NO_SHOW
        db_session.add(Appointment(
            doctor_id=doctor_id,
            patient_name=f"Funnel Test {i}",
            patient_phone=f"+91700099{i:04d}",
            treatment="Cleaning",
            appointment_date=TODAY - timedelta(days=5),
            appointment_time=time(10, 0),
            status=status,
            created_at=NOW - timedelta(days=5),
        ))

    for i in range(4):
        db_session.add(Patient(
            doctor_id=doctor_id,
            name=f"Funnel Lead {i}",
            phone=f"+91700088{i:04d}",
            source="WhatsApp",
            created_at=NOW - timedelta(days=5),
        ))

    db_session.add(ConversionEvent(
        doctor_id=doctor_id,
        stage=ConversionStage.AD_CLICK,
        source_channel="google_ads",
        timestamp=NOW - timedelta(days=5),
    ))
    await db_session.commit()
    return doctor_id


async def test_funnel_uses_appointment_counts_when_no_events(
    client, auth_headers, clinic_with_appointments_no_events
):
    """BOOKING_CONFIRMED and PATIENT_ATTENDED must reflect Appointment table."""
    resp = await client.get(
        "/api/v1/analytics/funnel?days=30", headers=auth_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    stages = {s["stage"]: s["count"] for s in data["funnel"]}

    assert stages["BOOKING_CONFIRMED"] == 5
    assert stages["PATIENT_ATTENDED"] == 3
    assert stages["AD_CLICK"] == 1


async def test_funnel_matches_dashboard_tiles(
    client, auth_headers, clinic_with_appointments_no_events
):
    """Funnel booked/attended must be >= dashboard booked/attended."""
    funnel = (await client.get(
        "/api/v1/analytics/funnel?days=30", headers=auth_headers,
    )).json()
    dashboard = (await client.get(
        "/api/v1/analytics/dashboard?days=30", headers=auth_headers,
    )).json()

    stages = {s["stage"]: s["count"] for s in funnel["funnel"]}
    assert stages["BOOKING_CONFIRMED"] >= dashboard["metrics"]["total_bookings"]
    assert stages["PATIENT_ATTENDED"] >= dashboard["metrics"]["total_attended"]


async def test_funnel_keeps_higher_event_count(client, auth_headers, db_session):
    """When ConversionEvent count > Appointment count, keep the event count."""
    me = await client.get("/api/v1/auth/me", headers=auth_headers)
    doctor_id = uuid.UUID(me.json()["id"])

    db_session.add(Appointment(
        doctor_id=doctor_id,
        patient_name="Solo patient",
        patient_phone="+917000770001",
        treatment="Filling",
        appointment_date=TODAY - timedelta(days=2),
        appointment_time=time(14, 0),
        status=AppointmentStatus.ATTENDED,
        created_at=NOW - timedelta(days=2),
    ))
    for _ in range(3):
        db_session.add(ConversionEvent(
            doctor_id=doctor_id,
            stage=ConversionStage.BOOKING_CONFIRMED,
            source_channel="meta_ads",
            timestamp=NOW - timedelta(days=2),
        ))
    await db_session.commit()

    resp = await client.get(
        "/api/v1/analytics/funnel?days=30", headers=auth_headers,
    )
    stages = {s["stage"]: s["count"] for s in resp.json()["funnel"]}
    assert stages["BOOKING_CONFIRMED"] == 3
