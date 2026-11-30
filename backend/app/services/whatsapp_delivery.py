"""Apply Meta WhatsApp status webhooks to tracked outbound messages."""

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.message_delivery import MessageDelivery
from app.services.whatsapp import classify_meta_error

logger = logging.getLogger(__name__)


def extract_statuses(body: dict) -> list[dict]:
    """Collect ``statuses`` objects from a Meta webhook payload."""
    statuses: list[dict] = []
    for entry in body.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value", {}) or {}
            for status in value.get("statuses", []) or []:
                if isinstance(status, dict) and status.get("id") and status.get("status"):
                    statuses.append(status)
    return statuses


async def apply_statuses(db: AsyncSession, statuses: list[dict]) -> int:
    """Update tracked deliveries from Meta statuses. Returns rows changed.

    Statuses can arrive out of order and more than once; ``apply_status``
    only moves a message forward, so replays are harmless.
    """
    changed = 0
    for status in statuses:
        row = await db.scalar(
            select(MessageDelivery).where(MessageDelivery.provider_message_id == status["id"])
        )
        if row is None:
            continue  # message not tracked (e.g. internal doctor notification)
        new_status = str(status["status"]).lower()
        if not row.apply_status(new_status):
            continue
        if new_status == "failed":
            errors = status.get("errors") or []
            first = errors[0] if errors and isinstance(errors[0], dict) else {}
            info = classify_meta_error(None, first)
            row.error_category = info["category"]
            row.error_code = info["provider_code"]
            # Meta's title describes the failure type and contains no patient data.
            row.error_detail = str(first.get("title") or info["message"])[:255]
            logger.warning(
                "WhatsApp delivery failed: purpose=%s Meta code=%s category=%s",
                row.purpose, info["provider_code"], info["category"],
            )
        changed += 1
    if changed:
        await db.commit()
    return changed
