"""Patient record linking across the journey.

Leads, manual bookings, AI bookings and appointment outcomes all refer to the
same person by phone number. These helpers keep one ``Patient`` row per
clinic and phone, and keep its visit / no-show / revenue aggregates in step
with appointment status changes.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import Appointment, AppointmentStatus
from app.models.patient import Patient

logger = logging.getLogger(__name__)

_DIGITS = re.compile(r"\D")


def normalize_phone(raw: str | None, default_country: str = "91") -> str | None:
    """Return an E.164-style phone (``+<digits>``) or None if it is not a phone.

    10-digit numbers are treated as Indian numbers; a leading trunk ``0`` is
    dropped. Anything outside 10-15 digits is rejected.
    """
    if raw is None:
        return None
    raw = str(raw).strip()
    digits = _DIGITS.sub("", raw)
    if raw.startswith("00") and len(digits) >= 13:  # international "00" prefix
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"+{default_country}{digits}"
    if 11 <= len(digits) <= 15:
        return f"+{digits}"
    return None


def same_number(a: str | None, b: str | None) -> bool:
    da, db_ = _DIGITS.sub("", a or ""), _DIGITS.sub("", b or "")
    return len(da) >= 10 and len(db_) >= 10 and da[-10:] == db_[-10:]


def mask_phone(phone: str | None) -> str:
    """Last four digits only, for logs."""
    digits = _DIGITS.sub("", phone or "")
    return f"***{digits[-4:]}" if digits else "-"


async def find_patient(db: AsyncSession, doctor_id: uuid.UUID, phone: str | None) -> Patient | None:
    """Find the clinic's patient for a phone, tolerating legacy formatting."""
    normalized = normalize_phone(phone)
    if normalized is None:
        return None
    patient = await db.scalar(
        select(Patient).where(and_(Patient.doctor_id == doctor_id, Patient.phone == normalized)).limit(1)
    )
    if patient is not None:
        return patient
    # Legacy rows saved before normalisation (e.g. "9876543210", "91 98765 43210").
    last10 = _DIGITS.sub("", normalized)[-10:]
    candidates = await db.scalars(
        select(Patient).where(and_(Patient.doctor_id == doctor_id, Patient.phone.contains(last10[-4:])))
    )
    for candidate in candidates:
        if same_number(candidate.phone, normalized):
            return candidate
    return None


async def upsert_patient(
    db: AsyncSession,
    doctor_id: uuid.UUID,
    phone: str,
    name: str | None,
    *,
    email: str | None = None,
    source: str | None = None,
    utm_source: str | None = None,
    utm_campaign: str | None = None,
    notes: str | None = None,
) -> tuple[Patient | None, bool]:
    """Return ``(patient, created)`` for this clinic and phone.

    Existing patients keep their original acquisition source and attribution;
    blanks are filled in. Returns ``(None, False)`` if the phone is invalid.
    """
    normalized = normalize_phone(phone)
    if normalized is None:
        return None, False
    await lock_patient_phone(db, doctor_id, normalized)
    patient = await find_patient(db, doctor_id, normalized)
    if patient is not None:
        if email and not patient.email:
            patient.email = email
        if name and (not patient.name or patient.name == "Unknown"):
            patient.name = name
        if utm_source and not patient.utm_source:
            patient.utm_source = utm_source
        if utm_campaign and not patient.utm_campaign:
            patient.utm_campaign = utm_campaign
        patient.updated_at = datetime.now(timezone.utc)
        return patient, False

    patient = Patient(
        doctor_id=doctor_id,
        name=(name or "Unknown").strip()[:255] or "Unknown",
        phone=normalized,
        email=email,
        source=(source or "Walk-in")[:50],
        utm_source=utm_source,
        utm_campaign=utm_campaign,
        notes=notes,
        treatments=[],
        tags=[],
    )
    db.add(patient)
    await db.flush()
    return patient, True


# ── Appointment status transitions ────────────────────────────────────────

