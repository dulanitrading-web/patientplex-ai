"""Startup credential health checks.

Called once during the lifespan startup to surface missing or expired
credentials before they silently break production traffic.

Never logs actual secret values -- only whether they are set, valid or expired.
"""

import logging
import time
from typing import Optional

from app.core.config import settings

logger = logging.getLogger("patientplex.credentials")


async def check_credentials() -> None:
    """Run all credential checks and log warnings for anything missing/expired."""
    _check_ai_keys()
    _check_email_config()
    await _check_whatsapp_token()


# ------------------------------------------------------------------ AI keys

def _check_ai_keys() -> None:
    if not (settings.ANTHROPIC_API_KEY or settings.CLAUDE_API_KEY):
        logger.warning(
            "Neither ANTHROPIC_API_KEY nor CLAUDE_API_KEY is set. "
            "AI-powered features (receptionist, ad copy, chat) will be unavailable."
        )


# ------------------------------------------------------------------ Email

def _check_email_config() -> None:
    provider = settings.EMAIL_PROVIDER.lower()
    if provider == "resend" and not settings.RESEND_API_KEY:
        logger.warning(
            "EMAIL_PROVIDER is 'resend' but RESEND_API_KEY is empty. "
            "Appointment confirmation and reminder emails will fail."
        )
    elif provider == "smtp" and not settings.SMTP_HOST:
        logger.warning(
            "EMAIL_PROVIDER is 'smtp' but SMTP_HOST is empty. "
            "Appointment confirmation and reminder emails will fail."
        )


# ------------------------------------------------------------------ WhatsApp

def _resolve_whatsapp_app_creds() -> Optional[tuple[str, str]]:
    """Return (app_id, app_secret) for the WhatsApp token debug call.

    Falls back from WHATSAPP_APP_ID/SECRET to META_APP_ID/SECRET.
    Returns None if neither pair is configured.
    """
    app_id = settings.WHATSAPP_APP_ID or settings.META_APP_ID
    app_secret = settings.WHATSAPP_APP_SECRET or settings.META_APP_SECRET
    if app_id and app_secret:
        return app_id, app_secret
    return None


async def _check_whatsapp_token() -> None:
    token = settings.WHATSAPP_API_TOKEN
    if not token:
        logger.warning(
            "WHATSAPP_API_TOKEN is not set. "
            "WhatsApp messaging (receptionist, reminders, follow-ups) will be unavailable."
        )
        return

    creds = _resolve_whatsapp_app_creds()
    if creds is None:
        logger.info(
            "WHATSAPP_API_TOKEN is set but META_APP_ID/META_APP_SECRET "
            "(or WHATSAPP_APP_ID/WHATSAPP_APP_SECRET) are not configured. "
            "Cannot verify token validity at startup."
        )
        return

    app_id, app_secret = creds
    try:
        import httpx

        # Use the app-level access token (app_id|app_secret) to call the
        # debug_token endpoint, which checks the input_token without
        # consuming quota or requiring user-level permissions.
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://graph.facebook.com/debug_token",
                params={
                    "input_token": token,
                    "access_token": f"{app_id}|{app_secret}",
                },
            )

        if resp.status_code != 200:
            logger.error(
                "WhatsApp token debug call returned HTTP %d. "
                "Cannot verify token validity.",
                resp.status_code,
            )
            return

        data = resp.json().get("data", {})
        is_valid = data.get("is_valid", False)
        expires_at = data.get("expires_at", 0)

        if not is_valid:
            logger.critical(
                "WHATSAPP_API_TOKEN is INVALID according to Meta Graph API. "
                "WhatsApp messaging will fail until a fresh token is configured."
            )
            return

        if expires_at and expires_at != 0:
            now = int(time.time())
            if expires_at < now:
                logger.critical(
                    "WHATSAPP_API_TOKEN has EXPIRED (expired %d seconds ago). "
                    "WhatsApp messaging will fail until a fresh token is configured.",
                    now - expires_at,
                )
            elif expires_at - now < 7 * 86400:
                days_left = (expires_at - now) / 86400
                logger.warning(
                    "WHATSAPP_API_TOKEN expires in %.1f days. "
                    "Rotate it before it expires to avoid messaging outages.",
                    days_left,
                )
            else:
                logger.info("WHATSAPP_API_TOKEN is valid and not expiring soon.")
        else:
            # expires_at == 0 means a non-expiring token (system user tokens).
            logger.info("WHATSAPP_API_TOKEN is valid (non-expiring system user token).")

    except ImportError:
        logger.warning("httpx not installed; cannot verify WhatsApp token at startup.")
    except Exception as exc:
        logger.error(
            "Failed to verify WHATSAPP_API_TOKEN at startup (%s). "
            "Token validity is unknown.",
            type(exc).__name__,
        )
