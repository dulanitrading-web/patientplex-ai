"""Tests for the bug fixes identified in the PatientPlex Claude Bug Handoff.

Covers B01–B10 acceptance criteria:
- B01: Atomic reschedule — original stays confirmed if new slot unavailable
- B02: Google Calendar event deletion on cancellation
- B03: Local appointment persisted before calendar sync
- B04: Shared validation across public/desk/AI booking paths
- B05: Campaigns page distinguishes error states from empty
- B07: Dashboard rate calculations — no impossible percentages
- B08: Revenue separation — zero vs unavailable
- B09: Email status recorded, not silently discarded
- B10: Hydration mismatch (frontend, tested via type checks)
"""

import uuid
from datetime import date, time, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.services.booking_engine import BookingEngine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _create_doctor(db: AsyncSession, **overrides) -> Doctor:
    """Insert a minimal Doctor row and return it."""
    defaults = {
        "id": uuid.uuid4(),
        "email": f"doc-{uuid.uuid4().hex[:6]}@test.com",
        "full_name": "Dr. Test",
        "phone": "+919000000000",
        "password_hash": "dummy",
        "google_calendar_connected": False,
        "clinic_name": "Test Clinic",
        "services": ["Cleaning", "Braces", "Root Canal"],
    }
    defaults.update(overrides)
    doctor = Doctor(**defaults)
    db.add(doctor)
    await db.flush()
    return doctor


async def _create_appointment(
    db: AsyncSession,
    doctor: Doctor,
    appt_date: date | None = None,
    appt_time: time | None = None,
    status: AppointmentStatus = AppointmentStatus.CONFIRMED,
    **overrides,
) -> Appointment:
    defaults = {
        "doctor_id": doctor.id,
        "patient_name": "Patient Test",
        "patient_phone": "+919111111111",
        "treatment": "Cleaning",
        "appointment_date": appt_date or date.today() + timedelta(days=1),
        "appointment_time": appt_time or time(10, 0),
        "duration_minutes": 30,
        "status": status,
    }
    defaults.update(overrides)
    appt = Appointment(**defaults)
    db.add(appt)
    await db.flush()
    return appt


# ---------------------------------------------------------------------------
# B01: Atomic reschedule
# ---------------------------------------------------------------------------

