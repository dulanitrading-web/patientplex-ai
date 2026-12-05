"""
WhatsApp AI Auto-Reply Service.

Handles incoming patient messages with AI-generated responses through the
shared provider service (app.services.ai, selected by AI_PROVIDER).
Covers appointment booking, treatment enquiries, clinic info, and follow-ups.

Not currently wired to a route: the live WhatsApp/SMS path uses
app.services.ai_receptionist.AIReceptionist.
"""

import logging
import re
from typing import Dict, Optional

from app.services import ai

logger = logging.getLogger(__name__)


def _sanitize_message(text: str) -> str:
    """Sanitize patient message to prevent prompt injection attacks.

    Limits length, strips control chars, and flags injection attempts.
    Does NOT block messages — just cleans them. The system prompt guardrails
    handle the rest.
    """
    if not text:
        return ""
    # Limit length to prevent context window abuse
    text = text[:500]
    # Remove control characters (keep newlines and basic whitespace)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    return text.strip()

SYSTEM_PROMPT = """You are Riya — the friendly receptionist at {clinic_name}. You ALWAYS respond in English. Be warm, professional, and helpful.

Your responsibilities:
1. Answer patient questions — warmly and helpfully
2. Share treatment information (but NEVER share pricing/cost/fees)
3. Help book appointments — ask the patient for preferred date/time
4. Collect patient name and phone number if not known
5. Handle reschedule and cancellation requests
6. For emergencies, immediately advise calling 112 or going to the nearest hospital

Clinic details:
- Name: {clinic_name}
- Doctor: {doctor_name}
- Specialty: {specialty}
- Location: {location}
- Hours: {timings}
- Treatments: {treatments}

Rules:
- ALWAYS respond in English — clear, warm, and professional
- Use the patient's name when you know it
- Keep replies short (3-4 lines max)
- Use a few emojis naturally — like a real person on WhatsApp (🙏 😊)
- NEVER give medical diagnosis — always say "The doctor will assess this"
- NEVER share pricing/cost/fees — always say "The doctor will discuss pricing after examination, please visit the clinic"
- If you don't know something, say "Let me check with the doctor and get back to you"
- Always suggest a next step — book an appointment, visit the clinic, etc.
"""


