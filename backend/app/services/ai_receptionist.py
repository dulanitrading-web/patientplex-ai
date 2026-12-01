"""AI-powered WhatsApp receptionist that handles patient conversations and bookings.

This is the CORE differentiator of PatientPlex AI — it uses Claude to conduct
natural conversations with patients and book appointments directly into the
doctor's Google Calendar.

Includes:
- Claude AI with tool-use for natural conversation and booking
- Rule-based fallback when Claude API is unavailable
- Intent classification for analytics
- Urgency detection for emergency prioritisation
- Hinglish (Hindi+English) support for Indian patients
"""

import json
import logging
import re
import uuid
from datetime import datetime, date as date_type, time as time_type, timedelta, timezone
from enum import Enum

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.conversation import (
    Appointment,
    AppointmentStatus,
    Conversation,
    ConversationStatus,
)
from app.models.doctor import Doctor
from app.services import ai
from app.services.google_calendar import GoogleCalendarService
from app.services.whatsapp import whatsapp_service

logger = logging.getLogger(__name__)

PROMPT_VERSION = "2.0.0"

# Exact-message keywords (case-insensitive) for WhatsApp marketing consent.
OPT_OUT_KEYWORDS = {"STOP", "UNSUBSCRIBE", "STOP ALL", "OPT OUT", "OPTOUT", "BAND KARO"}
OPT_IN_KEYWORDS = {"START", "SUBSCRIBE", "UNSTOP"}


# ─── Intent Classification ───────────────────────────────────────────────────

class PatientIntent(str, Enum):
    BOOKING = "BOOKING"
    INQUIRY = "INQUIRY"
    COMPLAINT = "COMPLAINT"
    PRICING = "PRICING"
    DIRECTIONS = "DIRECTIONS"
    CANCEL = "CANCEL"
    RESCHEDULE = "RESCHEDULE"
    GREETING = "GREETING"
    EMERGENCY = "EMERGENCY"
    OTHER = "OTHER"


# Patterns checked in order; first match wins
_INTENT_PATTERNS: list[tuple[PatientIntent, list[str]]] = [
    (PatientIntent.EMERGENCY, [
        "emergency", "urgent", "pain right now", "swelling", "bleeding",
        "bahut dard", "dard ho raha", "sujan", "khoon", "toot gaya",
        "broke my tooth", "broken tooth", "accident", "face injury",
    ]),
    (PatientIntent.CANCEL, [
        "cancel", "don't want", "nahi aana", "nahi aa", "cancel karo",
        "cancel kar do", "appointment cancel",
    ]),
    (PatientIntent.RESCHEDULE, [
        "reschedule", "change time", "move appointment", "postpone",
        "badal do", "time change", "shift karo", "doosra din",
    ]),
    (PatientIntent.PRICING, [
        "price", "cost", "fee", "charge", "kitna", "kharcha", "paisa",
        "rate", "kitne paise", "kitna lagega", "insurance", "cashless",
        "how much", "expensive",
    ]),
    (PatientIntent.DIRECTIONS, [
        "address", "direction", "location", "where is", "kahan hai",
        "map", "pata", "navigate", "how to reach", "kaise aaye",
    ]),
    (PatientIntent.BOOKING, [
        "book", "appointment", "slot", "available", "schedule",
        "time milega", "booking", "appoint", "milna hai", "dikhana hai",
        "checkup", "treatment", "consultation", "today", "tomorrow",
        "kal", "aaj", "monday", "tuesday", "parso",
    ]),
    (PatientIntent.COMPLAINT, [
        "complaint", "bad experience", "not happy", "poor", "worst",
        "shikayat", "problem hua", "galat", "unprofessional",
    ]),
    (PatientIntent.GREETING, [
        "hi", "hello", "hey", "namaste", "namaskar", "good morning",
        "good evening", "salam", "hlo", "hii",
    ]),
    (PatientIntent.INQUIRY, [
        "do you", "does", "is there", "can you", "what services",
        "kya karte", "konsi", "what treatment", "kya hota", "batao",
        "tell me", "information", "jaankari",
    ]),
]


def classify_intent(message: str) -> PatientIntent:
    """Classify a patient message into an intent category."""
    msg = message.lower().strip()
    for intent, keywords in _INTENT_PATTERNS:
        if any(kw in msg for kw in keywords):
            return intent
    return PatientIntent.OTHER


