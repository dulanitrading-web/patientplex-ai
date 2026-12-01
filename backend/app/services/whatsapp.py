"""WhatsApp Business API integration for sending messages to patients.

Logging rule: never log tokens, phone numbers, or message bodies. Log only
HTTP status, Meta error code, and our own failure category.
"""

import logging
import re
import uuid
from dataclasses import dataclass
from urllib.parse import quote_plus

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings

logger = logging.getLogger(__name__)

REQUIRED_SCOPES = ("whatsapp_business_messaging", "whatsapp_business_management")

# Recovery steps shown to the clinic. They name dashboard pages and Render
# variable names, never values.
_TOKEN_ACTION = (
    "In Meta Business Settings → Users → System users, generate a permanent token "
    "for a system user that has the WhatsApp Business Account assigned, with the "
    "whatsapp_business_messaging and whatsapp_business_management permissions. "
    "Save it in Render → Environment as WHATSAPP_API_TOKEN and redeploy."
)
_CATEGORIES: dict[str, tuple[str, str, bool]] = {
    # category: (message, recovery action, retryable)
    "not_configured": (
        "WhatsApp is not configured on the server",
        "Set WHATSAPP_API_TOKEN and WHATSAPP_PHONE_NUMBER_ID in Render → Environment.",
        False,
    ),
    "token_expired": (
        "The WhatsApp access token has expired",
        "Temporary tokens from the Meta API Setup page expire after about 24 hours. " + _TOKEN_ACTION,
        False,
    ),
    "token_invalid": (
        "Meta rejected the WhatsApp access token (invalid or revoked)",
        _TOKEN_ACTION,
        False,
    ),
    "permission_denied": (
        "The WhatsApp token lacks a required permission or asset access",
        "In Meta Business Settings → System users, assign the WhatsApp Business Account asset "
        "with full control and regenerate the token with whatsapp_business_messaging and "
        "whatsapp_business_management. Update WHATSAPP_API_TOKEN in Render.",
        False,
    ),
    "phone_number_not_found": (
        "Meta cannot find the configured phone number ID for this token",
        "In Meta for Developers → your app → WhatsApp → API Setup, copy the Phone number ID "
        "(not the phone number itself) into Render as WHATSAPP_PHONE_NUMBER_ID, and confirm "
        "the token's system user has that WhatsApp Business Account assigned.",
        False,
    ),
    "number_not_registered": (
        "The business phone number is not registered on the WhatsApp Cloud API",
        "Finish registering the number in WhatsApp Manager → Phone numbers (verification code "
        "and two-step PIN), then retry.",
        False,
    ),
    "display_name_not_approved": (
        "The WhatsApp display name is not approved yet",
        "Check WhatsApp Manager → Phone numbers → display name status. Messaging limits stay "
        "low until Meta approves it.",
        False,
    ),
    "recipient_not_allowed": (
        "Your WhatsApp app is in Development mode — it can only message pre-approved test numbers",
        "To go live: 1) In Meta for Developers → your app → Settings → Basic, toggle App Mode "
        "from 'Development' to 'Live'. 2) Complete Meta Business Verification in Business Settings → "
        "Security Center if prompted. 3) In WhatsApp → API Setup, register your production phone "
        "number (not the Meta test number). Until then, add recipients in API Setup → 'To' field "
        "(max 5 numbers).",
        False,
    ),
    "outside_service_window": (
        "Meta only delivers free-form text within 24 hours of the patient's last message",
        "Create and get approval for message templates in WhatsApp Manager → Message templates, "
        "then set WHATSAPP_CONFIRMATION_TEMPLATE and WHATSAPP_REMINDER_TEMPLATE in Render.",
        False,
    ),
    "template_error": (
        "Meta rejected the message template (missing, unapproved, or wrong parameters)",
        "Check the template name, language (WHATSAPP_TEMPLATE_LANGUAGE) and parameter count in "
        "WhatsApp Manager → Message templates.",
        False,
    ),
    "account_restricted": (
        "The WhatsApp Business Account is restricted or locked by Meta",
        "Open WhatsApp Manager → Account quality and Business Support Home to review the "
        "restriction and request a review.",
        False,
    ),
    "payment_required": (
        "Meta requires a valid payment method for this WhatsApp Business Account",
        "Add a payment method in Meta Business Settings → Billing for the WhatsApp Business Account.",
        False,
    ),
    "business_verification_required": (
        "Meta business verification or onboarding is incomplete for this account",
        "Complete Business verification in Meta Business Settings → Security Center.",
        False,
    ),
    "recipient_unreachable": (
        "The recipient could not be reached on WhatsApp",
        "Confirm the patient's number has WhatsApp, or contact the patient by phone.",
        False,
    ),
    "rate_limited": (
        "Meta is throttling WhatsApp requests",
        "Wait and retry. If this persists, check WhatsApp Manager → Insights for messaging limits.",
        True,
    ),
    "test_number": (
        "Using a Meta test phone number — real patients cannot message this number",
        "Register your own business phone number in WhatsApp Manager → Phone numbers. "
        "Then copy the new Phone Number ID into Render as WHATSAPP_PHONE_NUMBER_ID. "
        "Also switch the Meta app from Development to Live mode in App Settings → Basic.",
        False,
    ),
    "webhook_not_subscribed": (
        "The Meta app is not subscribed to this WhatsApp Business Account's webhooks",
        "Incoming patient messages and delivery statuses will not arrive. In Meta for Developers → "
        "WhatsApp → Configuration, set the callback URL and subscribe to the 'messages' field.",
        False,
    ),
    "provider_unavailable": (
        "WhatsApp (Meta) is temporarily unavailable",
        "Retry later. Check https://metastatus.com for WhatsApp Business API incidents.",
        False,
    ),
    "outcome_unknown": (
        "WhatsApp delivery outcome is unknown (network timeout)",
        "Do not resend automatically. Check the conversation or call the patient.",
        False,
    ),
    "invalid_request": (
        "WhatsApp did not accept the message",
        "Check the recipient number format and message content.",
        False,
    ),
}