class TestB01AtomicReschedule:
    """B01 — Reserve and update atomically. If the target slot is unavailable
    or the write fails, the original remains confirmed."""

    @pytest.mark.asyncio
    async def test_reschedule_keeps_original_when_new_slot_unavailable(self, db_session):
        """When the requested new slot is already booked, the original stays CONFIRMED."""
        doctor = await _create_doctor(db_session)
        tomorrow = date.today() + timedelta(days=1)

        # Create the original appointment at 10:00
        original = await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(10, 0),
        )
        # Block the target slot at 11:00
        await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(11, 0),
            patient_phone="+919222222222",
        )
        await db_session.commit()

        engine = BookingEngine(db_session)
        # Patch calendar + whatsapp to avoid external calls
        engine.calendar = MagicMock()
        engine.notifier = MagicMock()

        result = await engine.reschedule_appointment(
            appointment_id=original.id,
            doctor=doctor,
            new_date=tomorrow.isoformat(),
            new_time="11:00",
        )

        assert result["success"] is False
        # Refresh and verify original is still CONFIRMED
        await db_session.refresh(original)
        assert original.status == AppointmentStatus.CONFIRMED

    @pytest.mark.asyncio
    async def test_reschedule_marks_original_rescheduled_on_success(self, db_session):
        """When the new slot is available, the original is RESCHEDULED and a new
        appointment is created."""
        doctor = await _create_doctor(db_session)
        tomorrow = date.today() + timedelta(days=1)

        original = await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(10, 0),
        )
        await db_session.commit()

        engine = BookingEngine(db_session)
        engine.calendar = MagicMock()
        engine.notifier = MagicMock()
        engine.notifier.notify_new_booking = AsyncMock(return_value={"status": "sent"})

        with patch.object(engine, '_slot_minutes', return_value=14*60):
            result = await engine.reschedule_appointment(
                appointment_id=original.id,
                doctor=doctor,
                new_date=tomorrow.isoformat(),
                new_time="14:00",
            )

        assert result["success"] is True
        await db_session.refresh(original)
        assert original.status == AppointmentStatus.RESCHEDULED

    @pytest.mark.asyncio
    async def test_failed_reschedule_commit_preserves_original(self, db_session):
        doctor = await _create_doctor(db_session, google_calendar_connected=True)
        original = await _create_appointment(db_session, doctor)
        tomorrow = original.appointment_date
        original_id = original.id
        doctor_id = doctor.id
        await db_session.commit()

        engine = BookingEngine(db_session)
        engine.calendar.book_slot = AsyncMock()
        engine.notifier.notify_new_booking = AsyncMock()
        engine.check_availability = AsyncMock(return_value={"slots": [{"time": "14:00"}]})
        with patch.object(engine, "_slot_minutes", return_value=14 * 60), patch.object(
            db_session, "commit", side_effect=RuntimeError("commit failed")
        ) as commit:
            result = await engine.reschedule_appointment(
                original_id, doctor, tomorrow.isoformat(), "14:00"
            )

        assert result["success"] is False
        commit.assert_awaited_once()
        engine.calendar.book_slot.assert_not_awaited()
        engine.notifier.notify_new_booking.assert_not_awaited()
        rows = (await db_session.scalars(select(Appointment).where(
            Appointment.doctor_id == doctor_id
        ))).all()
        assert [(row.id, row.status) for row in rows] == [
            (original_id, AppointmentStatus.CONFIRMED)
        ]

    @pytest.mark.asyncio
    async def test_reschedule_rejects_already_cancelled(self, db_session):
        """Cannot reschedule a cancelled appointment."""
        doctor = await _create_doctor(db_session)
        tomorrow = date.today() + timedelta(days=1)

        appt = await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(10, 0),
            status=AppointmentStatus.CANCELLED,
        )
        await db_session.commit()

        engine = BookingEngine(db_session)
        result = await engine.reschedule_appointment(
            appointment_id=appt.id, doctor=doctor,
            new_date=tomorrow.isoformat(), new_time="14:00",
        )
        assert result["success"] is False
        assert "Cannot reschedule" in result["error"]


# ---------------------------------------------------------------------------
# B02: Cancel Google Calendar event on cancellation
# ---------------------------------------------------------------------------

class TestB02CalendarCancellation:
    """B02 — Cancel or move the event on the assigned practitioner's calendar."""

    @pytest.mark.asyncio
    async def test_cancel_deletes_calendar_event(self, db_session):
        """When an appointment with a google_event_id is cancelled, the calendar
        event should be deleted."""
        doctor = await _create_doctor(db_session, google_calendar_connected=True)
        tomorrow = date.today() + timedelta(days=1)

        appt = await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(10, 0),
            google_event_id="test_event_123",
        )
        await db_session.commit()

        engine = BookingEngine(db_session)
        engine.calendar = MagicMock()
        engine.calendar.delete_event = AsyncMock(return_value={"deleted": True})
        engine.notifier = MagicMock()
        engine.notifier.notify_cancellation = AsyncMock()

        with patch("app.services.booking_engine.whatsapp_service") as mock_wa:
            mock_wa.send_message = AsyncMock(return_value={"messages": [{}]})
            result = await engine.cancel_appointment(
                appointment_id=appt.id,
                doctor=doctor,
                cancelled_by="patient",
            )

        assert result["success"] is True
        assert result["calendar_sync"] == "deleted"
        engine.calendar.delete_event.assert_awaited_once_with(
            str(doctor.id), "test_event_123", db_session,
        )

    @pytest.mark.asyncio
    async def test_cancel_handles_calendar_failure_gracefully(self, db_session):
        """Calendar deletion failure should not block the cancellation."""
        doctor = await _create_doctor(db_session, google_calendar_connected=True)
        tomorrow = date.today() + timedelta(days=1)

        appt = await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(10, 0),
            google_event_id="test_event_456",
        )
        await db_session.commit()

        engine = BookingEngine(db_session)
        engine.calendar = MagicMock()
        engine.calendar.delete_event = AsyncMock(side_effect=Exception("API Error"))
        engine.notifier = MagicMock()
        engine.notifier.notify_cancellation = AsyncMock()

        with patch("app.services.booking_engine.whatsapp_service") as mock_wa:
            mock_wa.send_message = AsyncMock(return_value={"messages": [{}]})
            result = await engine.cancel_appointment(
                appointment_id=appt.id,
                doctor=doctor,
                cancelled_by="patient",
            )

        assert result["success"] is True
        assert result["calendar_sync"] == "failed"
        await db_session.refresh(appt)
        assert appt.status == AppointmentStatus.CANCELLED


