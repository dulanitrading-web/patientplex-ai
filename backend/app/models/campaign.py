"""Campaign and Ad models for tracking ads across Google, Meta, and ChatGPT."""

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean, DateTime, Enum, Float, ForeignKey, Index, Integer, JSON, String, Text,
    UniqueConstraint,
)
from app.db.types import PortableUUID as UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class AdPlatform(str, enum.Enum):
    GOOGLE = "GOOGLE"
    META = "META"
    CHATGPT = "CHATGPT"
    INSTAGRAM = "INSTAGRAM"
    GMB = "GMB"
    WHATSAPP = "WHATSAPP"


class CampaignStatus(str, enum.Enum):
    DRAFT = "DRAFT"
    PENDING_REVIEW = "PENDING_REVIEW"
    ACTIVE = "ACTIVE"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    ERROR = "ERROR"


class Campaign(Base):
    """An advertising campaign on a specific platform."""

    __tablename__ = "campaigns"
    __table_args__ = (
        # One local row per provider campaign per clinic. NULL provider ids
        # (local drafts) are distinct in both PostgreSQL and SQLite.
        Index(
            "uq_campaigns_doctor_platform_provider_id",
            "doctor_id", "platform", "platform_campaign_id",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(), primary_key=True, default=uuid.uuid4)
    doctor_id: Mapped[uuid.UUID] = mapped_column(UUID(), ForeignKey("doctors.id"), index=True)

    # Platform info
    platform: Mapped[AdPlatform] = mapped_column(Enum(AdPlatform, name="ad_platform_enum"))
    platform_campaign_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    platform_ad_group_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Campaign details
    name: Mapped[str] = mapped_column(String(255))
    status: Mapped[CampaignStatus] = mapped_column(
        Enum(CampaignStatus, name="campaign_status_enum"), default=CampaignStatus.DRAFT
    )
    campaign_type: Mapped[str] = mapped_column(String(50), default="SEARCH")  # SEARCH, DISPLAY, LEAD_GEN, AWARENESS

    # Budget (in INR — NOT paise)
    daily_budget: Mapped[int] = mapped_column(Integer, default=0)  # Daily budget in INR
    total_budget: Mapped[int] = mapped_column(Integer, default=0)  # Monthly budget in INR
    currency: Mapped[str] = mapped_column(String(3), default="INR")

    # Targeting
    target_location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    target_radius_km: Mapped[int] = mapped_column(Integer, default=5)
    target_latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    keywords: Mapped[list | None] = mapped_column(JSON, nullable=True)
    negative_keywords: Mapped[list | None] = mapped_column(JSON, nullable=True)
    target_audiences: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Ad content
    headlines: Mapped[list | None] = mapped_column(JSON, nullable=True)
    descriptions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    ad_copy: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # Meta-specific: primary_text, headline, etc.
    landing_page_url: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Performance (synced from platform — all monetary values in INR, NOT paise)
    impressions: Mapped[int] = mapped_column(Integer, default=0)
    clicks: Mapped[int] = mapped_column(Integer, default=0)
    conversions: Mapped[int] = mapped_column(Integer, default=0)
    spend: Mapped[int] = mapped_column(Integer, default=0)  # Total spend in INR
    cpc: Mapped[float] = mapped_column(Float, default=0.0)  # Cost per click in INR
    ctr: Mapped[float] = mapped_column(Float, default=0.0)  # Click-through rate in percentage
    cost_per_conversion: Mapped[float] = mapped_column(Float, default=0.0)

    # Metadata
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    platform_response: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # Raw API response
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Relationships
    doctor = relationship("Doctor", back_populates="campaigns")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class AdPlatformSync(Base):
    """Per clinic + ad platform health and sync bookkeeping.

    Written by the read-only connection check and by campaign imports/syncs so
    the UI can tell "connected with no activity" apart from "sync failed",
    "credentials expired" and "data is stale".
    """

    __tablename__ = "ad_platform_syncs"
    __table_args__ = (
        UniqueConstraint("doctor_id", "platform", name="uq_ad_platform_syncs_doctor_platform"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(), primary_key=True, default=uuid.uuid4)
    doctor_id: Mapped[uuid.UUID] = mapped_column(UUID(), ForeignKey("doctors.id"), index=True)
    platform: Mapped[str] = mapped_column(String(20))  # "GOOGLE" | "META"

    # Provider account facts, recorded as the provider reports them
    account_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    account_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    currency: Mapped[str | None] = mapped_column(String(8), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Read-only check results
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_check_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # Campaign/metrics sync results
    last_sync_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_successful_sync: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_campaign_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metrics_since: Mapped[str | None] = mapped_column(String(10), nullable=True)  # YYYY-MM-DD, account tz
    metrics_until: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # Most recent failure (check or sync); cleared by the next success
    last_error_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    last_error_detail: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