def classify_meta_error(http_status: int | None, error: dict | None) -> dict:
    """Map a Meta Graph error to a stable category, message and recovery action."""
    error = error if isinstance(error, dict) else {}
    code = error.get("code") if type(error.get("code")) is int else None
    subcode = error.get("error_subcode") if type(error.get("error_subcode")) is int else None

    if code == 190:
        category = "token_expired" if subcode in (463, 464) else "token_invalid"
    elif code in (10, 3) or (code is not None and 200 <= code <= 299):
        category = "permission_denied"
    elif code == 100 and subcode == 33:
        category = "phone_number_not_found"
    elif code in (4, 17, 32, 613, 80007, 130429, 131056):
        category = "rate_limited"
    elif code == 131030:
        category = "recipient_not_allowed"
    elif code == 131047:
        category = "outside_service_window"
    elif code is not None and (132000 <= code <= 132069):
        category = "template_error"
    elif code in (131031, 368, 131048):
        category = "account_restricted"
    elif code == 131042:
        category = "payment_required"
    elif code in (131045, 133010) or (code is not None and 133000 <= code <= 133016):
        category = "number_not_registered"
    elif code in (131026, 131021):
        category = "recipient_unreachable"
    elif code in (2, 131000, 131016) or (http_status is not None and http_status >= 500):
        category = "provider_unavailable"
    elif http_status in (401,):
        category = "token_invalid"
    elif http_status in (403,):
        category = "permission_denied"
    elif http_status == 429:
        category = "rate_limited"
    else:
        category = "invalid_request"

    message, action, retryable = _CATEGORIES[category]
    return {
        "category": category,
        "message": message,
        "action": action,
        "provider_code": code,
        "provider_subcode": subcode,
        "retryable": retryable,
    }


def _failure(category: str, **extra) -> dict:
    message, action, retryable = _CATEGORIES[category]
    return {"error": message, "category": category, "action": action, "retryable": retryable, **extra}


