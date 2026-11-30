"""Add message_deliveries table for outbound WhatsApp delivery tracking.

Revision ID: 010
Revises: 009
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "010_add_message_deliveries"
down_revision = "009_add_clinic_logo_and_enum"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "message_deliveries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("doctor_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("doctors.id"), nullable=False),
        sa.Column("appointment_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True),
        sa.Column("channel", sa.String(20), nullable=False, server_default="whatsapp"),
        sa.Column("purpose", sa.String(40), nullable=False),
        sa.Column("provider_message_id", sa.String(128), nullable=True, unique=True),
        sa.Column("recipient_last4", sa.String(4), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error_category", sa.String(40), nullable=True),
        sa.Column("error_code", sa.Integer(), nullable=True),
        sa.Column("error_detail", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_message_deliveries_doctor_id", "message_deliveries", ["doctor_id"])
    op.create_index("ix_message_deliveries_doctor_status", "message_deliveries", ["doctor_id", "status"])
    op.create_index("ix_message_deliveries_appointment_purpose", "message_deliveries", ["appointment_id", "purpose"])


def downgrade() -> None:
    op.drop_table("message_deliveries")