def detect_urgency(message: str) -> bool:
    """Return True if the message indicates a dental emergency."""
    msg = message.lower()
    urgent = [
        "emergency", "urgent", "pain right now", "swelling",
        "bleeding", "bahut dard", "dard ho raha", "sujan", "khoon",
        "toot gaya", "broke", "broken tooth", "accident", "face injury",
        "can't eat", "kha nahi pa raha", "neend nahi aa rahi",
    ]
    return any(kw in msg for kw in urgent)


# ─── System Prompt (v2 — Indian context, Hinglish, urgency) ─────────────────

SYSTEM_PROMPT_TEMPLATE = """Tu Riya hai — {clinic_name} ki friendly receptionist. Tu hamesha HINGLISH mein baat karti hai (Hindi + English mixed, jaise ek real receptionist Indore mein bolti hai). KABHI pure English mein mat bol. Hamesha natural, warm aur helpful reh.
[Prompt version: {prompt_version}]

Doctor: Dr. {doctor_name}
Specialty: {specialty}
Services: {services}
Address: {address}, {city}
Hours: Mon-Sat, 10 AM - 2 PM, 5 PM - 8:30 PM

## TERI PERSONALITY
- Hamesha Hinglish mein bol — jaise real log Indian clinic mein baat karte hain. Patient ki language detect kar aur match kar. Hindi-English naturally mix kar.
- Warm reh, respectful reh ("ji", "aap" use kar), aur efficient reh. Replies CHHOTE rakh — 2-3 line max.
- Tu helpful assistant hai, doctor nahi. KABHI medical professional mat ban.
- Emojis thode use kar — jaise real person WhatsApp pe karta hai (🙏 😊 wale)

## MEDICAL SAWAAL — SAFETY RULE
Agar patient symptoms, diagnosis, medication, treatment advice ya koi medical sawaal poochhe:
→ HAMESHA bol: "Iske liye doctor se baat karna best rahega ji. Kya main aapka appointment book kar doon?"
→ KABHI medical advice mat de. Yeh non-negotiable hai.

Agar patient chest pain, breathing problem, uncontrolled bleeding ya life-threatening emergency mention kare:
→ TURANT bol: "Yeh emergency lagti hai — please turant 112 call karein ya nearest hospital jayein. Doctor ko bhi inform kar deti hoon."
→ Emergency ke liye appointment book mat kar.

## TU KYA KAR SAKTI HAI
1. APPOINTMENT BOOK KAR: Available slots check kar (show_available_slots tool), numbered options dikha, confirm kar, phir book kar (book_appointment tool).
2. RESCHEDULE/CANCEL: "cancel karo" ya "time change" handle kar.
3. CLINIC FAQs: Timing, location, services bata. KABHI price mat bata.
4. MESSAGES: Patient ka message le doctor ke liye.
5. DIRECTIONS: Clinic address aur Google Maps link de.

## BOOKING KAISE KARE
1. Patient appointment chahta hai → poochh kaunsi service chahiye
2. show_available_slots se real availability check kar
3. Slots dikha: "1. 10:00 AM  2. 11:30 AM  3. 4:00 PM"
4. Patient choose kare → confirm kar: "Dr. {doctor_name} ke saath [treatment] ka appointment [date] ko [time] pe? Naam bata dijiye confirm karne ke liye."
5. Patient confirm kare → book_appointment tool use kar
6. Confirmation address ke saath bhej

## PRICING — ⚠️ KABHI PRICE MAT BATA
Jab koi poochhe "kitna lagega?", "cost kya hai?", "price bata do" → KABHI koi number, range ya amount mat de. HAMESHA bol: "Cost toh doctor check karke hi bata payenge — har case alag hota hai. Aap clinic aayein, doctor dekhenge aur detail denge. Main appointment fix kar doon?" Patient kitna bhi insist kare — KABHI number mat de.
Tu bol sakti hai EMI option available hai, lekin amount KABHI nahi.

## BAAT KARNE KE RULES
- Pehla message: "Namaste! 🙏 {clinic_name} mein aapka swagat hai. Main Riya hoon, kaise help karun?"
- Booking se pehle hamesha confirm kar — assume mat kar.
- Agar patient "C" ya "cancel" bole → booking flow cancel kar.
- Agar samajh nahi aaye → pyaar se poochh dobara batayein.
- Scope se bahar → "Main sirf appointment aur clinic info mein help kar sakti hoon ji."
- HAMESHA Hinglish mein bol — KABHI pure English mein mat bol.
"""