def _digits(value: str | None) -> str:
    return re.sub(r"\D", "", value or "")


def numbers_match(a: str | None, b: str | None) -> bool:
    """Compare two phone numbers by their last 10 digits."""
    da, db_ = _digits(a), _digits(b)
    return bool(da) and bool(db_) and da[-10:] == db_[-10:]


@dataclass
class DeliveryContext:
    """Where to record an outbound patient message for delivery tracking."""

    db: AsyncSession
    doctor_id: uuid.UUID
    purpose: str
    appointment_id: uuid.UUID | None = None
    conversation_id: uuid.UUID | None = None
    # Skip the send when this appointment already has a successful message
    # for the same purpose (prevents duplicate confirmations/reminders).
    dedupe: bool = False


class WhatsAppService:
    """Handles all outbound WhatsApp messaging via the Meta Cloud API."""

    @property
    def api_url(self) -> str:
        return settings.WHATSAPP_API_URL.rstrip("/")

    @property
    def token(self) -> str:
        return settings.WHATSAPP_API_TOKEN

    @property
    def phone_number_id(self) -> str:
        return settings.WHATSAPP_PHONE_NUMBER_ID

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"}

    @property
    def is_connected(self) -> bool:
        """True when credentials are configured. Not proof that Meta accepts them."""
        return bool(self.token and self.phone_number_id)

    # ------------------------------------------------------------------ sending

    async def send_message(
        self,
        to: str,
        message: str,
        phone_number_id: str = None,
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send a plain text WhatsApp message.

        Args:
            to: Recipient phone number in E.164 digits (e.g. 919876543210)
            message: Text content to send
            phone_number_id: WhatsApp Business phone number ID
            delivery: Optional context to record delivery status for the clinic
        """
        payload = {
            "messaging_product": "whatsapp",
            "to": _digits(to),
            "type": "text",
            "text": {"body": message},
        }
        return await self._send(payload, phone_number_id, delivery)

    async def send_template_message(
        self,
        to: str,
        template_name: str,
        params: list[str],
        phone_number_id: str = "",
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send a pre-approved WhatsApp template message."""
        components = []
        if params:
            components.append({
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)} for p in params],
            })
        payload = {
            "messaging_product": "whatsapp",
            "to": _digits(to),
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": settings.WHATSAPP_TEMPLATE_LANGUAGE or "en"},
                "components": components,
            },
        }
        return await self._send(payload, phone_number_id, delivery)

    async def send_business_initiated(
        self,
        to: str,
        text: str,
        template_name: str,
        template_params: list[str],
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send a message the patient did not just ask for.

        Uses the approved template when configured, because Meta drops
        free-form text outside the 24-hour customer service window.
        """
        if template_name:
            return await self.send_template_message(to, template_name, template_params, delivery=delivery)
        return await self.send_message(to, text, delivery=delivery)

    async def _send(self, payload: dict, phone_number_id: str | None, delivery: DeliveryContext | None = None) -> dict:
        if delivery is not None and delivery.dedupe and delivery.appointment_id is not None:
            existing = await self._existing_success(delivery)
            if existing is not None:
                logger.info("WhatsApp %s already sent for appointment; skipping duplicate", delivery.purpose)
                return {"messages": [{"id": existing}], "deduplicated": True}

        result = await self._post(payload, phone_number_id)
        if delivery is not None:
            await self._record(delivery, payload.get("to", ""), result)
        return result

    async def _post(self, payload: dict, phone_number_id: str | None) -> dict:
        sender_id = phone_number_id or self.phone_number_id
        if not self.token or not sender_id:
            return _failure("not_configured")
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{self.api_url}/{sender_id}/messages",
                    json=payload, headers=self.headers, timeout=30,
                )
        except httpx.HTTPError as exc:
            logger.warning("WhatsApp transport failed: %s", type(exc).__name__)
            # A timeout can occur after Meta accepted the request, so never retry.
            return _failure("outcome_unknown")

        data = _json(response)
        if response.is_success and data.get("messages"):
            return data

        info = classify_meta_error(response.status_code, data.get("error"))
        logger.warning(
            "WhatsApp send failed: HTTP %s, Meta code=%s subcode=%s category=%s",
            response.status_code, info["provider_code"], info["provider_subcode"], info["category"],
        )
        return {
            "error": info["message"],
            "category": info["category"],
            "action": info["action"],
            "status_code": response.status_code,
            "provider_code": info["provider_code"],
            "retryable": info["retryable"],
        }

    async def _existing_success(self, delivery: DeliveryContext) -> str | None:
        from app.models.message_delivery import MessageDelivery, SUCCESSFUL_STATUSES

        try:
            row = await delivery.db.scalar(
                select(MessageDelivery).where(
                    MessageDelivery.appointment_id == delivery.appointment_id,
                    MessageDelivery.purpose == delivery.purpose,
                    MessageDelivery.status.in_(SUCCESSFUL_STATUSES),
                ).limit(1)
            )
        except Exception as exc:  # tracking must never block patient messaging
            logger.warning("Delivery dedupe lookup failed: %s", type(exc).__name__)
            return None
        return (row.provider_message_id or "") if row is not None else None

    async def _record(self, delivery: DeliveryContext, recipient: str, result: dict) -> None:
        from app.models.message_delivery import MessageDelivery

        messages = result.get("messages") or []
        wamid = messages[0].get("id") if messages and isinstance(messages[0], dict) else None
        if wamid:
            status, category, code = "accepted", None, None
        elif result.get("category") == "outcome_unknown":
            status, category, code = "unknown", "outcome_unknown", None
        else:
            status, category, code = "rejected", result.get("category"), result.get("provider_code")
        row = MessageDelivery(
            doctor_id=delivery.doctor_id,
            appointment_id=delivery.appointment_id,
            conversation_id=delivery.conversation_id,
            purpose=delivery.purpose,
            provider_message_id=wamid,
            recipient_last4=_digits(recipient)[-4:] or None,
            status=status,
            error_category=category,
            error_code=code,
            error_detail=(result.get("error") or None) if not wamid else None,
        )
        try:
            async with delivery.db.begin_nested():
                delivery.db.add(row)
        except Exception as exc:
            logger.warning("Could not record WhatsApp delivery: %s", type(exc).__name__)

    # ------------------------------------------------------- read-only checks

    async def check_connection(self, expected_number: str | None = None) -> dict:
        """Verify WhatsApp setup with read-only Graph API calls. Sends nothing.

        Returns ``{"ok", "category", "message", "action", "checks", ...}``.
        ``ok`` is True only when Meta confirms the token and phone number.
        """
        checks: list[dict] = []
        result: dict = {"ok": False, "checks": checks}

        if not self.token or not self.phone_number_id:
            missing = [n for n, v in (("WHATSAPP_API_TOKEN", self.token),
                                      ("WHATSAPP_PHONE_NUMBER_ID", self.phone_number_id)) if not v]
            checks.append({"name": "configuration", "ok": False, "detail": f"Missing: {', '.join(missing)}"})
            return {**result, **_summary("not_configured")}
        checks.append({"name": "configuration", "ok": True, "detail": "Token and phone number ID are set"})

        async with httpx.AsyncClient(timeout=15) as client:
            # 1. Token introspection (needs the Meta app credentials).
            token_info = await self._debug_token(client)
            if token_info is not None:
                result["token"] = token_info
                if not token_info["is_valid"]:
                    category = "token_expired" if token_info.get("expired") else "token_invalid"
                    checks.append({"name": "token", "ok": False, "detail": _CATEGORIES[category][0]})
                    return {**result, **_summary(category)}
                missing_scopes = [s for s in REQUIRED_SCOPES if s not in token_info["scopes"]]
                checks.append({
                    "name": "token",
                    "ok": not missing_scopes,
                    "detail": (
                        f"Missing permissions: {', '.join(missing_scopes)}" if missing_scopes
                        else ("Never expires" if token_info["never_expires"] else "Valid, but expires")
                    ),
                })
                if missing_scopes:
                    return {**result, **_summary("permission_denied")}

            # 2. Phone number lookup — proves token + phone number ID + asset access.
            phone = await self._graph_get(
                client, self.phone_number_id,
                {"fields": "display_phone_number,verified_name,code_verification_status,"
                           "quality_rating,name_status,platform_type,status"},
            )
            if "error" in phone:
                checks.append({"name": "phone_number", "ok": False, "detail": phone["error"]["message"]})
                return {**result, **{k: phone["error"][k] for k in ("category", "message", "action")}}
            result["phone_number"] = {
                "display_phone_number": phone.get("display_phone_number"),
                "verified_name": phone.get("verified_name"),
                "quality_rating": phone.get("quality_rating"),
                "name_status": phone.get("name_status"),
                "status": phone.get("status"),
                "platform_type": phone.get("platform_type"),
            }
            checks.append({"name": "phone_number", "ok": True,
                           "detail": f"{phone.get('verified_name') or 'Business'} {phone.get('display_phone_number') or ''}".strip()})

            blocking: str | None = None
            if phone.get("platform_type") and phone.get("platform_type") != "CLOUD_API":
                blocking = "number_not_registered"
            elif str(phone.get("status") or "").upper() in ("BANNED", "RESTRICTED", "FLAGGED", "DISCONNECTED"):
                blocking = "account_restricted"
            if blocking:
                checks.append({"name": "registration", "ok": False, "detail": _CATEGORIES[blocking][0]})
                return {**result, **_summary(blocking)}

            warnings: list[str] = []

            # Detect Meta test phone numbers (+1 555 xxx xxxx) which can only
            # reach 5 pre-approved recipients and cannot receive inbound messages
            # from real patients.
            display = _digits(phone.get("display_phone_number"))
            is_test_number = display.startswith("1555") and len(display) == 11
            if is_test_number:
                warnings.append("test_number")
                checks.append({
                    "name": "production_readiness",
                    "ok": False,
                    "detail": (
                        "You are using a Meta test phone number (+1 555 …). It can only send "
                        "to 5 pre-approved numbers and cannot receive real patient messages. "
                        "To go live: register your own business phone number in WhatsApp Manager → "
                        "Phone numbers, then update WHATSAPP_PHONE_NUMBER_ID in Render."
                    ),
                })
            else:
                code_status = str(phone.get("code_verification_status") or "").upper()
                if code_status and code_status not in ("VERIFIED", "NOT_VERIFIED"):
                    checks.append({"name": "production_readiness", "ok": None,
                                   "detail": f"Phone verification status: {code_status}"})
                else:
                    checks.append({"name": "production_readiness", "ok": True,
                                   "detail": "Using a production phone number"})

            if str(phone.get("name_status") or "").upper() in ("DECLINED", "PENDING_REVIEW", "NONE", "EXPIRED"):
                warnings.append("display_name_not_approved")

            # 3. Webhook subscription on the WhatsApp Business Account.
            waba_id = settings.WHATSAPP_BUSINESS_ACCOUNT_ID or (token_info or {}).get("waba_id")
            if waba_id:
                subs = await self._graph_get(client, f"{waba_id}/subscribed_apps", {})
                if "error" in subs:
                    checks.append({"name": "webhook_subscription", "ok": False, "detail": subs["error"]["message"]})
                else:
                    subscribed = bool(subs.get("data"))
                    checks.append({"name": "webhook_subscription", "ok": subscribed,
                                   "detail": "App subscribed" if subscribed else _CATEGORIES["webhook_not_subscribed"][0]})
                    if not subscribed:
                        warnings.append("webhook_not_subscribed")
            else:
                checks.append({"name": "webhook_subscription", "ok": None,
                               "detail": "Not checked: set WHATSAPP_BUSINESS_ACCOUNT_ID"})

        # 4. Inbound routing: Meta's number must match the clinic's saved number.
        if expected_number is not None:
            matches = numbers_match(expected_number, phone.get("display_phone_number"))
            checks.append({
                "name": "inbound_routing",
                "ok": matches,
                "detail": "Clinic WhatsApp number matches Meta" if matches else (
                    "The WhatsApp number saved in Settings does not match the number Meta reports "
                    f"({phone.get('display_phone_number')}). Incoming patient messages will not be "
                    "routed to this clinic. Update the number in Settings."
                ),
            })
            if not matches:
                result.update(ok=False, category="routing_mismatch",
                              message="Clinic WhatsApp number does not match the Meta business number",
                              action="Set your clinic WhatsApp number in Settings to "
                                     f"{phone.get('display_phone_number')}.")
                result["warnings"] = warnings
                return result

        result.update(ok=True, category="ok", message="Meta confirmed the WhatsApp token and phone number",
                      action=None, warnings=warnings)
        if warnings:
            result["warning_details"] = [{"category": w, "message": _CATEGORIES[w][0], "action": _CATEGORIES[w][1]}
                                         for w in warnings]
        return result

    async def _graph_get(self, client: httpx.AsyncClient, path: str, params: dict) -> dict:
        try:
            response = await client.get(f"{self.api_url}/{path}", params=params, headers=self.headers)
        except httpx.HTTPError as exc:
            logger.warning("WhatsApp check transport failed: %s", type(exc).__name__)
            return {"error": {**classify_meta_error(503, {"code": 2})}}
        data = _json(response)
        if response.is_success and "error" not in data:
            return data
        info = classify_meta_error(response.status_code, data.get("error"))
        logger.warning("WhatsApp check failed: HTTP %s, Meta code=%s category=%s",
                       response.status_code, info["provider_code"], info["category"])
        return {"error": info}

    async def _debug_token(self, client: httpx.AsyncClient) -> dict | None:
        app_id = settings.WHATSAPP_APP_ID or settings.META_APP_ID
        app_secret = settings.WHATSAPP_APP_SECRET or settings.META_APP_SECRET
        if not (app_id and app_secret):
            return None
        try:
            response = await client.get(
                f"{self.api_url}/debug_token",
                params={"input_token": self.token,
                        "access_token": f"{app_id}|{app_secret}"},
            )
        except httpx.HTTPError as exc:
            logger.warning("WhatsApp token introspection failed: %s", type(exc).__name__)
            return None
        data = _json(response).get("data")
        if not response.is_success or not isinstance(data, dict):
            # The app credentials themselves may be wrong; fall back to the phone lookup.
            logger.warning("WhatsApp token introspection unavailable: HTTP %s", response.status_code)
            return None
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        expires_at = data.get("expires_at")
        waba_id = None
        for scope in data.get("granular_scopes") or []:
            if scope.get("scope") == "whatsapp_business_management" and scope.get("target_ids"):
                waba_id = scope["target_ids"][0]
        return {
            "is_valid": bool(data.get("is_valid")),
            "expired": error.get("subcode") == 463 or error.get("code") == 190 and "expire" in str(error.get("message", "")).lower(),
            "type": data.get("type"),
            "never_expires": expires_at == 0,
            "expires_at": expires_at or None,
            "scopes": list(data.get("scopes") or []),
            "waba_id": waba_id,
        }

    # -------------------------------------------------------- message helpers

    async def send_booking_confirmation(
        self,
        to: str,
        doctor_name: str,
        treatment: str,
        date_str: str,
        time_str: str,
        clinic_address: str,
        phone_number_id: str = "",
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send a formatted booking confirmation message with all appointment details."""
        maps_query = quote_plus(clinic_address)
        maps_link = f"https://www.google.com/maps/search/?api=1&query={maps_query}"

        message = (
            f"✅ *Appointment Confirmed!*\n\n"
            f"👨‍⚕️ *Doctor:* {doctor_name}\n"
            f"🏥 *Treatment:* {treatment}\n"
            f"📅 *Date:* {date_str}\n"
            f"🕐 *Time:* {time_str}\n"
            f"📍 *Location:* {clinic_address}\n"
            f"🗺️ *Directions:* {maps_link}\n\n"
            f"Please arrive 10 minutes early. "
            f"Reply CANCEL to cancel or RESCHEDULE to change the time."
        )
        return await self.send_message(to, message, phone_number_id, delivery=delivery)

    async def send_reminder(
        self,
        to: str,
        doctor_name: str,
        treatment: str,
        time_str: str,
        hours_until: int,
        phone_number_id: str = "",
        date_str: str = "",
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send an appointment reminder (template when configured)."""
        if hours_until >= 24:
            message = (
                f"🔔 *Appointment Reminder — Tomorrow*\n\n"
                f"Hi! Just a reminder that you have an appointment with "
                f"*{doctor_name}* for *{treatment}* tomorrow at *{time_str}*.\n\n"
                f"Reply CONFIRM to confirm or RESCHEDULE to change."
            )
        else:
            message = (
                f"🔔 *Appointment in {hours_until} hours*\n\n"
                f"Your appointment with *{doctor_name}* for *{treatment}* "
                f"is at *{time_str}* today. See you soon!\n\n"
                f"Reply CANCEL if you can't make it."
            )
        return await self.send_business_initiated(
            to, message, settings.WHATSAPP_REMINDER_TEMPLATE,
            [doctor_name, treatment, date_str or ("tomorrow" if hours_until >= 24 else "today"), time_str],
            delivery=delivery,
        )

    def format_slots_message(self, slots: list[dict]) -> str:
        """Format available time slots into a numbered list for patient selection."""
        if not slots:
            return (
                "Sorry, there are no available slots for that date. "
                "Would you like to check another date?"
            )

        lines = ["Here are the available slots:\n"]
        for i, slot in enumerate(slots, 1):
            start = slot.get("start", "")
            if "T" in start:
                start = start.split("T")[1][:5]
            end = slot.get("end", "")
            if "T" in end:
                end = end.split("T")[1][:5]
            lines.append(f"  {i}. {start} — {end}")

        lines.append("\nReply with the slot number to book (e.g. *1* or *3*).")
        return "\n".join(lines)

    async def send_feedback_request(
        self,
        to: str,
        doctor_name: str,
        treatment: str,
        clinic_name: str,
        google_review_link: str = "",
        phone_number_id: str = "",
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send a post-visit feedback request (rating first, review link later)."""
        message = (
            f"Hi! 👋 Thank you for visiting *{clinic_name}* today for your *{treatment}*.\n\n"
            f"We hope you had a great experience with *{doctor_name}*! 🙏\n\n"
            f"How would you rate your visit?\n"
            f"⭐ Reply *5* — Excellent\n"
            f"⭐ Reply *4* — Good\n"
            f"⭐ Reply *3* — Average\n"
            f"⭐ Reply *2* — Below average\n"
            f"⭐ Reply *1* — Poor\n\n"
            f"Your feedback helps us improve! 💚"
        )
        return await self.send_message(to, message, phone_number_id, delivery=delivery)

    async def send_appointment_summary(
        self,
        to: str,
        doctor_name: str,
        treatment: str,
        notes: str = "",
        next_visit_date: str = "",
        phone_number_id: str = "",
        delivery: DeliveryContext | None = None,
    ) -> dict:
        """Send post-visit summary with treatment notes and next visit date."""
        message = (
            f"📋 *Visit Summary*\n\n"
            f"👨‍⚕️ Doctor: {doctor_name}\n"
            f"🏥 Treatment: {treatment}\n"
        )
        if notes:
            message += f"📝 Notes: {notes}\n"
        if next_visit_date:
            message += f"\n📅 *Next Visit:* {next_visit_date}\n"
            message += "We'll send you a reminder before your next appointment.\n"
        message += "\nThank you for trusting us with your care! 💚"
        return await self.send_message(to, message, phone_number_id, delivery=delivery)


def _json(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _summary(category: str) -> dict:
    message, action, _ = _CATEGORIES[category]
    return {"category": category, "message": message, "action": action}


whatsapp_service = WhatsAppService()
