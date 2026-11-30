"""Add ad_platform_syncs (per clinic + platform sync health) and a unique
provider campaign id per clinic on campaigns.

Revision ID: 011
Revises: 010
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "011_add_ad_platform_syncs"
down_revision = "010_add_message_deliveries"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ad_platform_syncs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("doctor_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("doctors.id"), nullable=False),
        sa.Column("platform", sa.String(20), nullable=False),
        sa.Column("account_id", sa.String(64), nullable=True),
        sa.Column("account_name", sa.String(255), nullable=True),
        sa.Column("currency", sa.String(8), nullable=True),
        sa.Column("timezone", sa.String(64), nullable=True),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_ok", sa.Boolean(), nullable=True),
        sa.Column("last_sync_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_successful_sync", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_campaign_count", sa.Integer(), nullable=True),
        sa.Column("metrics_since", sa.String(10), nullable=True),
        sa.Column("metrics_until", sa.String(10), nullable=True),
        sa.Column("last_error_category", sa.String(40), nullable=True),
        sa.Column("last_error_detail", sa.String(255), nullable=True),
        sa.Column("last_error_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("doctor_id", "platform", name="uq_ad_platform_syncs_doctor_platform"),
    )
    op.create_index("ix_ad_platform_syncs_doctor_id", "ad_platform_syncs", ["doctor_id"])
    op.create_index(
        "uq_campaigns_doctor_platform_provider_id",
        "campaigns",
        ["doctor_id", "platform", "platform_campaign_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_campaigns_doctor_platform_provider_id", table_name="campaigns")
    op.drop_table("ad_platform_syncs")
