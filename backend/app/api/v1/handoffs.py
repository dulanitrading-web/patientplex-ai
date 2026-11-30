"""Human handoff queue for clinic staff.

When the AI receptionist escalates a conversation it stops auto-replying to
that patient. Staff see the escalated conversations here and hand them back
(``resume_ai``) or close them once they have followed up.
"""

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.conversation import Conversation, ConversationStatus
from app.models.doctor import Doctor

router = APIRouter(prefix="/handoffs", tags=["handoffs"])


class ResolveHandoff(BaseModel):
    resume_ai: bool = False  # True: AI answers this patient again; False: close the thread
    note: str | None = None


def _waiting_count(conv: Conversation) -> int:
    """Patient messages received since the escalation."""
    count = 0
    for msg in reversed(conv.messages or []):
        if msg.get("event") == "escalated":
            break
        if msg.get("role") == "user":
            count += 1
    return count


@router.get("")
async def list_handoffs(
    limit: int = Query(50, ge=1, le=200),
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Escalated conversations awaiting staff, most recently active first."""
    rows = (await db.scalars(
        select(Conversation).where(and_(
            Conversation.doctor_id == doctor.id,
            Conversation.status == ConversationStatus.ESCALATED,
        )).order_by(Conversation.updated_at.desc()).limit(limit)
    )).all()
    return {
        "handoffs": [
            {
                "id": str(c.id),
                "patient_phone": c.patient_phone,
                "patient_name": c.patient_name,
                "reason": next(
                    (m.get("content") for m in reversed(c.messages or []) if m.get("event") == "escalated"),
                    None,
                ),
                "messages_waiting": _waiting_count(c),
                "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            }
            for c in rows
        ],
        "count": len(rows),
    }


@router.post("/{conversation_id}/resolve")
async def resolve_handoff(
    conversation_id: UUID,
    body: ResolveHandoff,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    conv = await db.scalar(select(Conversation).where(and_(
        Conversation.id == conversation_id, Conversation.doctor_id == doctor.id,
    )))
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.status != ConversationStatus.ESCALATED:
        raise HTTPException(status_code=409, detail="Conversation is not waiting for staff")

    conv.status = ConversationStatus.ACTIVE if body.resume_ai else ConversationStatus.COMPLETED
    conv.messages = (conv.messages or []) + [{
        "role": "system",
        "content": body.note or ("Returned to AI receptionist" if body.resume_ai else "Resolved by clinic staff"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": "handoff_resolved",
    }]
    await db.commit()
    return {"id": str(conv.id), "status": conv.status.value}
