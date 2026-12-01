"""Add deleted_at column for DPDP-compliant account deletion.

A doctor who deletes their account keeps the row (for audit logs and
referential integrity) but has deleted_at set and PII scrubbed.
get_current_doctor() rejects tokens for deleted accounts.

Revision ID: 017
Revises: 016
"""

from alembic import op
import sqlalchemy as sa

revision = "017_add_account_deletion"
down_revision = "016_add_email_verification_and_pw_changed"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "doctors",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("doctors", "deleted_at")
