"""Outbound WhatsApp message delivery tracking.

One row per patient-facing message that PatientPlex attempted to send. Meta's
status webhooks (sent / delivered / read / failed) update the row so the
receptionist sees what the provider actually reported. Only the last four
digits of the recipient are stored; the patient is reachable through the
linked appointment or conversation.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.types import PortableUUID as UUID

# Status progression reported by Meta. Higher rank wins, except that
# ``failed`` may replace anything below ``delivered``.
DELIVERY_STATUS_RANK = {
    "rejected": 0,   # Meta refused the send request (never left PatientPlex)
    "accepted": 1,   # Meta returned a message id
    "sent": 2,
    "delivered": 3,
    "read": 4,
    "failed": 1,     # handled specially, see apply_status
}
SUCCESSFUL_STATUSES = ("accepted", "sent", "delivered", "read")


class MessageDelivery(Base):
    __tablename__ = "message_deliveries"
    __table_args__ = (
        Index("ix_message_deliveries_doctor_status", "doctor_id", "status"),
        Index("ix_message_deliveries_appointment_purpose", "appointment_id", "purpose"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(), primary_key=True, default=uuid.uuid4)
    doctor_id: Mapped[uuid.UUID] = mapped_column(UUID(), ForeignKey("doctors.id"), index=True)
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(), ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True
    )
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True
    )
    channel: Mapped[str] = mapped_column(String(20), default="whatsapp")
    # confirmation, reminder_24h, reminder_2h, feedback, cancellation, ai_reply, ...
    purpose: Mapped[str] = mapped_column(String(40))
    provider_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    recipient_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    status: Mapped[str] = mapped_column(String(20))
    error_category: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_detail: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    def apply_status(self, new_status: str) -> bool:
        """Apply a provider status if it moves the message forward."""
        if new_status not in DELIVERY_STATUS_RANK or new_status == self.status:
            return False
        current_rank = DELIVERY_STATUS_RANK.get(self.status, 0)
        if new_status == "failed":
            if current_rank >= DELIVERY_STATUS_RANK["delivered"]:
                return False
        elif self.status != "failed" and DELIVERY_STATUS_RANK[new_status] <= current_rank:
            return False
        elif self.status == "failed" and DELIVERY_STATUS_RANK[new_status] < DELIVERY_STATUS_RANK["delivered"]:
            # A late "sent" must not hide a failure; only delivered/read override it.
            return False
        self.status = new_status
        if new_status != "failed":
            self.error_category = None
            self.error_code = None
            self.error_detail = None
        return True