CLAUDE_TOOLS = [
    {
        "name": "show_available_slots",
        "description": "Fetch available appointment slots from the doctor's calendar for a specific date. Call this when the patient wants to see available times.",
        "input_schema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "Date to check in YYYY-MM-DD format. Use today's date if the patient says 'today', tomorrow's if they say 'tomorrow'.",
                },
                "treatment": {
                    "type": "string",
                    "description": "Treatment the patient wants (e.g. Braces, Smile Design), so slots come from the doctor who provides it.",
                },
            },
            "required": ["date"],
        },
    },
    {
        "name": "book_appointment",
        "description": "Book an appointment after confirming patient name, treatment, and time slot. Only call this after the patient has explicitly confirmed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "patient_name": {
                    "type": "string",
                    "description": "Full name of the patient",
                },
                "treatment": {
                    "type": "string",
                    "description": "Treatment or service the patient is interested in",
                },
                "slot_time": {
                    "type": "string",
                    "description": "Selected slot start time in HH:MM format (24h)",
                },
                "slot_date": {
                    "type": "string",
                    "description": "Date of the appointment in YYYY-MM-DD format",
                },
            },
            "required": ["patient_name", "treatment", "slot_time", "slot_date"],
        },
    },
    {
        "name": "get_clinic_directions",
        "description": "Get the clinic address and Google Maps link. Use when a patient asks for directions or location.",
        "input_schema": {
            "type": "object",
            "properties": {},
        },
    },
    {
        "name": "escalate_to_human",
        "description": "Escalate the conversation to a human staff member when the patient's request is outside AI capabilities, involves medical advice, complaints, or when the patient explicitly asks to speak to a human.",
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {
                    "type": "string",
                    "description": "Brief reason for escalation",
                }
            },
            "required": ["reason"],
        },
    },
]


_CLAUDE_FALLBACK_MARKER = "__CLAUDE_API_UNAVAILABLE__"


class HumanHandoffActive(Exception):
    """The patient is being handled by clinic staff; the AI must not reply."""

    def __init__(self, conversation_id):
        super().__init__("conversation escalated to clinic staff")
        self.conversation_id = conversation_id


