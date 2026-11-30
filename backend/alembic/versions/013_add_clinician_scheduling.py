"""Per-clinician scheduling: staff time off, calendar sync status, slot uniqueness.

- clinic_staff.time_off (JSON list of leave blocks)
- appointments.calendar_sync_status (surface Google Calendar sync failures)
- uq_appointments_staff_active_slot: partial unique index so a clinician can
  never hold two active (CONFIRMED/REMINDED) bookings at the same date/time,
  even under concurrent requests.

Revision ID: 013
Revises: 012
"""

from alembic import op
import sqlalchemy as sa

revision = "013_add_clinician_scheduling"
down_revision = "012_add_patient_outreach_consent"
branch_labels = None
depends_on = None

PREDICATE = "staff_id IS NOT NULL AND status IN ('CONFIRMED', 'REMINDED')"


def upgrade() -> None:
    op.add_column("clinic_staff", sa.Column("time_off", sa.JSON(), nullable=True))
    op.add_column("appointments", sa.Column("calendar_sync_status", sa.String(20), nullable=True))
    op.create_index(
        "uq_appointments_staff_active_slot",
        "appointments",
        ["staff_id", "appointment_date", "appointment_time"],
        unique=True,
        postgresql_where=sa.text(PREDICATE),
        sqlite_where=sa.text(PREDICATE),
    )


def downgrade() -> None:
    op.drop_index("uq_appointments_staff_active_slot", table_name="appointments")
    op.drop_column("appointments", "calendar_sync_status")
    op.drop_column("clinic_staff", "time_off")
