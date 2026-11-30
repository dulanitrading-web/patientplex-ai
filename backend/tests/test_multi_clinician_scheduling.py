"""Multi-clinician scheduling: a clinic with six synthetic clinicians.

Covers treatment -> clinician routing (braces -> orthodontist, smile design ->
cosmetic dentist), per-clinician working hours and time off, concurrent
bookings of the same clinician/slot (DB unique index), reschedule, cancel,
Google Calendar failure handling (all calendar calls mocked), clinic timezone
and two-clinic isolation. All data is synthetic.
"""

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.models.clinic_staff import ClinicStaff, StaffRole
from app.models.conversation import Appointment, AppointmentStatus
from app.models.doctor import Doctor
from app.services import scheduling
from app.services.booking_engine import BookingEngine
from app.services.google_calendar import GoogleCalendarService
from app.services.scheduling import clinic_today, is_slot_conflict

WEEK = {d: {"start": "09:00", "end": "18:00"} for d in
        ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday")}

CLINICIANS = [
    # name, specialty, services, schedule, slot minutes
    ("Asha Rao", "General Dentist", ["Cleaning", "Consultation", "Fillings"], WEEK, 30),
    ("Vikram Mehta", "Orthodontist", ["Braces", "Aligners"],
     {d: {"start": "10:00", "end": "16:00"} for d in ("monday", "wednesday", "friday")}, 30),
    ("Neha Kapoor", "Cosmetic Dentist", ["Smile Design", "Teeth Whitening", "Veneers"],
     {d: {"start": "11:00", "end": "19:00"} for d in ("monday", "tuesday", "wednesday", "thursday", "friday")}, 30),
    ("Arjun Iyer", "Endodontist", ["Root Canal"],
     {d: {"start": "09:00", "end": "17:00"} for d in ("monday", "tuesday", "wednesday", "thursday", "friday")}, 30),
    ("Priya Singh", "Oral Surgeon", ["Extraction", "Dental Implants"],
     {d: {"start": "09:00", "end": "13:00"} for d in ("tuesday", "thursday")}, 30),
    ("Kabir Shah", "Pediatric Dentist", ["Kids Dentistry", "Cleaning"],
     {d: {"start": "09:00", "end": "14:00"} for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday")}, 45),
]


def _next_monday() -> date:
    day = clinic_today() + timedelta(days=2)
    while day.weekday() != 0:
        day += timedelta(days=1)
    return day


MONDAY = _next_monday()
TUESDAY = MONDAY + timedelta(days=1)


async def _make_clinic(client, db_session, label: str) -> dict:
    email = f"sched-{label}-{uuid.uuid4().hex[:8]}@clinic.example"
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": f"Dr. Owner {label.upper()}", "email": email,
        "phone": "+919800000000", "password": "SyntheticPass123!",
    })
    assert resp.status_code == 201, resp.text
    headers = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    doctor = await db_session.get(Doctor, uuid.UUID(me["id"]))
    doctor.subdomain_slug = f"sched-{label}-{uuid.uuid4().hex[:6]}"
    doctor.clinic_name = f"Synthetic Smiles {label.upper()}"
    doctor.services = ["Consultation"]
    await db_session.commit()

    staff = {}
    for name, specialty, services, schedule, slot in CLINICIANS:
        resp = await client.post("/api/v1/staff/", headers=headers, json={
            "full_name": name, "specialty": specialty, "services": services,
            "weekly_schedule": schedule, "slot_duration_minutes": slot,
        })
        assert resp.status_code == 200, resp.text
        staff[specialty] = resp.json()["staff"]["id"]
    # Front desk is staff but must never be routed patients.
    resp = await client.post("/api/v1/staff/", headers=headers, json={
        "full_name": "Front Desk", "specialty": "Reception", "role": "ASSISTANT",
        "services": ["Braces", "Cleaning"],
    })
    staff["Reception"] = resp.json()["staff"]["id"]
    return {"headers": headers, "doctor_id": doctor.id, "slug": doctor.subdomain_slug, "staff": staff}


@pytest_asyncio.fixture
async def clinic(client, db_session):
    return await _make_clinic(client, db_session, "a")


def _book(slug_clinic, treatment, day, at, **extra):
    body = {"patient_name": f"Patient {uuid.uuid4().hex[:4]}",
            "patient_phone": f"+9198{uuid.uuid4().int % 10**8:08d}",
            "treatment": treatment, "date": day.isoformat(), "time": at}
    body.update(extra)
    return f"/api/v1/public/book/{slug_clinic['slug']}/book", body


async def _public_book(client, clinic, treatment, day, at, **extra):
    url, body = _book(clinic, treatment, day, at, **extra)
    return await client.post(url, json=body)


# ─── Routing ───

async def test_profile_lists_bookable_clinicians_and_their_services(client, clinic):
    data = (await client.get(f"/api/v1/public/book/{clinic['slug']}")).json()
    names = {c["name"] for c in data["clinicians"]}
    assert len(data["clinicians"]) == 6
    assert "Dr. Vikram Mehta" in names and "Front Desk" not in " ".join(names)
    assert {"Braces", "Smile Design", "Root Canal", "Consultation"} <= set(data["services"])
    assert all("phone" not in c and "email" not in c for c in data["clinicians"])


async def test_braces_routes_to_orthodontist_and_smile_design_to_cosmetic(client, clinic):
    ortho, cosmetic = clinic["staff"]["Orthodontist"], clinic["staff"]["Cosmetic Dentist"]

    avail = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                              params={"date": MONDAY.isoformat(), "treatment": "braces"})).json()
    assert [c["id"] for c in avail["clinicians"]] == [ortho]
    assert avail["slots"][0]["time"] == "10:00" and avail["slots"][-1]["time"] == "15:30"
    assert all(s["staff_ids"] == [ortho] for s in avail["slots"])

    avail = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                              params={"date": MONDAY.isoformat(), "treatment": "Smile Design"})).json()
    assert [c["id"] for c in avail["clinicians"]] == [cosmetic]
    assert avail["slots"][0]["time"] == "11:00"

    braces = await _public_book(client, clinic, "Braces", MONDAY, "11:00")
    smile = await _public_book(client, clinic, "Smile Design", MONDAY, "11:00")
    assert braces.status_code == 200, braces.text
    assert smile.status_code == 200, smile.text
    assert braces.json()["appointment"]["staff_id"] == ortho
    assert braces.json()["appointment"]["doctor_name"] == "Dr. Vikram Mehta"
    assert smile.json()["appointment"]["staff_id"] == cosmetic


