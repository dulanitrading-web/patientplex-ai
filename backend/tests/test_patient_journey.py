"""End-to-end patient journey with synthetic data.

lead -> patient -> appointment -> check-in / no-show -> treatment -> feedback.
No provider calls are made: WhatsApp is unconfigured in tests.
"""

import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient
from app.services.patient_records import normalize_phone


def _lead(doctor_id, **overrides):
    body = {
        "patient_name": "Synthetic Lead",
        "patient_phone": "9800011111",
        "treatment": "Root Canal",
        "lead_source": "Google Ads",
        "utm_source": "google",
        "utm_campaign": "rct-hyd",
        "doctor_id": doctor_id,
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize("raw,expected", [
    ("9800011111", "+919800011111"),
    ("+91 98000 11111", "+919800011111"),
    ("09800011111", "+919800011111"),
    ("919800011111", "+919800011111"),
    ("abc", None),
    ("12345", None),
    ("", None),
])
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


@pytest.mark.parametrize("override", [
    {"patient_phone": "not-a-phone"},
    {"patient_phone": "12345"},
    {"patient_name": "   "},
    {"patient_email": "not-an-email"},
    {"patient_name": "x" * 300},
])
async def test_lead_capture_rejects_invalid_input(client, two_clinics, override):
    resp = await client.post("/api/v1/leads", json=_lead(two_clinics["A"]["doctor_id"], **override))
    assert resp.status_code == 422


async def test_same_phone_twice_is_one_patient_and_one_alert(client, db_session, two_clinics, monkeypatch):
    from app.api.v1 import leads

    alerts = []

    async def fake_alert(**kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(leads, "_send_lead_alert_email", fake_alert)
    a = two_clinics["A"]["doctor_id"]

    first = await client.post("/api/v1/leads", json=_lead(a))
    second = await client.post("/api/v1/leads", json=_lead(a, patient_phone="+91 98000-11111"))
    assert first.status_code == second.status_code == 200
    assert first.json()["lead_id"] == second.json()["lead_id"]
    assert second.json()["duplicate"] is True
    assert len(alerts) == 1

    rows = (await db_session.scalars(select(Patient).where(Patient.doctor_id == uuid.UUID(a)))).all()
    assert len(rows) == 1
    assert rows[0].phone == "+919800011111"
    assert rows[0].utm_campaign == "rct-hyd"
    assert rows[0].source == "Google Ads"

    # The same phone at another clinic is a different patient.
    other = await client.post("/api/v1/leads", json=_lead(two_clinics["B"]["doctor_id"]))
    assert other.json()["lead_id"] != first.json()["lead_id"]


async def _book(client, headers, phone="9800011111", day=None, hhmm="10:00"):
    resp = await client.post("/api/v1/appointments/book", headers=headers, json={
        "patient_name": "Synthetic Lead",
        "patient_phone": phone,
        "treatment": "Root Canal",
        "date": (day or date.today()).isoformat(),
        "time": hhmm,
        "source": "Google Ads",
    })
    assert resp.status_code == 200, resp.text
    return resp.json()["appointment"]


async def test_lead_booking_links_to_same_patient(client, db_session, two_clinics, monkeypatch):
    from app.api.v1 import leads

    async def no_alert(**kwargs):
        return None

    monkeypatch.setattr(leads, "_send_lead_alert_email", no_alert)
    clinic = two_clinics["A"]
    lead = (await client.post("/api/v1/leads", json=_lead(clinic["doctor_id"]))).json()

    # Front desk types the number without the country code.
    appt = await _book(client, clinic["owner"], phone="98000 11111")
    assert appt["patient_phone"] == "+919800011111"

    profile = await client.get(f"/api/v1/patients/{lead['lead_id']}", headers=clinic["owner"])
    assert profile.status_code == 200
    assert [a["id"] for a in profile.json()["appointments"]] == [appt["id"]]
    count = len((await db_session.scalars(
        select(Patient).where(Patient.doctor_id == uuid.UUID(clinic["doctor_id"]))
    )).all())
    assert count == 1


async def test_walk_in_booking_creates_patient(client, db_session, two_clinics):
    clinic = two_clinics["A"]
    await _book(client, clinic["owner"], phone="9811122233")
    patient = await db_session.scalar(select(Patient).where(Patient.phone == "+919811122233"))
    assert patient is not None and patient.doctor_id == uuid.UUID(clinic["doctor_id"])


async def test_booking_rejects_invalid_phone(client, two_clinics):
    resp = await client.post("/api/v1/appointments/book", headers=two_clinics["A"]["owner"], json={
        "patient_name": "Synthetic", "patient_phone": "abc", "treatment": "Cleaning",
        "date": date.today().isoformat(), "time": "10:00",
    })
    assert resp.status_code == 422


async def test_booking_email_failure_does_not_crash(client, two_clinics, monkeypatch):
    """A failed confirmation email used to raise NameError (no logger)."""
    import app.services.email_service as email_service

    async def boom(**kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(email_service, "send_appointment_confirmation", boom)
    resp = await client.post("/api/v1/appointments/book", headers=two_clinics["A"]["owner"], json={
        "patient_name": "Synthetic", "patient_phone": "9822233344", "treatment": "Cleaning",
        "date": date.today().isoformat(), "time": "10:00", "patient_email": "p@example.test",
    })
    assert resp.status_code == 200
    assert resp.json()["email_status"] == "failed"


async def _status(client, headers, appt_id, status, **extra):
    return await client.put(f"/api/v1/appointments/{appt_id}/status", headers=headers,
                            json={"status": status, **extra})


async def test_check_in_treatment_and_patient_history(client, db_session, two_clinics):
    clinic = two_clinics["A"]
    yesterday = date.today() - timedelta(days=1)
    appt = await _book(client, clinic["owner"], day=yesterday)

    resp = await _status(client, clinic["owner"], appt["id"], "ATTENDED")
    assert resp.status_code == 200
    # Treatment status recorded later on the same visit; repeat is idempotent.
    resp = await _status(client, clinic["owner"], appt["id"], "ATTENDED",
                         treatment_done="Root Canal (2 sittings)", revenue_amount=8000)
    assert resp.status_code == 200
    resp = await _status(client, clinic["owner"], appt["id"], "ATTENDED", revenue_amount=9000)
    assert resp.status_code == 200

    patient = await db_session.scalar(select(Patient).where(Patient.phone == "+919800011111"))
    await db_session.refresh(patient)
    assert patient.total_visits == 1
    assert patient.total_revenue == 9000
    assert "Root Canal (2 sittings)" in patient.treatments
    assert patient.last_visit_date is not None


@pytest.mark.parametrize("first,second", [
    ("CANCELLED", "ATTENDED"),
    ("ATTENDED", "NO_SHOW"),
    ("ATTENDED", "CONFIRMED"),
    ("NO_SHOW", "REMINDED"),
    ("RESCHEDULED", "ATTENDED"),
])
async def test_invalid_transitions_rejected(client, two_clinics, first, second):
    clinic = two_clinics["A"]
    appt = await _book(client, clinic["owner"], day=date.today() - timedelta(days=1))
    assert (await _status(client, clinic["owner"], appt["id"], first)).status_code == 200
    assert (await _status(client, clinic["owner"], appt["id"], second)).status_code == 409


async def test_no_show_then_late_check_in(client, db_session, two_clinics):
    clinic = two_clinics["A"]
    appt = await _book(client, clinic["owner"], day=date.today() - timedelta(days=1))
    assert (await _status(client, clinic["owner"], appt["id"], "NO_SHOW")).status_code == 200
    patient = await db_session.scalar(select(Patient).where(Patient.phone == "+919800011111"))
    await db_session.refresh(patient)
    assert patient.total_no_shows == 1
    assert (await _status(client, clinic["owner"], appt["id"], "ATTENDED")).status_code == 200
    await db_session.refresh(patient)
    assert patient.total_no_shows == 0 and patient.total_visits == 1


async def test_cannot_no_show_or_check_in_future_appointment(client, two_clinics):
    clinic = two_clinics["A"]
    appt = await _book(client, clinic["owner"], day=date.today() + timedelta(days=3))
    assert (await _status(client, clinic["owner"], appt["id"], "NO_SHOW")).status_code == 409
    assert (await _status(client, clinic["owner"], appt["id"], "ATTENDED")).status_code == 409
    assert (await _status(client, clinic["owner"], appt["id"], "CANCELLED")).status_code == 200


async def test_feedback_only_after_attended(client, two_clinics):
    clinic = two_clinics["A"]
    appt = await _book(client, clinic["owner"], day=date.today() - timedelta(days=1))
    resp = await client.post(f"/api/v1/appointments/{appt['id']}/feedback", headers=clinic["owner"])
    assert resp.status_code == 400
    await _status(client, clinic["owner"], appt["id"], "ATTENDED")
    resp = await client.post(f"/api/v1/appointments/{appt['id']}/feedback", headers=clinic["owner"])
    # WhatsApp is not configured in tests: the attempt is made and reported honestly.
    assert resp.status_code == 502


async def test_auto_no_show_updates_patient(client, db_session, two_clinics):
    from app.services.reminder_service import ReminderService

    clinic = two_clinics["A"]
    await _book(client, clinic["owner"], phone="9833344455", day=date.today() - timedelta(days=2))
    marked = await ReminderService().mark_no_shows(db_session)
    assert marked == 1
    patient = await db_session.scalar(select(Patient).where(Patient.phone == "+919833344455"))
    await db_session.refresh(patient)
    assert patient.total_no_shows == 1