S = AppointmentStatus
ALLOWED_TRANSITIONS: dict[AppointmentStatus, set[AppointmentStatus]] = {
    S.CONFIRMED: {S.REMINDED, S.ATTENDED, S.NO_SHOW, S.CANCELLED, S.RESCHEDULED},
    S.REMINDED: {S.ATTENDED, S.NO_SHOW, S.CANCELLED, S.RESCHEDULED},
    # The no-show sweep runs an hour after the slot; staff may still check a
    # late patient in.
    S.NO_SHOW: {S.ATTENDED},
    S.ATTENDED: set(),
    S.CANCELLED: set(),
    S.RESCHEDULED: set(),
}


def transition_allowed(current: AppointmentStatus, new: AppointmentStatus) -> bool:
    return new == current or new in ALLOWED_TRANSITIONS.get(current, set())


async def apply_outcome_to_patient(
    db: AsyncSession,
    appointment: Appointment,
    old_status: AppointmentStatus,
    old_revenue: float | None,
) -> Patient | None:
    """Update the patient's visit, no-show and revenue aggregates.

    Call after the appointment's status / revenue fields have been changed.
    Only the difference from ``old_status`` / ``old_revenue`` is applied, so
    repeating an update never double counts.
    """
    new_status = appointment.status
    revenue_changed = (appointment.revenue_amount or 0) != (old_revenue or 0)
    if new_status == old_status and not revenue_changed:
        return None

    patient = await find_patient(db, appointment.doctor_id, appointment.patient_phone)
    if patient is None:
        if new_status not in (S.ATTENDED, S.NO_SHOW):
            return None
        patient, _ = await upsert_patient(
            db, appointment.doctor_id, appointment.patient_phone, appointment.patient_name,
            email=appointment.patient_email, source=appointment.source,
        )
        if patient is None:
            return None

    visit_dt = datetime.combine(appointment.appointment_date, appointment.appointment_time, tzinfo=timezone.utc)

    if old_status == S.NO_SHOW and new_status != S.NO_SHOW:
        patient.total_no_shows = max((patient.total_no_shows or 0) - 1, 0)
    if new_status == S.NO_SHOW and old_status != S.NO_SHOW:
        patient.total_no_shows = (patient.total_no_shows or 0) + 1

    if new_status == S.ATTENDED:
        if old_status != S.ATTENDED:
            patient.total_visits = (patient.total_visits or 0) + 1
            if patient.first_visit_date is None or _aware(patient.first_visit_date) > visit_dt:
                patient.first_visit_date = visit_dt
            if patient.last_visit_date is None or _aware(patient.last_visit_date) < visit_dt:
                patient.last_visit_date = visit_dt
            prior_revenue = 0.0
        else:
            prior_revenue = old_revenue or 0.0
        patient.total_revenue = (patient.total_revenue or 0.0) + (appointment.revenue_amount or 0.0) - prior_revenue
        treatment = appointment.treatment_done or appointment.treatment
        if treatment and treatment not in (patient.treatments or []):
            patient.treatments = list(patient.treatments or []) + [treatment]
    elif old_status == S.ATTENDED:  # pragma: no cover - ATTENDED is terminal today
        patient.total_visits = max((patient.total_visits or 0) - 1, 0)
        patient.total_revenue = (patient.total_revenue or 0.0) - (old_revenue or 0.0)

    patient.updated_at = datetime.now(timezone.utc)
    return patient


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def lock_patient_phone(db: AsyncSession, doctor_id: uuid.UUID, phone: str) -> None:
    """Serialise concurrent writers for one clinic+phone until commit.

    Duplicate lead webhooks arriving together would otherwise both miss the
    existing-patient lookup and insert two rows. Uses a transaction-scoped
    Postgres advisory lock; a no-op on other databases (tests use SQLite).
    """
    try:
        bind = db.get_bind()
        if bind.dialect.name != "postgresql":
            return
    except Exception:
        return
    from sqlalchemy import text

    digits = _DIGITS.sub("", phone or "")[-10:]
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"patient:{doctor_id}:{digits}"},
    )