async def test_choosing_a_clinician_who_does_not_provide_the_treatment_is_refused(client, clinic):
    resp = await _public_book(client, clinic, "Braces", MONDAY, "11:00",
                              staff_id=clinic["staff"]["Cosmetic Dentist"])
    assert resp.status_code == 422
    resp = await _public_book(client, clinic, "Braces", MONDAY, "11:00",
                              staff_id=clinic["staff"]["Reception"])
    assert resp.status_code == 404  # front desk is not bookable


async def test_engine_and_dashboard_route_by_treatment(client, clinic, db_session):
    resp = await client.post("/api/v1/bookings/book", headers=clinic["headers"], json={
        "patient_name": "Engine Patient", "patient_phone": "+919811100001",
        "treatment": "Root Canal", "date": MONDAY.isoformat(), "time": "09:00",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["staff_id"] == clinic["staff"]["Endodontist"]

    resp = await client.post("/api/v1/appointments/book", headers=clinic["headers"], json={
        "patient_name": "Desk Patient", "patient_phone": "+919811100002",
        "treatment": "Veneers", "date": MONDAY.isoformat(), "time": "12:00",
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["appointment"]["staff_id"] == clinic["staff"]["Cosmetic Dentist"]

    route = (await client.get("/api/v1/staff/route", headers=clinic["headers"],
                              params={"treatment": "Braces", "date": MONDAY.isoformat()})).json()
    assert [o["staff_id"] for o in route["options"]] == [clinic["staff"]["Orthodontist"]]
    assert route["options"][0]["first_available"] == "10:00"


# ─── Overlap per clinician ───

async def test_two_doctors_same_time_ok_one_doctor_cannot_be_double_booked(client, clinic, db_session):
    assert (await _public_book(client, clinic, "Braces", MONDAY, "12:00")).status_code == 200
    assert (await _public_book(client, clinic, "Root Canal", MONDAY, "12:00")).status_code == 200
    again = await _public_book(client, clinic, "Braces", MONDAY, "12:00")
    assert again.status_code == 409
    overlap = await _public_book(client, clinic, "Aligners", MONDAY, "12:15")
    assert overlap.status_code == 409

    # Cleaning is offered by two clinicians: both get a 10:00 patient, a third is refused.
    first = await _public_book(client, clinic, "Cleaning", MONDAY, "10:00")
    second = await _public_book(client, clinic, "Cleaning", MONDAY, "10:00")
    third = await _public_book(client, clinic, "Cleaning", MONDAY, "10:00")
    assert first.status_code == second.status_code == 200
    assert {first.json()["appointment"]["staff_id"], second.json()["appointment"]["staff_id"]} == {
        clinic["staff"]["General Dentist"], clinic["staff"]["Pediatric Dentist"]}
    assert third.status_code == 409

    avail = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                              params={"date": MONDAY.isoformat(), "treatment": "Braces"})).json()
    noon = next(s for s in avail["slots"] if s["time"] == "12:00")
    assert noon["available"] is False


# ─── Working hours ───

async def test_working_hours_boundaries_and_days_off(client, clinic):
    before = await _public_book(client, clinic, "Braces", MONDAY, "09:30")
    assert before.status_code == 400 and "working hours" in before.json()["detail"]
    last = await _public_book(client, clinic, "Braces", MONDAY, "15:30")
    assert last.status_code == 200
    overrun = await _public_book(client, clinic, "Braces", MONDAY, "15:45")
    assert overrun.status_code == 400

    # Orthodontist does not work Tuesdays; the oral surgeon only Tue/Thu mornings.
    tue = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                            params={"date": TUESDAY.isoformat(), "treatment": "Braces"})).json()
    assert tue["slots"] == []
    assert (await _public_book(client, clinic, "Braces", TUESDAY, "11:00")).status_code == 400
    mon = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                            params={"date": MONDAY.isoformat(), "treatment": "Extraction"})).json()
    assert mon["slots"] == []

    # 45-minute slots for the pediatric dentist end exactly at close (09:00..13:15).
    kids = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                             params={"date": MONDAY.isoformat(), "treatment": "Kids Dentistry"})).json()
    assert [s["time"] for s in kids["slots"]][-1] == "12:45"


