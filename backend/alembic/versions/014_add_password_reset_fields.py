"""Add password reset token columns to doctors.

The Doctor model has declared `reset_token` and `reset_token_expires`
(models/doctor.py:49-50) and both /auth/forgot-password and
/auth/reset-password read and write them, but no migration ever created
them. Schema is built solely by `alembic upgrade head` (start.sh), so on a
database migrated from this repo SQLAlchemy selects a column that does not
exist and both endpoints fail with UndefinedColumn (HTTP 500).

Revision ID: 014
Revises: 013
"""

from alembic import op

revision = "014_add_password_reset_fields"
down_revision = "013_add_clinician_scheduling"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # IF NOT EXISTS so this is safe on databases where the columns were
    # already added out of band, matching the style of migrations 008-013.
    op.execute("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS reset_token VARCHAR(100)")
    op.execute("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS reset_token_expires TIMESTAMPTZ")
    # The lookup in /auth/reset-password is an equality match on reset_token.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_doctors_reset_token ON doctors (reset_token)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_doctors_reset_token")
    op.execute("ALTER TABLE doctors DROP COLUMN IF EXISTS reset_token_expires")
    op.execute("ALTER TABLE doctors DROP COLUMN IF EXISTS reset_token")
