"""Organization and membership models for multi-clinic support.

An Organization groups one or more clinics (doctors) under a single
billing entity.  OrganizationMember is the join table that tracks who
belongs to which org and what role they hold.

This layer is purely additive — single-clinic doctors without an
organization continue to work exactly as before.
"""

import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.db.types import PortableUUID as UUID


class OrgRole(str, enum.Enum):
    """Roles within an organization."""

    OWNER = "OWNER"
    ADMIN = "ADMIN"
    DOCTOR = "DOCTOR"
    RECEPTIONIST = "RECEPTIONIST"
    MARKETING = "MARKETING"


class Organization(Base):
    """A billing entity that groups one or more clinics."""

    __tablename__ = "organizations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False, index=True)
    owner_doctor_id: Mapped[uuid.UUID] = mapped_column(
        UUID(), ForeignKey("doctors.id"), nullable=False
    )
    plan_name: Mapped[str] = mapped_column(String(50), default="free")

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    owner = relationship("Doctor", foreign_keys=[owner_doctor_id])
    members = relationship("OrganizationMember", back_populates="organization", lazy="selectin")

    def __repr__(self) -> str:
        return f"<Organization {self.name} ({self.slug})>"


class OrganizationMember(Base):
    """A member of an organization — links a doctor/email to an org with a role."""

    __tablename__ = "organization_members"

    id: Mapped[uuid.UUID] = mapped_column(UUID(), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(), ForeignKey("organizations.id"), nullable=False, index=True
    )
    doctor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(), ForeignKey("doctors.id"), nullable=True, index=True
    )
    user_email: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[OrgRole] = mapped_column(
        Enum(OrgRole, name="org_role_enum"), default=OrgRole.DOCTOR
    )

    invited_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )

    # Relationships
    organization = relationship("Organization", back_populates="members")
    doctor = relationship("Doctor", foreign_keys=[doctor_id])

    def __repr__(self) -> str:
        return f"<OrganizationMember {self.user_email} role={self.role.value}>"