async def test_staff_created_without_schedule_gets_clinic_default_hours(client, clinic):
    resp = await client.post("/api/v1/staff/", headers=clinic["headers"], json={
        "full_name": "Visiting Periodontist", "specialty": "Periodontist", "services": ["Gum Treatment"],
    })
    assert resp.status_code == 200
    staff_id = resp.json()["staff"]["id"]
    assert resp.json()["staff"]["weekly_schedule"]["monday"] == {"start": "09:00", "end": "20:00"}
    slots = (await client.get(f"/api/v1/staff/{staff_id}/availability", headers=clinic["headers"],
                              params={"date": MONDAY.isoformat()})).json()
    assert slots["total"] > 0


# ─── Time off ───

async def test_time_off_blocks_slots_and_bookings(client, clinic):
    cosmetic = clinic["staff"]["Cosmetic Dentist"]
    bad = await client.put(f"/api/v1/staff/{cosmetic}", headers=clinic["headers"], json={
        "time_off": [{"start_date": MONDAY.isoformat(), "start_time": "15:00", "end_time": "13:00"}],
    })
    assert bad.status_code == 422

    resp = await client.put(f"/api/v1/staff/{cosmetic}", headers=clinic["headers"], json={
        "time_off": [
            {"start_date": MONDAY.isoformat(), "start_time": "13:00", "end_time": "15:00", "reason": "Conference"},
            {"start_date": TUESDAY.isoformat(), "end_date": (TUESDAY + timedelta(days=1)).isoformat()},
        ],
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["staff"]["time_off"][0]["reason"] == "Conference"

    avail = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                              params={"date": MONDAY.isoformat(), "treatment": "Smile Design"})).json()
    times = {s["time"] for s in avail["slots"]}
    assert "12:30" in times and "15:00" in times
    assert not times & {"13:00", "13:30", "14:00", "14:30"}

    blocked = await _public_book(client, clinic, "Smile Design", MONDAY, "13:30")
    assert blocked.status_code == 409 and "leave" in blocked.json()["detail"]
    straddle = await _public_book(client, clinic, "Smile Design", MONDAY, "12:45")
    assert straddle.status_code == 409

    whole_day = (await client.get(f"/api/v1/public/book/{clinic['slug']}/availability",
                                  params={"date": TUESDAY.isoformat(), "treatment": "Smile Design"})).json()
    assert whole_day["slots"] == []
    desk = await client.post("/api/v1/appointments/book", headers=clinic["headers"], json={
        "patient_name": "Desk", "patient_phone": "+919811100003", "treatment": "Veneers",
        "date": TUESDAY.isoformat(), "time": "12:00", "staff_id": cosmetic,
    })
    assert desk.status_code == 409