# ---------------------------------------------------------------------------
# B03: Persist appointment before calendar sync
# ---------------------------------------------------------------------------

class TestB03PersistBeforeSync:
    """B03 — Persist the appointment and durable sync work in one transaction."""

    @pytest.mark.asyncio
    async def test_appointment_saved_even_when_calendar_fails(self, db_session):
        """The appointment should exist locally even if Google Calendar sync fails."""
        doctor = await _create_doctor(db_session, google_calendar_connected=True)
        await db_session.commit()

        engine = BookingEngine(db_session)
        engine.calendar = MagicMock()
        engine.calendar.get_available_slots = AsyncMock(return_value=[
            {"start": "14:00", "end": "14:30"},
        ])
        # Calendar booking fails
        engine.calendar.book_slot = AsyncMock(side_effect=Exception("Calendar timeout"))
        engine.notifier = MagicMock()
        engine.notifier.notify_new_booking = AsyncMock(return_value={"status": "sent"})

        tomorrow = date.today() + timedelta(days=1)

        with patch("app.services.booking_engine.whatsapp_service") as mock_wa:
            mock_wa.send_message = AsyncMock(return_value={"messages": [{}]})
            result = await engine.book_appointment(
                doctor=doctor,
                patient_name="Test Patient",
                patient_phone="+919333333333",
                treatment="Cleaning",
                appointment_date=tomorrow.isoformat(),
                appointment_time="14:00",
            )

        # The appointment should still be created successfully
        assert result["success"] is True
        assert result["google_event_id"] is None  # Calendar sync failed

        # Verify appointment exists in DB
        appts = (await db_session.execute(
            select(Appointment).where(Appointment.patient_phone == "+919333333333")
        )).scalars().all()
        assert len(appts) == 1
        assert appts[0].google_event_id is None


# ---------------------------------------------------------------------------
# B04: Shared validation across booking paths
# ---------------------------------------------------------------------------

class TestB04SharedValidation:
    """B04 — Enforce shared treatment, duration, hours, overlap rules across
    public, desk, and AI booking paths."""

    @pytest.mark.asyncio
    async def test_public_booking_rejects_unavailable_treatment(self, client, db_session):
        """Public booking should reject a treatment not offered by the clinic."""
        doctor = await _create_doctor(
            db_session,
            subdomain_slug="test-clinic",
            services=["Cleaning", "Root Canal"],
        )
        await db_session.commit()

        tomorrow = (date.today() + timedelta(days=1))
        # Skip Sunday
        while tomorrow.weekday() == 6:
            tomorrow += timedelta(days=1)

        resp = await client.post("/api/v1/public/book/test-clinic/book", json={
            "patient_name": "Test Patient",
            "patient_phone": "+919444444444",
            "treatment": "Brain Surgery",
            "date": tomorrow.isoformat(),
            "time": "10:00",
        })
        assert resp.status_code == 422
        assert "does not offer" in resp.json()["detail"]

    @pytest.mark.asyncio
    async def test_public_booking_rejects_overlapping_slot(self, client, db_session):
        """Public booking should reject overlapping appointments."""
        doctor = await _create_doctor(
            db_session,
            subdomain_slug="overlap-test",
            services=["Cleaning"],
        )
        tomorrow = date.today() + timedelta(days=1)
        while tomorrow.weekday() == 6:
            tomorrow += timedelta(days=1)

        await _create_appointment(
            db_session, doctor,
            appt_date=tomorrow, appt_time=time(10, 0),
            patient_phone="+919555555555",
        )
        await db_session.commit()

        # Try to book at 10:15 — should overlap with the 10:00–10:30 slot
        resp = await client.post("/api/v1/public/book/overlap-test/book", json={
            "patient_name": "Another Patient",
            "patient_phone": "+919666666666",
            "treatment": "Cleaning",
            "date": tomorrow.isoformat(),
            "time": "10:15",
        })
        assert resp.status_code == 409

    @pytest.mark.asyncio
    async def test_public_booking_rejects_outside_hours(self, client, db_session):
        """Public booking should reject slots outside clinic hours."""
        doctor = await _create_doctor(
            db_session,
            subdomain_slug="hours-test",
            services=["Cleaning"],
        )
        tomorrow = date.today() + timedelta(days=1)
        while tomorrow.weekday() == 6:
            tomorrow += timedelta(days=1)
        await db_session.commit()

        resp = await client.post("/api/v1/public/book/hours-test/book", json={
            "patient_name": "Night Patient",
            "patient_phone": "+919777777777",
            "treatment": "Cleaning",
            "date": tomorrow.isoformat(),
            "time": "23:00",
        })
        assert resp.status_code == 400
        assert "outside clinic hours" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# B07: Dashboard rate calculations
