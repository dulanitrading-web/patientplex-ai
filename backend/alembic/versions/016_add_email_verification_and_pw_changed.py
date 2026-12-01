"""Add email verification columns and password_changed_at.

email_verified, email_verification_token, email_verification_expires support
the new signup verification flow. password_changed_at supports JWT refresh
token rotation (tokens issued before the last password change are rejected).

Existing doctors are set to email_verified=True so they are not locked out.

Revision ID: 016
Revises: 015
"""

import sqlalchemy as sa
from alembic import op

revision = "016_add_email_verification_and_pw_changed"
down_revision = "015_hash_password_reset_tokens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "doctors",
        sa.Column("email_verified", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.add_column(
        "doctors",
        sa.Column("email_verification_token", sa.String(100), nullable=True),
    )
    op.add_column(
        "doctors",
        sa.Column("email_verification_expires", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "doctors",
        sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_index(
        "ix_doctors_email_verification_token",
        "doctors",
        ["email_verification_token"],
        unique=False,
        if_not_exists=True,
    )

    # Existing doctors are already verified (they signed up before this feature)
    op.execute("UPDATE doctors SET email_verified = true")


def downgrade() -> None:
    op.drop_index("ix_doctors_email_verification_token", table_name="doctors", if_exists=True)
    op.drop_column("doctors", "password_changed_at")
    op.drop_column("doctors", "email_verification_expires")
    op.drop_column("doctors", "email_verification_token")
    op.drop_column("doctors", "email_verified")
