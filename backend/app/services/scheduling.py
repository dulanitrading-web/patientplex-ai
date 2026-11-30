"""Per-clinician scheduling rules shared by every booking path.

A clinic (``Doctor`` account) can have several practitioners (``ClinicStaff``).
This module answers, for one practitioner and one date:

* which treatments they provide (treatment -> clinician routing),
* their working window (weekly schedule, falling back to clinic hours),
* their time off,
* which slots are free given their existing appointments,

and provides the concurrency guard used when a slot is written. All times are
wall-clock times in the clinic timezone (``settings.CLINIC_TIMEZONE``).

The public booking page, the dashboard, the bookings API and the AI receptionist
all go through these helpers so the rules cannot drift between paths.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, time, timedelta

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.clinic_staff import ClinicStaff, StaffRole
from app.models.conversation import STAFF_SLOT_INDEX, Appointment, AppointmentStatus
from app.services.reminder_service import appointment_datetime, clinic_tz

logger = logging.getLogger(__name__)

__all__ = [
    "BLOCKING_STATUSES", "CLINICIAN_ROLES", "SLOT_TAKEN_MESSAGE",
    "appointment_datetime", "clinic_tz", "clinic_now", "clinic_today",
    "clinician_display_name", "offers_treatment", "list_clinicians",
    "eligible_clinicians", "working_window", "time_off_blocks", "booked_intervals",
    "clinician_slots", "slot_error", "pick_clinician", "lock_schedule",
    "is_slot_conflict", "default_weekly_schedule", "minutes", "hhmm", "display_time",
]

# Appointments in these statuses no longer hold their slot.
_RELEASED_STATUSES = (AppointmentStatus.CANCELLED, AppointmentStatus.RESCHEDULED)
BLOCKING_STATUSES = tuple(s for s in AppointmentStatus if s not in _RELEASED_STATUSES)

# Roles that see patients. Assistants / front desk are staff but not bookable.
CLINICIAN_ROLES = (StaffRole.OWNER, StaffRole.DOCTOR, StaffRole.SPECIALIST, StaffRole.HYGIENIST)

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

SLOT_TAKEN_MESSAGE = "This time slot was just taken. Please choose another time."


# ─── Time helpers ───

def clinic_now() -> datetime:
    return datetime.now(clinic_tz())


def clinic_today() -> date:
    return clinic_now().date()


def minutes(value: str | time) -> int:
    """'HH:MM' or time -> minutes after midnight. Raises ValueError on bad input."""
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    hour, minute = value.strip().split(":")[:2]
    parsed = time(int(hour), int(minute))
    return parsed.hour * 60 + parsed.minute


def hhmm(total: int) -> str:
    h, m = divmod(total, 60)
    return f"{h:02d}:{m:02d}"


def display_time(total: int) -> str:
    h, m = divmod(total, 60)
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def default_weekly_schedule() -> dict:
    """Clinic default hours Monday–Saturday (Sunday closed)."""
    window = {"start": settings.CLINIC_DEFAULT_OPEN_TIME, "end": settings.CLINIC_DEFAULT_CLOSE_TIME}
    return {day: dict(window) for day in WEEKDAYS[:6]}


# ─── Clinicians and treatment routing ───

def _norm(value: str) -> str:
    return " ".join(value.split()).casefold()


def clinician_display_name(staff: ClinicStaff) -> str:
    name = (staff.full_name or "").strip()
    title = (staff.title or "").strip()
    # "Dr." and "Dr Smoke": compare without punctuation so titles are not doubled.
    bare_title = title.rstrip(".").casefold()
    bare_name = name.replace(".", "").casefold()
    if title and not (bare_name == bare_title or bare_name.startswith(bare_title + " ")):
        return f"{title} {name}"
    return name


def offers_treatment(staff: ClinicStaff, treatment: str) -> bool:
    return _norm(treatment) in {_norm(s) for s in (staff.services or []) if isinstance(s, str)}


async def list_clinicians(db: AsyncSession, doctor_id: uuid.UUID) -> list[ClinicStaff]:
    """Active, bookable practitioners of one clinic (tenant-scoped)."""
    result = await db.execute(
        select(ClinicStaff).where(
            ClinicStaff.doctor_id == doctor_id,
            ClinicStaff.is_active.is_(True),
            ClinicStaff.role.in_(CLINICIAN_ROLES),
        ).order_by(ClinicStaff.display_order, ClinicStaff.full_name)
    )
    return list(result.scalars().all())


def eligible_clinicians(clinicians: list[ClinicStaff], treatment: str | None) -> list[ClinicStaff]:
    """Who can perform ``treatment``.

    Clinicians who explicitly list the treatment win (braces -> orthodontist).
    Only when nobody lists it do generalists (no services configured) qualify.
    """
    if not treatment or not treatment.strip():
        return list(clinicians)
    specialists = [s for s in clinicians if offers_treatment(s, treatment)]
    if specialists:
        return specialists
    return [s for s in clinicians if not s.services]


# ─── Availability ───

def working_window(staff: ClinicStaff, day: date) -> tuple[int, int] | None:
    """(start, end) minutes for ``day`` or None when the clinician is off."""
    schedule = staff.weekly_schedule if staff.weekly_schedule is not None else default_weekly_schedule()
    entry = (schedule or {}).get(WEEKDAYS[day.weekday()])
    if not entry or not isinstance(entry, dict):
        return None
    try:
        start, end = minutes(entry["start"]), minutes(entry["end"])
    except (KeyError, ValueError, TypeError, AttributeError):
        logger.warning("Ignoring malformed schedule for staff %s", staff.id)
        return None
    return (start, end) if start < end else None


def time_off_blocks(staff: ClinicStaff, day: date) -> list[tuple[int, int]]:
    blocks: list[tuple[int, int]] = []
    for entry in staff.time_off or []:
        try:
            first = date.fromisoformat(entry["start_date"])
            last = date.fromisoformat(entry.get("end_date") or entry["start_date"])
            if not first <= day <= last:
                continue
            start = minutes(entry["start_time"]) if entry.get("start_time") else 0
            end = minutes(entry["end_time"]) if entry.get("end_time") else 24 * 60
        except (KeyError, ValueError, TypeError, AttributeError):
            logger.warning("Ignoring malformed time off for staff %s", staff.id)
            continue
        if start < end:
            blocks.append((start, end))
    return blocks


async def booked_intervals(
    db: AsyncSession, staff_id: uuid.UUID, day: date, exclude_id: uuid.UUID | None = None,
) -> list[tuple[int, int]]:
    query = select(Appointment).where(
        Appointment.staff_id == staff_id,
        Appointment.appointment_date == day,
        Appointment.status.in_(BLOCKING_STATUSES),
    )
    if exclude_id is not None:
        query = query.where(Appointment.id != exclude_id)
    rows = (await db.execute(query)).scalars().all()
    intervals = []
    for appt in rows:
        start = minutes(appt.appointment_time)
        intervals.append((start, start + (appt.duration_minutes or settings.SLOT_DURATION_MINUTES)))
    return intervals


def _overlaps(start: int, end: int, blocks: list[tuple[int, int]]) -> bool:
    return any(start < b_end and b_start < end for b_start, b_end in blocks)


def _duration(staff: ClinicStaff) -> int:
    return staff.slot_duration_minutes or settings.SLOT_DURATION_MINUTES


async def clinician_slots(
    db: AsyncSession,
    staff: ClinicStaff,
    day: date,
    *,
    extra_busy: list[tuple[int, int]] | None = None,
    exclude_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> list[dict]:
    """Slot grid for one clinician on one day (past slots today are omitted)."""
    window = working_window(staff, day)
    if window is None:
        return []
    duration = _duration(staff)
    blocked = time_off_blocks(staff, day)
    busy = blocked + await booked_intervals(db, staff.id, day, exclude_id) + list(extra_busy or [])
    now = (now or clinic_now()).astimezone(clinic_tz())
    cutoff = now.hour * 60 + now.minute if day == now.date() else -1
    if day < now.date():
        return []

    slots = []
    current, end = window
    while current + duration <= end:
        if current > cutoff and not _overlaps(current, current + duration, blocked):
            slots.append({
                "time": hhmm(current),
                "display": display_time(current),
                "available": not _overlaps(current, current + duration, busy),
                "staff_id": str(staff.id),
            })
        current += duration
    return slots


async def slot_error(
    db: AsyncSession,
    staff: ClinicStaff,
    day: date,
    start: int,
    *,
    extra_busy: list[tuple[int, int]] | None = None,
    exclude_id: uuid.UUID | None = None,
    allow_past: bool = False,
    now: datetime | None = None,
) -> tuple[str, str] | None:
    """Why ``staff`` cannot take a booking at ``day``/``start``; None if they can.

    Returns (error_code, human message).
    """
    duration = _duration(staff)
    end = start + duration
    name = clinician_display_name(staff)
    if not allow_past:
        now = (now or clinic_now()).astimezone(clinic_tz())
        if (day, start) <= (now.date(), now.hour * 60 + now.minute):
            return "past", "Cannot book a time in the past"
    window = working_window(staff, day)
    if window is None:
        return "outside_hours", f"{name} does not work on {WEEKDAYS[day.weekday()].title()}s"
    if start < window[0] or end > window[1]:
        return "outside_hours", f"Selected time is outside {name}'s working hours ({hhmm(window[0])}–{hhmm(window[1])})"
    if _overlaps(start, end, time_off_blocks(staff, day)):
        return "time_off", f"{name} is on leave at the selected time"
    if _overlaps(start, end, list(extra_busy or [])):
        return "slot_taken", f"{name} is busy at the selected time"
    if _overlaps(start, end, await booked_intervals(db, staff.id, day, exclude_id)):
        return "slot_taken", f"{name} already has an appointment at the selected time"
    return None


async def pick_clinician(
    db: AsyncSession, candidates: list[ClinicStaff], day: date, start: int, *,
    exclude_id: uuid.UUID | None = None, allow_past: bool = False,
) -> ClinicStaff | None:
    """First eligible clinician free at the slot, least-booked first."""
    ranked = []
    for staff in candidates:
        if await slot_error(db, staff, day, start, exclude_id=exclude_id, allow_past=allow_past) is None:
            load = len(await booked_intervals(db, staff.id, day))
            ranked.append((load, staff.display_order or 0, staff.full_name or "", staff))
    ranked.sort(key=lambda item: item[:3])
    return ranked[0][3] if ranked else None


# ─── Concurrency ───

async def lock_schedule(db: AsyncSession, key: uuid.UUID) -> None:
    """Serialize check-then-insert for one calendar (clinician or clinic).

    On PostgreSQL this takes a transaction-scoped advisory lock, so overlapping
    bookings with *different* start times are also serialized. The partial unique
    index on (staff_id, date, time) is the hard guarantee for identical slots on
    every database, including SQLite in tests.
    """
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # pragma: no cover - mocked sessions
        return
    if dialect == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"schedule:{key}"},
        )


def is_slot_conflict(exc: BaseException) -> bool:
    """True when ``exc`` is the active-slot unique index rejecting a double booking."""
    if not isinstance(exc, IntegrityError):
        return False
    message = str(getattr(exc, "orig", exc))
    return STAFF_SLOT_INDEX in message or (
        "UNIQUE constraint failed" in message and "appointments.staff_id" in message
    )
