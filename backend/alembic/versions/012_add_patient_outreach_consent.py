"""Add WhatsApp marketing consent and last-outreach columns to patients.

Revision ID: 012
Revises: 011
"""

from alembic import op
import sqlalchemy as sa

revision = "012_add_patient_outreach_consent"
down_revision = "011_add_ad_platform_syncs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE patients ADD COLUMN IF NOT EXISTS whatsapp_opt_out BOOLEAN NOT NULL DEFAULT FALSE")
    op.execute("ALTER TABLE patients ADD COLUMN IF NOT EXISTS opted_out_at TIMESTAMPTZ")
    op.execute("ALTER TABLE patients ADD COLUMN IF NOT EXISTS last_outreach_at TIMESTAMPTZ")


def downgrade() -> None:
    op.drop_column("patients", "last_outreach_at")
    op.drop_column("patients", "opted_out_at")
    op.drop_column("patients", "whatsapp_opt_out")