# ─── Competing bookings (DB constraint) ───

@pytest_asyncio.fixture
async def file_engine(tmp_path):
    """A file-backed SQLite engine so two sessions really run concurrently."""
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'race.db'}", connect_args={"timeout": 15})

    @event.listens_for(eng.sync_engine, "connect")
    def _pragma(dbapi_conn, _):
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


async def _seed_race_clinic(factory) -> tuple[uuid.UUID, uuid.UUID]:
    async with factory() as s:
        doctor = Doctor(full_name="Race Owner", email=f"race-{uuid.uuid4().hex[:6]}@clinic.example",
                        phone="+919800000001", password_hash="x", clinic_name="Race Clinic")
        s.add(doctor)
        await s.flush()
        staff = ClinicStaff(doctor_id=doctor.id, full_name="Vikram Mehta", specialty="Orthodontist",
                            role=StaffRole.DOCTOR, services=["Braces"], weekly_schedule=WEEK)
        s.add(staff)
        await s.commit()
        return doctor.id, staff.id


async def _race(factory, doctor_id, staff_id, barrier_wrap: bool):
    real_slot_error = scheduling.slot_error
    arrived, release = [], asyncio.Event()

    async def slot_error_then_wait(*args, **kwargs):
        # Both requests pass the application-level check before either inserts:
        # exactly the race window a check-then-insert has without a constraint.
        result = await real_slot_error(*args, **kwargs)
        arrived.append(1)
        if len(arrived) == 2:
            release.set()
        await asyncio.wait_for(release.wait(), 10)
        return result

    async def attempt(n):
        async with factory() as s:
            doctor = await s.get(Doctor, doctor_id)
            engine = BookingEngine(s)
            engine.notifier.notify_new_booking = AsyncMock(return_value={"status": "sent"})
            return await engine.book_appointment(
                doctor, f"Racer {n}", f"+91990000000{n}", "Braces", MONDAY.isoformat(), "11:00",
                source="dashboard", staff_id=staff_id,
            )

    with patch("app.services.booking_engine.whatsapp_service") as wa:
        wa.send_message = AsyncMock(return_value={"messages": [{}]})
        wa.send_template_message = AsyncMock(return_value={"messages": [{}]})
        if barrier_wrap:
            with patch("app.services.booking_engine.slot_error", slot_error_then_wait):
                return await asyncio.gather(attempt(1), attempt(2))
        return await asyncio.gather(attempt(1), attempt(2))