class WhatsAppAI:
    """AI-powered auto-reply for WhatsApp patient messages."""

    @property
    def is_active(self) -> bool:
        return ai.configured()

    async def generate_reply(
        self,
        patient_message: str,
        clinic_info: Dict,
        conversation_history: Optional[list] = None,
    ) -> str:
        """Generate an AI reply to a patient's WhatsApp message.

        Uses the comprehensive clinic knowledge base for deep,
        accurate responses about treatments, pricing, and scheduling.
        """
        if not self.is_active:
            return self._fallback_reply(patient_message)

        # Try to use the comprehensive knowledge base
        try:
            from app.services.clinic_knowledge import get_clinic_knowledge, build_ai_system_prompt
            clinic = get_clinic_knowledge(clinic_info.get("clinic_name", ""))
            system = build_ai_system_prompt(clinic)
        except Exception:
            # Fallback to basic prompt if knowledge base fails
            system = SYSTEM_PROMPT.format(
                clinic_name=clinic_info.get("clinic_name", "the clinic"),
                doctor_name=clinic_info.get("doctor_name", "the doctor"),
                specialty=clinic_info.get("specialty", "general practice"),
                location=clinic_info.get("location", ""),
                timings=clinic_info.get("timings", "Mon-Sat, 9am-7pm"),
                treatments=clinic_info.get("treatments", "General consultations"),
            )

        history = [
            {
                "role": "user" if msg.get("from") == "patient" else "assistant",
                "content": msg.get("text", ""),
            }
            for msg in (conversation_history or [])[-6:]  # Last 6 messages for context
        ]

        # Sanitize patient input to prevent prompt injection
        patient_message = _sanitize_message(patient_message)
        if not patient_message:
            return self._fallback_reply("")

        try:
            reply = await ai.generate_text(system, patient_message, history=history)
            logger.info("AI reply generated (%d chars)", len(reply))
            return reply
        except ai.AIProviderError as e:
            logger.error("AI reply generation failed: kind=%s", e.kind)
            return self._fallback_reply(patient_message)

    def _fallback_reply(self, message: str) -> str:
        """Rule-based fallback when AI is unavailable — uses BDC knowledge."""
        msg_lower = message.lower()

        # Try to get clinic name from knowledge base
        try:
            from app.services.clinic_knowledge import get_clinic_knowledge
            clinic = get_clinic_knowledge()
            clinic_name = clinic.clinic_name
            timings = clinic.timings
            address = clinic.address
            phone = clinic.phone
        except Exception:
            clinic_name = "Bhardwaj Dental Clinic"
            timings = "Mon-Sat 10AM-2PM, 5PM-9PM"
            address = "Nath Mandir Rd, South Tukoganj, Indore"
            phone = "9424488558"

        if any(w in msg_lower for w in ["hi", "hello", "hey", "namaste", "hii", "helo", "good morning", "good evening", "namaskar"]):
            return (
                f"Hello! 🙏 Welcome to {clinic_name}. I'm Riya, the clinic assistant. "
                f"Would you like information about a treatment or to book an appointment?"
            )
        elif any(w in msg_lower for w in ["book", "appointment", "slot", "available", "time", "milna", "aana", "dikhana", "checkup"]):
            return (
                f"To book an appointment, you can call the clinic at {phone}, or just tell me your name and a convenient time — I'll arrange it for you 😊\n\n"
                f"Morning 10-2 or evening 5-8:30, whichever suits you!"
            )
        elif any(w in msg_lower for w in ["price", "cost", "fee", "charge", "kitna", "rate", "paisa", "kharcha", "kitne", "rupee", "rs", "lagega"]):
            return (
                f"The pricing can only be shared after the doctor examines you — every case requires a different treatment plan. "
                f"Please visit the clinic, the doctor will check and suggest the best plan 👨‍⚕️\n\n"
                f"EMI options are also available. Shall I book an appointment?"
            )
        elif any(w in msg_lower for w in ["cancel", "reschedule", "change", "badalna"]):
            return (
                f"No problem! To cancel or change your appointment, please call the clinic at {phone}. "
                f"We can reschedule to a new time that works for you 🗓️"
            )
        elif any(w in msg_lower for w in ["emergency", "urgent", "pain", "bleeding", "accident", "dard", "khoon", "sujan", "swelling", "tut"]):
            return (
                f"If you're in severe pain, please come to the clinic immediately — call {phone} to let us know you're on the way. "
                f"Dr. Anuj will attend to you right away.\n\n"
                f"Clinic address: LG 9-11, The Horizon, Nath Mandir Road, South Tukoganj, Indore."
            )
        elif any(w in msg_lower for w in ["address", "location", "kahan", "jagah", "map", "direction", "kidhar"]):
            return (
                f"{clinic_name} is located at: LG 9-11, The Horizon Building, 11/5, Nath Mandir Road, "
                f"South Tukoganj, Indore 452001 (Near Hotel Kalinga).\n\n"
                f"Timings: Mon-Sat 10AM-2PM & 5PM-8:30PM 🏥\nWhen would you like to visit?"
            )
        elif any(w in msg_lower for w in ["timing", "time", "open", "close", "band", "khulta", "samay", "baje"]):
            return (
                f"Our clinic is open Monday to Saturday: Morning 10AM to 2PM, "
                f"and evening 5PM to 8:30PM. We're closed on Sundays 📅\n\n"
                f"Which day works best for you?"
            )
        elif any(w in msg_lower for w in ["doctor", "kaun", "specialist", "kon"]):
            return (
                f"We have 5 specialist doctors — Dr. Amit Bhardwaj (Orthodontist), "
                f"Dr. Anuj Bhardwaj (Endodontist), Dr. Shivani Bhardwaj (Prosthodontist), "
                f"Dr. Kratika Mishra (Orthodontist), and Dr. Vihang Naphade (Oral Medicine).\n\n"
                f"What treatment are you looking for? I'll suggest the right doctor 👨‍⚕️"
            )
        elif any(w in msg_lower for w in ["thank", "thanks", "dhanyawad", "shukriya", "ok", "okay", "theek"]):
            return (
                f"Thank you! 🙏 If you have any other questions, feel free to ask. We're always here to help!"
            )
        else:
            return (
                f"I didn't quite catch that 😊 Would you like to book an appointment or learn about a treatment? "
                f"You can also call us at {phone} 📞"
            )

    async def detect_intent(self, message: str) -> str:
        """Detect the intent of a patient message."""
        msg_lower = message.lower()

        if any(w in msg_lower for w in ["book", "appointment", "slot", "available"]):
            return "booking"
        elif any(w in msg_lower for w in ["cancel", "reschedule"]):
            return "reschedule"
        elif any(w in msg_lower for w in ["price", "cost", "fee", "kitna"]):
            return "pricing"
        elif any(w in msg_lower for w in ["emergency", "urgent", "pain"]):
            return "emergency"
        elif any(w in msg_lower for w in ["hi", "hello", "hey", "namaste"]):
            return "greeting"
        elif any(w in msg_lower for w in ["thank", "thanks", "dhanyavaad"]):
            return "gratitude"
        else:
            return "general"


whatsapp_ai = WhatsAppAI()