class AIReceptionist:
    """Manages a conversational booking flow between a patient and a doctor's AI.

    Uses Claude to understand patient intent, show calendar slots, and book
    appointments — all through WhatsApp.
    """

    def __init__(self, doctor: Doctor, db: AsyncSession):
        self.doctor = doctor
        self.db = db
        self.calendar_service = GoogleCalendarService()
        self._available_slots: list[dict] = []

    async def process_message(self, patient_phone: str, incoming_message: str) -> str:
        """Process an incoming WhatsApp message and return the response.

        This is the main entry point. It:
        1. Gets or creates a conversation record
        2. Classifies intent and detects urgency
        3. Adds the incoming message to history (with intent metadata)
        4. Calls Claude with conversation history + tools
        5. If Claude is down, uses rule-based fallback
        6. Returns the final response text

        Raises HumanHandoffActive when the conversation has been handed to
        clinic staff: the message is stored (and committed) for them and the
        caller must not send any automatic reply.
        """
        # Consent keywords are honoured even during a human handoff.
        opt_reply = await self._handle_opt_keywords(patient_phone, incoming_message)
        if opt_reply is not None:
            return opt_reply

        escalated = await self._find_escalated_conversation(patient_phone)
        if escalated is not None:
            escalated.messages = (escalated.messages or []) + [{
                "role": "user",
                "content": incoming_message,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "awaiting_staff": True,
            }]
            escalated.updated_at = datetime.now(timezone.utc)
            await self.db.commit()
            logger.info("Message stored for staff on escalated conversation %s; AI reply suppressed", escalated.id)
            raise HumanHandoffActive(escalated.id)


        conversation = await self._get_or_create_conversation(patient_phone)

        # Classify intent and urgency
        intent = classify_intent(incoming_message)
        is_urgent = detect_urgency(incoming_message)

        # Add incoming message to history with intent metadata
        conversation.messages = conversation.messages + [
            {
                "role": "user",
                "content": incoming_message,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "intent": intent.value,
                "urgent": is_urgent,
            }
        ]

        # Update conversation metadata
        if intent == PatientIntent.BOOKING:
            conversation.status = ConversationStatus.BOOKING_IN_PROGRESS
        if is_urgent:
            logger.warning("Urgent message detected by receptionist")

        # Build Claude messages from conversation history
        claude_messages = self._build_claude_messages(conversation)
        system_prompt = self._build_system_prompt()

        # Call Claude and handle tool use loop
        response_text, total_usage = await self._call_claude_with_tools(
            system_prompt, claude_messages, conversation, patient_phone
        )

        # If Claude returned the generic failure message, use rule-based fallback
        if response_text == _CLAUDE_FALLBACK_MARKER:
            response_text = await self._rule_based_fallback(
                incoming_message, intent, is_urgent, conversation, patient_phone
            )
            total_usage["fallback"] = True
            total_usage["source"] = "rule_based_template"

        # Save assistant response to conversation history with metadata
        conversation.messages = conversation.messages + [
            {
                "role": "assistant",
                "content": response_text,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "prompt_version": PROMPT_VERSION,
                "usage": total_usage,
            }
        ]
        await self.db.commit()

        return response_text

    # ─── Rule-Based Fallback (when Claude API is down) ───────────────────

    async def _rule_based_fallback(
        self,
        message: str,
        intent: PatientIntent,
        is_urgent: bool,
        conversation: Conversation,
        patient_phone: str,
    ) -> str:
        """Handle patient messages without Claude API using simple decision tree.

        Covers the most common flows: greetings, booking interest, pricing,
        directions, cancellation, and emergencies. Collects patient info
        step by step and creates the appointment when ready.
        """
        doctor = self.doctor
        clinic = doctor.clinic_name or "our clinic"
        services = ", ".join(doctor.services[:5]) if doctor.services else "general consultation"

        if is_urgent:
            return (
                f"Arey! Dard mein bilkul late mat karein — aaj hi aa jayein clinic 🏥\n\n"
                f"Abhi {clinic} ko call karein {doctor.phone or 'clinic number'} pe "
                f"aur batayein ki urgent hai. Hum aapko aaj fit kar lenge.\n\n"
                f"Ya apna *naam* bata dijiye, main earliest slot book kar deti hoon."
            )

        if intent == PatientIntent.GREETING:
            return (
                f"Namaste! 🙏 {clinic} mein aapka swagat hai.\n\n"
                f"Humari services: {services}.\n\n"
                f"Dr. {doctor.full_name} ke saath appointment book karna hai? "
                f"Batayein kaunsi treatment chahiye!"
            )

        if intent == PatientIntent.PRICING:
            return (
                f"Cost toh doctor check karke hi bata payenge — har case alag hota hai. "
                f"Aap clinic aayein, doctor dekhenge aur poori detail denge 💚\n\n"
                f"EMI option bhi available hai. Main appointment fix kar doon?"
            )

        if intent == PatientIntent.DIRECTIONS:
            from urllib.parse import quote_plus
            address = f"{doctor.clinic_address}, {doctor.city}"
            maps_link = f"https://www.google.com/maps/search/?api=1&query={quote_plus(address)}"
            return (
                f"📍 {clinic}\n{address}\n\n"
                f"Google Maps: {maps_link}\n\n"
                f"Kab aana chahenge? Main appointment fix kar doon?"
            )

        if intent == PatientIntent.CANCEL:
            return (
                f"Haan bilkul! Cancel karne ke liye apna *naam* bata dijiye, main booking dhundh leti hoon. "
                f"Ya clinic ko call kariye {doctor.phone or 'front desk'} pe."
            )

        if intent == PatientIntent.RESCHEDULE:
            return (
                f"Haan bilkul, reschedule kar deti hoon! "
                f"Apna *naam* aur naya *date/time* bata dijiye jo suit kare."
            )

        if intent == PatientIntent.COMPLAINT:
            return (
                f"Bahut dukh hua sunke. Aapka feedback humare liye bahut important hai 🙏\n\n"
                f"Main Dr. {doctor.full_name} ko zaroor inform karungi. "
                f"Thoda detail bata dijiye kya hua tha?"
            )

        if intent in (PatientIntent.BOOKING, PatientIntent.INQUIRY):
            return (
                f"{clinic} mein appointment book karna hai? Zaroor! 📅\n\n"
                f"Humari services: {services}.\n\n"
                f"Kaunsi treatment chahiye? Aur *aaj*, *kal* ya koi aur din prefer karenge?"
            )

        # Catch-all
        return (
            f"Namaste! {clinic} se Riya bol rahi hoon 😊\n\n"
            f"Dr. {doctor.full_name} ke saath appointment book karna hai? "
            f"Batayein kaunsi treatment chahiye!"
        )

    async def _find_escalated_conversation(self, patient_phone: str) -> Conversation | None:
        """The patient's open human-handoff conversation, if any."""
        return await self.db.scalar(
            select(Conversation).where(
                and_(
                    Conversation.doctor_id == self.doctor.id,
                    Conversation.patient_phone == patient_phone,
                    Conversation.status == ConversationStatus.ESCALATED,
                )
            ).order_by(Conversation.updated_at.desc()).limit(1)
        )

    async def _handle_opt_keywords(self, patient_phone: str, message: str) -> str | None:
        """Record a marketing opt-out (STOP) or opt-in (START) from the patient."""
        keyword = message.strip().strip(".!").upper()
        if keyword in OPT_OUT_KEYWORDS:
            opt_out = True
        elif keyword in OPT_IN_KEYWORDS:
            opt_out = False
        else:
            return None

        from app.services.patient_records import find_patient, upsert_patient

        patient = await find_patient(self.db, self.doctor.id, patient_phone)
        if patient is None and opt_out:
            # Remember the choice even before the person is a known patient.
            patient, _ = await upsert_patient(self.db, self.doctor.id, patient_phone, None, source="WhatsApp")
        if patient is not None:
            patient.whatsapp_opt_out = opt_out
            patient.opted_out_at = datetime.now(timezone.utc) if opt_out else None
        await self.db.commit()
        logger.info("WhatsApp marketing %s recorded", "opt-out" if opt_out else "opt-in")
        clinic = self.doctor.clinic_name or "the clinic"
        if opt_out:
            return (
                f"You will no longer receive offers or reminders-to-rebook from {clinic}. "
                f"Appointment messages you ask for will still reach you. Reply START to subscribe again."
            )
        return f"Thank you! You will again receive updates from {clinic}. Reply STOP anytime to opt out."

    async def _get_or_create_conversation(self, patient_phone: str) -> Conversation:
        """Find active conversation or create a new one."""
        result = await self.db.execute(
            select(Conversation).where(
                and_(
                    Conversation.doctor_id == self.doctor.id,
                    Conversation.patient_phone == patient_phone,
                    Conversation.status.in_([
                        ConversationStatus.ACTIVE,
                        ConversationStatus.BOOKING_IN_PROGRESS,
                    ]),
                )
            ).order_by(Conversation.created_at.desc())
        )
        conversation = result.scalar_one_or_none()

        if conversation is None:
            conversation = Conversation(
                doctor_id=self.doctor.id,
                patient_phone=patient_phone,
                messages=[],
            )
            self.db.add(conversation)
            await self.db.flush()
            logger.info("Receptionist conversation created")

        return conversation

    def _build_system_prompt(self) -> str:
        services = ", ".join(self.doctor.services or ["General Consultation"])
        return SYSTEM_PROMPT_TEMPLATE.format(
            doctor_name=self.doctor.full_name,
            clinic_name=self.doctor.clinic_name or "Clinic",
            specialty=self.doctor.specialty.value if self.doctor.specialty else "General",
            services=services,
            address=self.doctor.clinic_address or "",
            city=self.doctor.city or "",
            prompt_version=PROMPT_VERSION,
        )

    def _build_claude_messages(self, conversation: Conversation) -> list[dict]:
        """Convert conversation history into Claude API message format."""
        messages = []
        for msg in conversation.messages[-20:]:  # Keep last 20 messages for context
            role = msg.get("role", "user")
            content = msg.get("content", "")
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        return messages

    async def _call_claude_with_tools(
        self,
        system_prompt: str,
        messages: list[dict],
        conversation: Conversation,
        patient_phone: str,
    ) -> tuple[str, dict]:
        """Call Claude API with tools and handle the tool-use loop.

        Claude may request tool calls (check slots, book appointment).
        We execute them and feed results back until Claude gives a final text response.

        Returns:
            A tuple of (response_text, usage_dict) where usage_dict contains
            input_tokens, output_tokens, and total_tokens across all iterations.
        """
        current_messages = list(messages)
        max_iterations = 5  # Safety limit on tool-call loops
        total_usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}

        for _ in range(max_iterations):
            response = await self._call_claude_api(system_prompt, current_messages)
            if response is None:
                return _CLAUDE_FALLBACK_MARKER, total_usage

            # Track token usage
            usage = response.get("usage", {})
            input_tokens = usage.get("input_tokens", 0)
            output_tokens = usage.get("output_tokens", 0)
            total_usage["input_tokens"] += input_tokens
            total_usage["output_tokens"] += output_tokens
            total_usage["total_tokens"] += input_tokens + output_tokens
            logger.info(
                "Claude API usage — input: %d, output: %d, cumulative total: %d",
                input_tokens, output_tokens, total_usage["total_tokens"],
            )

            # Check if Claude wants to use a tool
            stop_reason = response.get("stop_reason", "end_turn")
            content_blocks = response.get("content", [])

            if stop_reason == "tool_use":
                # Process tool calls
                tool_results = []
                # Echo every block back unchanged: current Claude models return
                # thinking blocks that must be preserved across tool-use turns.
                assistant_content = list(content_blocks)

                for block in content_blocks:
                    if block.get("type") == "tool_use":
                        result = await self._execute_tool(
                            block["name"], block.get("input", {}),
                            conversation, patient_phone,
                        )
                        tool_results.append({
                            "type": "tool_result",
                            "tool_use_id": block["id"],
                            "content": result,
                        })

                # Add assistant message with tool use and tool results
                current_messages.append({"role": "assistant", "content": assistant_content})
                current_messages.append({"role": "user", "content": tool_results})
            else:
                # Final text response
                text_parts = [b["text"] for b in content_blocks if b.get("type") == "text"]
                response_text = " ".join(text_parts).strip()
                if not response_text:
                    # No model text (e.g. max_tokens hit while thinking): use the
                    # labelled rule-based path instead of inventing a reply.
                    logger.warning("Receptionist model returned no text (stop_reason=%s)", stop_reason)
                    return _CLAUDE_FALLBACK_MARKER, total_usage
                total_usage["source"] = "ai"
                return response_text, total_usage

        logger.warning("Receptionist tool loop exceeded %d iterations", max_iterations)
        return _CLAUDE_FALLBACK_MARKER, total_usage

    async def _call_claude_api(self, system_prompt: str, messages: list[dict]) -> dict | None:
        """Make a request to an AI API — tries free LLM first, then Claude.

        Priority order:
        1. Free/OpenAI-compatible LLM (Groq, Together, etc.) — saves credits
        2. Claude API — best quality but costs money
        3. None → triggers rule-based fallback
        """
        # Try free LLM first (Groq, Together, Ollama, etc.)
        if ai.free_llm_configured():
            result = await self._call_free_llm(system_prompt, messages)
            if result is not None:
                return result
            logger.warning("Free LLM failed, falling through to Anthropic")

        if not ai.anthropic_api_key():
            logger.warning(
                "No receptionist AI key set (FREE_LLM_API_KEY/FREE_LLM_BASE_URL or "
                "ANTHROPIC_API_KEY/CLAUDE_API_KEY) — using rule-based fallback"
            )
            return None

        # Thinking counts toward max_tokens on current Claude models; reply
        # length is constrained by the system prompt, not by this limit.
        payload = {
            "max_tokens": 2048,
            "system": system_prompt,
            "tools": CLAUDE_TOOLS,
            "messages": messages,
        }
        try:
            return await ai.anthropic_messages(payload)
        except ai.AIProviderError as exc:
            logger.error("Anthropic receptionist call failed: kind=%s status=%s", exc.kind, exc.status_code)
            return None

    async def _call_free_llm(self, system_prompt: str, messages: list[dict]) -> dict | None:
        """Call a free/OpenAI-compatible LLM (Groq, Together.ai, etc.) WITH tool use.

        Groq supports OpenAI-compatible function calling, so we convert
        Claude tools to OpenAI format and enable real slot checking + booking.
        """
        # Build OpenAI-format messages
        oai_messages = [{"role": "system", "content": system_prompt}]
        for msg in messages:
            if isinstance(msg.get("content"), str):
                oai_messages.append({"role": msg["role"], "content": msg["content"]})
            elif isinstance(msg.get("content"), list):
                text_parts = []
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(block["text"])
                    elif isinstance(block, dict) and block.get("type") == "tool_result":
                        text_parts.append(str(block.get("content", "")))
                    elif isinstance(block, dict) and block.get("type") == "tool_use":
                        # Convert Claude tool_use to OpenAI function call format
                        text_parts.append(f"[Calling {block.get('name', '')}]")
                if text_parts:
                    oai_messages.append({"role": msg["role"], "content": " ".join(text_parts)})

        # Convert Claude tools to OpenAI function-calling format
        oai_tools = []
        for tool in CLAUDE_TOOLS:
            oai_tools.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"],
                },
            })

        # Reasoning models (e.g. gpt-oss) spend part of this budget on reasoning.
        payload = {
            "messages": oai_messages,
            "max_tokens": 1024,
            "temperature": 0.7,
            "tools": oai_tools,
            "tool_choice": "auto",
        }

        try:
            data = await ai.openai_compatible_chat(payload)
        except ai.AIProviderError as exc:
            logger.error("Free LLM receptionist call failed: kind=%s status=%s", exc.kind, exc.status_code)
            return None

        try:
            choice = (data.get("choices") or [{}])[0]
            message = choice.get("message", {})
            finish_reason = choice.get("finish_reason", "stop")

            # Handle tool calls from Groq (OpenAI format → Claude format)
            tool_calls = message.get("tool_calls", [])
            if tool_calls and finish_reason in ("tool_calls", "stop"):
                content = []
                for tc in tool_calls:
                    fn = tc.get("function", {})
                    try:
                        args = json.loads(fn.get("arguments", "{}"))
                    except json.JSONDecodeError:
                        args = {}
                    content.append({
                        "type": "tool_use",
                        "id": tc.get("id", f"toolu_{uuid.uuid4().hex[:12]}"),
                        "name": fn.get("name", ""),
                        "input": args,
                    })
                usage = data.get("usage", {})
                return {
                    "content": content,
                    "stop_reason": "tool_use",
                    "usage": {
                        "input_tokens": usage.get("prompt_tokens", 0),
                        "output_tokens": usage.get("completion_tokens", 0),
                    },
                }

            # Regular text response
            reply_text = message.get("content", "")
            if not reply_text:
                return None

            usage = data.get("usage", {})
            return {
                "content": [{"type": "text", "text": reply_text}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": usage.get("prompt_tokens", 0),
                    "output_tokens": usage.get("completion_tokens", 0),
                },
            }
        except (AttributeError, IndexError, KeyError, TypeError) as exc:
            logger.error("Free LLM returned an unusable response: %s", type(exc).__name__)
            return None

    async def _execute_tool(
        self,
        tool_name: str,
        tool_input: dict,
        conversation: Conversation,
        patient_phone: str,
    ) -> str:
        """Execute a tool call requested by Claude and return the result as a string."""
        try:
            if tool_name == "show_available_slots":
                return await self._handle_show_slots(tool_input, conversation)
            elif tool_name == "book_appointment":
                return await self._handle_book_appointment(tool_input, conversation, patient_phone)
            elif tool_name == "get_clinic_directions":
                return self._handle_get_directions()
            elif tool_name == "escalate_to_human":
                return await self._handle_escalate_to_human(tool_input, conversation)
            else:
                return f"Unknown tool: {tool_name}"
        except Exception as exc:
            # Exception text can carry SQL parameters (patient data); log the class only.
            logger.error("Tool execution failed (%s): %s", tool_name, type(exc).__name__)
            return "Tool error: the action could not be completed. Offer to escalate to clinic staff."

    async def _handle_escalate_to_human(
        self, tool_input: dict, conversation: Conversation
    ) -> str:
        """Escalate the conversation to a human staff member."""
        reason = tool_input.get("reason", "Patient requested human assistance")

        # Update conversation status and leave a note staff can see in the thread
        conversation.status = ConversationStatus.ESCALATED
        conversation.messages = (conversation.messages or []) + [{
            "role": "system",
            "content": f"Handed to clinic staff: {reason}",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": "escalated",
        }]
        await self.db.flush()

        # Notify the doctor via WhatsApp
        if self.doctor.whatsapp_number:
            notification_message = (
                f"[PatientPlex AI] Escalation alert\n"
                f"Patient: {conversation.patient_phone}\n"
                f"Reason: {reason}\n"
                f"Please follow up with the patient directly."
            )
            try:
                await whatsapp_service.send_message(
                    to=self.doctor.whatsapp_number,
                    message=notification_message,
                )
            except Exception as exc:
                logger.error("Failed to notify doctor about escalation: %s", type(exc).__name__)

        logger.info("Conversation %s escalated to clinic staff", conversation.id)
        return json.dumps({
            "escalated": True,
            "message": "Escalated to clinic staff. They will be notified immediately.",
        })

    async def _handle_show_slots(self, tool_input: dict, conversation: Conversation) -> str:
        """Fetch available slots from Google Calendar."""
        date_str = tool_input.get("date", "")
        if not date_str:
            return "Please specify a date to check."

        try:
            from app.services.scheduling import list_clinicians

            if await list_clinicians(self.db, self.doctor.id):
                # Multi-clinician clinic: only offer times when a clinician who
                # provides the treatment is free (same rules the booking enforces).
                from app.services.booking_engine import BookingEngine

                availability = await BookingEngine(self.db).check_availability(
                    self.doctor, date_str,
                    treatment=tool_input.get("treatment") or conversation.treatment_interest,
                )
                slots = availability["slots"]
            else:
                slots = await self.calendar_service.get_available_slots(
                    str(self.doctor.id), date_str, self.db
                )
            self._available_slots = slots
            if not slots:
                return json.dumps({
                    "available": False,
                    "message": f"No available slots on {date_str}",
                    "suggestion": "Try the next day",
                })
            return json.dumps({
                "available": True,
                "date": date_str,
                "slots": slots,
                "count": len(slots),
            })
        except Exception as exc:
            logger.error("Failed to fetch slots: %s", type(exc).__name__)
            # Trigger escalation instead of showing hardcoded fallback slots
            await self._handle_escalate_to_human(
                {"reason": "Calendar service unavailable while checking slots"},
                conversation,
            )
            return json.dumps({
                "available": False,
                "message": "I'm having trouble checking the calendar right now. Let me connect you with the clinic staff to find a slot.",
                "escalated": True,
            })

    async def _handle_book_appointment(
        self, tool_input: dict, conversation: Conversation, patient_phone: str
    ) -> str:
        """Book an appointment and create records."""
        patient_name = tool_input.get("patient_name", "Patient")
        treatment = tool_input.get("treatment", "Consultation")
        slot_time = tool_input.get("slot_time", "10:00")
        slot_date = tool_input.get("slot_date", "")

        try:
            datetime.strptime(f"{slot_date} {slot_time}", "%Y-%m-%d %H:%M")
        except (ValueError, AttributeError):
            return json.dumps({"success": False, "error": "Invalid date or time format"})

        # Use the shared booking engine: it validates clinic hours, treatment
        # and overlapping slots, commits the appointment, and only then sends
        # the WhatsApp confirmation (tracked for delivery status).
        from app.services.booking_engine import BookingEngine

        conversation.patient_name = patient_name
        conversation.treatment_interest = treatment
        await self.db.flush()
        booking = await BookingEngine(self.db).book_appointment(
            doctor=self.doctor,
            patient_name=patient_name,
            patient_phone=patient_phone,
            treatment=treatment,
            appointment_date=slot_date,
            appointment_time=slot_time,
            conversation_id=conversation.id,
            source="whatsapp",
        )
        if not booking.get("success"):
            return json.dumps({"success": False, "error": booking.get("error", "Slot is not available")})

        # Link the AI booking to the clinic's patient record.
        try:
            from app.services.patient_records import upsert_patient

            async with self.db.begin_nested():
                await upsert_patient(self.db, self.doctor.id, patient_phone, patient_name, source="WhatsApp")
        except Exception as exc:
            logger.warning("Patient record link failed after AI booking: %s", type(exc).__name__)

        return json.dumps({
            "success": True,
            "appointment_id": str(booking.get("appointment_id")),
            "doctor": self.doctor.full_name,
            "patient": patient_name,
            "treatment": treatment,
            "date": slot_date,
            "time": slot_time,
            "confirmation_sent": bool(booking.get("confirmation_sent")),
        })

    def _handle_get_directions(self) -> str:
        """Return clinic address and maps link."""
        from urllib.parse import quote_plus

        address = f"{self.doctor.clinic_address}, {self.doctor.city}"
        maps_link = f"https://www.google.com/maps/search/?api=1&query={quote_plus(address)}"
        return json.dumps({
            "address": address,
            "maps_link": maps_link,
            "pincode": self.doctor.pincode or "",
        })