async def test_concurrent_requests_cannot_book_same_clinician_slot(file_engine):
    factory = async_sessionmaker(file_engine, class_=AsyncSession, expire_on_commit=False)
    doctor_id, staff_id = await _seed_race_clinic(factory)

    results = await _race(factory, doctor_id, staff_id, barrier_wrap=True)
    winners = [r for r in results if r["success"]]
    losers = [r for r in results if not r["success"]]
    assert len(winners) == 1 and len(losers) == 1
    assert losers[0]["error_code"] == "slot_taken"
    assert "just taken" in losers[0]["error"]

    async with factory() as s:
        rows = (await s.execute(select(Appointment).where(Appointment.staff_id == staff_id))).scalars().all()
    assert len(rows) == 1 and rows[0].status == AppointmentStatus.CONFIRMED


async def test_plain_concurrent_gather_yields_exactly_one_booking(file_engine):
    factory = async_sessionmaker(file_engine, class_=AsyncSession, expire_on_commit=False)
    doctor_id, staff_id = await _seed_race_clinic(factory)
    results = await _race(factory, doctor_id, staff_id, barrier_wrap=False)
    assert sorted(r["success"] for r in results) == [False, True]


async def test_unique_index_allows_rebooking_after_cancel_and_other_clinicians(db_session):
    doctor = Doctor(full_name="Idx Owner", email=f"idx-{uuid.uuid4().hex[:6]}@clinic.example",
                    phone="+919800000002", password_hash="x")
    db_session.add(doctor)
    await db_session.flush()
    a = ClinicStaff(doctor_id=doctor.id, full_name="A", specialty="x", services=["X"])
    b = ClinicStaff(doctor_id=doctor.id, full_name="B", specialty="x", services=["X"])
    db_session.add_all([a, b])
    await db_session.flush()

    def appt(staff, status=AppointmentStatus.CONFIRMED):
        return Appointment(doctor_id=doctor.id, staff_id=staff.id, patient_name="P", patient_phone="1",
                           treatment="X", appointment_date=MONDAY, appointment_time=datetime(2030, 1, 1, 10).time(),
                           status=status)

    db_session.add_all([appt(a, AppointmentStatus.CANCELLED), appt(a, AppointmentStatus.RESCHEDULED), appt(a), appt(b)])
    await db_session.commit()
    db_session.add(appt(a, AppointmentStatus.REMINDED))
    with pytest.raises(IntegrityError) as exc:
        await db_session.commit()
    assert is_slot_conflict(exc.value)
    await db_session.rollback()


def test_postgres_unique_violation_is_recognised_as_slot_conflict():
    class Orig(Exception):
        pass
    err = IntegrityError("INSERT", {}, Orig(
        'duplicate key value violates unique constraint "uq_appointments_staff_active_slot"'))
    assert is_slot_conflict(err)
    other = IntegrityError("INSERT", {}, Orig('violates foreign key constraint "fk_doctor"'))
    assert not is_slot_conflict(other)


# ─── Reschedule & cancel ───