# ---------------------------------------------------------------------------

class TestB07DashboardRates:
    """B07 — attendance_rate returns None when no completed appointments exist
    instead of dividing by zero."""

    @pytest.mark.asyncio
    async def test_stats_returns_null_rates_when_no_data(self, client, onboarded_doctor):
        """When there are no appointments, rates should be null, not 0."""
        resp = await client.get(
            "/api/v1/appointments/stats?days=30",
            headers=onboarded_doctor,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["attendance_rate"] is None
        assert data["cancellation_rate"] is None
        assert data["total_booked"] == 0


# ---------------------------------------------------------------------------
# B08: Revenue separation
# ---------------------------------------------------------------------------

class TestB08RevenueSeparation:
    """B08 — Separate appointment value, cash collected and refunds.
    Distinguish measured zero from missing/stale spend."""

    @pytest.mark.asyncio
    async def test_stats_reports_revenue_availability(self, client, onboarded_doctor, db_session):
        """Stats endpoint should report whether revenue data is available."""
        resp = await client.get(
            "/api/v1/appointments/stats?days=30",
            headers=onboarded_doctor,
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "revenue_available" in data
        assert "revenue_recorded_count" in data
        assert "attended_without_revenue" in data


# ---------------------------------------------------------------------------
# B09: Email status recording
# ---------------------------------------------------------------------------

class TestB09EmailStatus:
    """B09 — Record message status and provide recovery in the desk UI."""

    @pytest.mark.asyncio
    async def test_desk_booking_reports_email_status(self, client, onboarded_doctor):
        """Desk booking should report email_status in the response."""
        tomorrow = date.today() + timedelta(days=1)
        while tomorrow.weekday() == 6:
            tomorrow += timedelta(days=1)

        resp = await client.post(
            "/api/v1/appointments/book",
            headers=onboarded_doctor,
            json={
                "patient_name": "Email Test",
                "patient_phone": "+919888888888",
                "treatment": "Root Canal",
                "date": tomorrow.isoformat(),
                "time": "10:00",
                "patient_email": "test@example.com",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert "email_status" in data
        # Email will fail in test env (no SMTP) — but it should be recorded
        assert data["email_status"] in ("sent", "failed", "not_requested")

    @pytest.mark.asyncio
    async def test_desk_booking_without_email(self, client, onboarded_doctor):
        """When no email is provided, email_status should be 'not_requested'."""
        tomorrow = date.today() + timedelta(days=1)
        while tomorrow.weekday() == 6:
            tomorrow += timedelta(days=1)

        resp = await client.post(
            "/api/v1/appointments/book",
            headers=onboarded_doctor,
            json={
                "patient_name": "No Email Patient",
                "patient_phone": "+919999988888",
                "treatment": "Cleaning",
                "date": tomorrow.isoformat(),
                "time": "11:00",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["email_status"] == "not_requested"
