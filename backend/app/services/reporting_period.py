"""Clinic-timezone reporting periods shared by every dashboard endpoint.

A "last N days" period means the last N calendar days in the clinic's
timezone (settings.CLINIC_TIMEZONE), today included. "Today" therefore starts
at the clinic's local midnight, not 24 hours ago and not at UTC midnight.

Timestamp columns (created_at, ConversionEvent.timestamp, ...) are filtered
with ``start_utc <= ts < end_utc``; wall-clock date columns
(Appointment.appointment_date) with ``start_date <= d <= end_date``. Both
describe the same window, so totals from different tables line up.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.config import settings

logger = logging.getLogger(__name__)

DEFAULT_TIMEZONE = "Asia/Kolkata"


def clinic_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.CLINIC_TIMEZONE or DEFAULT_TIMEZONE)
    except Exception:
        logger.error("Invalid CLINIC_TIMEZONE; falling back to %s", DEFAULT_TIMEZONE)
        return ZoneInfo(DEFAULT_TIMEZONE)


def clinic_today(now: datetime | None = None) -> date:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(clinic_tz()).date()


def as_utc(dt: datetime) -> datetime:
    """Stored timestamps are UTC; SQLite returns them naive."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def local_date(dt: datetime) -> date:
    """Clinic-local calendar date of a stored (UTC) timestamp."""
    return as_utc(dt).astimezone(clinic_tz()).date()


def local_hour(dt: datetime) -> int:
    return as_utc(dt).astimezone(clinic_tz()).hour


def _local_midnight_utc(d: date) -> datetime:
    return datetime.combine(d, time.min, tzinfo=clinic_tz()).astimezone(timezone.utc)


@dataclass(frozen=True)
class ReportingPeriod:
    days: int
    start_date: date  # clinic-local, inclusive
    end_date: date  # clinic-local, inclusive
    start_utc: datetime  # inclusive
    end_utc: datetime  # exclusive

    def previous(self) -> "ReportingPeriod":
        end_date = self.start_date - timedelta(days=1)
        start_date = end_date - timedelta(days=self.days - 1)
        return ReportingPeriod(
            days=self.days,
            start_date=start_date,
            end_date=end_date,
            start_utc=_local_midnight_utc(start_date),
            end_utc=self.start_utc,
        )

    def contains_date(self, d: date) -> bool:
        return self.start_date <= d <= self.end_date

    def as_dict(self) -> dict:
        return {
            "period_days": self.days,
            "period_start": self.start_date.isoformat(),
            "period_end": self.end_date.isoformat(),
            "timezone": str(clinic_tz()),
        }


def reporting_period(days: int, now: datetime | None = None) -> ReportingPeriod:
    """The last ``days`` clinic-local calendar days, today included."""
    days = max(1, int(days))
    now = now or datetime.now(timezone.utc)
    end_date = clinic_today(now)
    start_date = end_date - timedelta(days=days - 1)
    return ReportingPeriod(
        days=days,
        start_date=start_date,
        end_date=end_date,
        start_utc=_local_midnight_utc(start_date),
        end_utc=as_utc(now) + timedelta(microseconds=1),
    )