async def test_reschedule_stays_with_clinician_and_respects_their_rules(client, clinic, db_session):
    ortho = clinic["staff"]["Orthodontist"]
    first = (await _public_book(client, clinic, "Braces", MONDAY, "10:00")).json()["appointment"]
    blocker = await _public_book(client, clinic, "Braces", MONDAY, "11:00")
    assert blocker.status_code == 200

    taken = await client.post(f"/api/v1/bookings/{first['id']}/reschedule", headers=clinic["headers"],
                              json={"new_date": MONDAY.isoformat(), "new_time": "11:00"})
    assert taken.status_code == 409
    wrong_doctor = await client.post(f"/api/v1/bookings/{first['id']}/reschedule", headers=clinic["headers"],
                                     json={"new_date": MONDAY.isoformat(), "new_time": "12:00",
                                           "staff_id": clinic["staff"]["Cosmetic Dentist"]})
    assert wrong_doctor.status_code == 422
    day_off = await client.post(f"/api/v1/bookings/{first['id']}/reschedule", headers=clinic["headers"],
                                json={"new_date": TUESDAY.isoformat(), "new_time": "11:00"})
    assert day_off.status_code == 400

    with patch("app.services.booking_engine.whatsapp_service") as wa:
        wa.send_message = AsyncMock(return_value={"messages": [{}]})
        wa.send_template_message = AsyncMock(return_value={"messages": [{}]})
        moved = await client.post(f"/api/v1/bookings/{first['id']}/reschedule", headers=clinic["headers"],
                                  json={"new_date": MONDAY.isoformat(), "new_time": "10:30"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["staff_id"] == ortho

    db_session.expire_all()
    original = await db_session.get(Appointment, uuid.UUID(first["id"]))
    assert original.status == AppointmentStatus.RESCHEDULED
    # The old 10:00 slot is free again for a new patient.
    assert (await _public_book(client, clinic, "Braces", MONDAY, "10:00")).status_code == 200


async def test_reschedule_into_the_same_slot_of_another_free_clinician(client, clinic, db_session):
    first = (await _public_book(client, clinic, "Cleaning", MONDAY, "10:00",
                                staff_id=clinic["staff"]["General Dentist"])).json()["appointment"]
    with patch("app.services.booking_engine.whatsapp_service") as wa:
        wa.send_message = AsyncMock(return_value={"messages": [{}]})
        wa.send_template_message = AsyncMock(return_value={"messages": [{}]})
        moved = await client.post(f"/api/v1/bookings/{first['id']}/reschedule", headers=clinic["headers"], json={
            "new_date": MONDAY.isoformat(), "new_time": "10:00", "staff_id": clinic["staff"]["Pediatric Dentist"]})
    assert moved.status_code == 200, moved.text
    assert moved.json()["staff_id"] == clinic["staff"]["Pediatric Dentist"]


async def test_cancel_frees_the_clinician_slot(client, clinic, db_session):
    booked = (await _public_book(client, clinic, "Braces", MONDAY, "14:00")).json()["appointment"]
    assert (await _public_book(client, clinic, "Braces", MONDAY, "14:00")).status_code == 409
    with patch("app.services.booking_engine.whatsapp_service") as wa:
        wa.send_message = AsyncMock(return_value={"messages": [{}]})
        resp = await client.post(f"/api/v1/bookings/{booked['id']}/cancel", headers=clinic["headers"])
    assert resp.status_code == 200 and resp.json()["staff_id"] == clinic["staff"]["Orthodontist"]
    again = await client.post(f"/api/v1/bookings/{booked['id']}/cancel", headers=clinic["headers"])
    assert again.status_code == 400
    assert (await _public_book(client, clinic, "Braces", MONDAY, "14:00")).status_code == 200


# ─── Google Calendar failure handling (mocked) ───

async def _connect_calendars(db_session, clinic):
    doctor = await db_session.get(Doctor, clinic["doctor_id"])
    doctor.google_calendar_connected = True
    doctor.google_calendar_token = {"token": "synthetic"}
    ortho = await db_session.get(ClinicStaff, uuid.UUID(clinic["staff"]["Orthodontist"]))
    ortho.google_calendar_connected = True
    ortho.google_calendar_id = "ortho-calendar@example.test"
    await db_session.commit()


async def test_calendar_failure_keeps_booking_and_surfaces_status(client, clinic, db_session):
    await _connect_calendars(db_session, clinic)
    with patch.object(GoogleCalendarService, "get_busy_periods", AsyncMock(return_value=[])), \
         patch.object(GoogleCalendarService, "book_slot", AsyncMock(side_effect=RuntimeError("Google 503"))):
        resp = await _public_book(client, clinic, "Braces", MONDAY, "10:00")
    assert resp.status_code == 200, resp.text
    assert resp.json()["calendar_sync"] == "failed"
    appt_id = resp.json()["appointment"]["id"]

    listing = (await client.get("/api/v1/appointments/", headers=clinic["headers"])).json()["appointments"]
    row = next(a for a in listing if a["id"] == appt_id)
    assert row["calendar_sync_status"] == "failed"
    assert row["staff_name"] == "Vikram Mehta"

    book_slot = AsyncMock(return_value={"event_id": "evt-ortho-1"})
    with patch.object(GoogleCalendarService, "book_slot", book_slot):
        retry = await client.post(f"/api/v1/bookings/{appt_id}/calendar-sync", headers=clinic["headers"])
    assert retry.status_code == 200
    assert retry.json()["calendar_sync"] == "synced" and retry.json()["google_event_id"] == "evt-ortho-1"
    kwargs = book_slot.await_args.kwargs
    assert kwargs["calendar_id"] == "ortho-calendar@example.test"
    assert kwargs["practitioner_name"] == "Dr. Vikram Mehta"
    slot_start = book_slot.await_args.args[1]
    assert slot_start.utcoffset() == timedelta(hours=5, minutes=30)  # clinic timezone, not server/UTC

    # Cancel with a failing calendar delete: cancelled locally, delete_failed surfaced, retry clears it.
    with patch.object(GoogleCalendarService, "delete_event", AsyncMock(side_effect=RuntimeError("offline"))), \
         patch("app.services.booking_engine.whatsapp_service") as wa:
        wa.send_message = AsyncMock(return_value={"messages": [{}]})
        cancel = await client.post(f"/api/v1/bookings/{appt_id}/cancel", headers=clinic["headers"])
    assert cancel.json()["calendar_sync"] == "failed"
    db_session.expire_all()
    appt = await db_session.get(Appointment, uuid.UUID(appt_id))
    assert appt.status == AppointmentStatus.CANCELLED and appt.calendar_sync_status == "delete_failed"
    delete = AsyncMock(return_value={"deleted": True})
    with patch.object(GoogleCalendarService, "delete_event", delete):
        retry = await client.post(f"/api/v1/bookings/{appt_id}/calendar-sync", headers=clinic["headers"])
    assert retry.json()["calendar_sync"] == "cancelled"
    assert delete.await_args.kwargs["calendar_id"] == "ortho-calendar@example.test"


async def test_clinician_calendar_busy_blocks_slots_and_unreadable_calendar_fails_closed(client, clinic, db_session):
    await _connect_calendars(db_session, clinic)
    from app.services.scheduling import clinic_tz
    busy = [(datetime.combine(MONDAY, datetime.min.time().replace(hour=12), tzinfo=clinic_tz()),
             datetime.combine(MONDAY, datetime.min.time().replace(hour=13), tzinfo=clinic_tz()))]
    url = f"/api/v1/public/book/{clinic['slug']}/availability"
    with patch.object(GoogleCalendarService, "get_busy_periods", AsyncMock(return_value=busy)):
        slots = (await client.get(url, params={"date": MONDAY.isoformat(), "treatment": "Braces"})).json()["slots"]
        assert {s["time"]: s["available"] for s in slots}["12:30"] is False
        assert {s["time"]: s["available"] for s in slots}["13:00"] is True
        assert (await _public_book(client, clinic, "Braces", MONDAY, "12:00")).status_code == 409
    with patch.object(GoogleCalendarService, "get_busy_periods", AsyncMock(side_effect=RuntimeError("401"))):
        slots = (await client.get(url, params={"date": MONDAY.isoformat(), "treatment": "Braces"})).json()["slots"]
        assert slots == []
        assert (await _public_book(client, clinic, "Braces", MONDAY, "13:00")).status_code == 503


# ─── Clinic timezone ───

def test_slot_minutes_and_now_follow_clinic_timezone(monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "CLINIC_TIMEZONE", "Asia/Dubai")
    assert BookingEngine._slot_minutes({"start": "2030-01-01T06:00:00+00:00"}) == 600
    monkeypatch.setattr(settings, "CLINIC_TIMEZONE", "Asia/Kolkata")
    assert BookingEngine._slot_minutes({"start": "2030-01-01T04:30:00+00:00"}) == 600


async def test_past_slots_today_hidden_in_clinic_time(db_session):
    staff = ClinicStaff(id=uuid.uuid4(), doctor_id=uuid.uuid4(), full_name="T", specialty="x",
                        weekly_schedule={d: {"start": "09:00", "end": "18:00"} for d in
                                         ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")})
    # 05:00 UTC is 10:30 in Kolkata: the 10:00 and 10:30 slots are gone, 11:00 is first.
    now = datetime(2030, 1, 7, 5, 0, tzinfo=timezone.utc)
    slots = await scheduling.clinician_slots(db_session, staff, date(2030, 1, 7), now=now)
    assert slots[0]["time"] == "11:00"
    problem = await scheduling.slot_error(db_session, staff, date(2030, 1, 7), 10 * 60 + 30, now=now)
    assert problem[0] == "past"


# ─── Two-clinic isolation ───

async def test_two_clinics_cannot_use_each_others_clinicians(client, clinic, db_session):
    other = await _make_clinic(client, db_session, "b")
    b_ortho = other["staff"]["Orthodontist"]

    profile = (await client.get(f"/api/v1/public/book/{clinic['slug']}")).json()
    assert b_ortho not in {c["id"] for c in profile["clinicians"]}

    assert (await _public_book(client, clinic, "Braces", MONDAY, "10:00", staff_id=b_ortho)).status_code == 404
    resp = await client.post("/api/v1/bookings/book", headers=clinic["headers"], json={
        "patient_name": "X", "patient_phone": "+919811100009", "treatment": "Braces",
        "date": MONDAY.isoformat(), "time": "10:00", "staff_id": b_ortho})
    assert resp.status_code == 404
    resp = await client.post("/api/v1/appointments/book", headers=clinic["headers"], json={
        "patient_name": "X", "patient_phone": "+919811100009", "treatment": "Braces",
        "date": MONDAY.isoformat(), "time": "10:00", "staff_id": b_ortho})
    assert resp.status_code == 404
    assert (await client.get(f"/api/v1/staff/{b_ortho}/availability", headers=clinic["headers"],
                             params={"date": MONDAY.isoformat()})).status_code == 404
    assert (await client.put(f"/api/v1/staff/{b_ortho}", headers=clinic["headers"],
                             json={"time_off": []})).status_code == 404

    # Same time in both clinics is fine: each orthodontist has their own calendar.
    a = await _public_book(client, clinic, "Braces", MONDAY, "10:00")
    b = await _public_book(client, other, "Braces", MONDAY, "10:00")
    assert a.status_code == b.status_code == 200
    assert b.json()["appointment"]["staff_id"] == b_ortho
    route = (await client.get("/api/v1/staff/route", headers=clinic["headers"],
                              params={"treatment": "Braces", "date": MONDAY.isoformat()})).json()
    assert b_ortho not in {o["staff_id"] for o in route["options"]}


def test_clinician_display_name_does_not_double_title():
    from app.models.clinic_staff import ClinicStaff
    from app.services.scheduling import clinician_display_name

    assert clinician_display_name(ClinicStaff(full_name="Dr Smoke", title="Dr.")) == "Dr Smoke"
    assert clinician_display_name(ClinicStaff(full_name="Dr. Rao", title="Dr.")) == "Dr. Rao"
    assert clinician_display_name(ClinicStaff(full_name="Drishti Rao", title="Dr.")) == "Dr. Drishti Rao"
    assert clinician_display_name(ClinicStaff(full_name="Asha Rao", title="Dr.")) == "Dr. Asha Rao"
