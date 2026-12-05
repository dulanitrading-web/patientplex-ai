"""Clinic Knowledge Base — the brain behind every AI interaction.

Contains everything the AI receptionist needs to know about each clinic:
treatments, pricing, doctors, timings, FAQs, scripts, and objection handling.

This powers:
- WhatsApp AI auto-replies
- Exotel IVR greetings and call routing
- Missed call recovery messages
- Lead capture form responses
- Doctor notification summaries
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class Treatment:
    name: str
    name_hindi: str
    min_price: int
    max_price: int
    duration_minutes: int
    description: str
    benefits: List[str]
    faq: Dict[str, str]
    keywords: List[str]  # What patients might say


@dataclass
class ClinicProfile:
    clinic_name: str
    doctor_names: List[str]
    specialty: str
    tagline: str
    address: str
    city: str
    phone: str
    whatsapp: str
    timings: str
    closed_on: str
    google_maps_link: str
    treatments: List[Treatment]
    usp: List[str]  # Unique selling points
    faq: Dict[str, str]
    greeting_script: str
    missed_call_script: str
    follow_up_script: str
    objection_handling: Dict[str, str]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# BHARDWAJ DENTAL CLINIC — Complete Knowledge Base
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

BDC_TREATMENTS = [
    Treatment(
        name="Root Canal Treatment (RCT)",
        name_hindi="रूट कैनाल",
        min_price=5000,
        max_price=12000,
        duration_minutes=60,
        description="Painless single-sitting root canal treatment using rotary endodontics. Saves your natural tooth from extraction.",
        benefits=["Painless procedure", "Single sitting possible", "Save natural tooth", "German rotary instruments"],
        faq={
            "Does it hurt?": "No, we use advanced anesthesia. Most patients say they felt nothing during the procedure. We also offer sedation for anxious patients.",
            "How many sittings?": "Most cases done in a single sitting (1-2 hours). Complex cases may need 2 sittings.",
            "How long does it last?": "A properly done RCT with a good crown can last 15-20 years or even a lifetime with proper care.",
            "Do I need a cap after RCT?": "Yes, a dental crown (cap) is recommended after RCT to protect the tooth. We offer zirconia, PFM, and metal-free options.",
        },
        keywords=["root canal", "rct", "toothache", "tooth pain", "dard", "dant dard", "nerve treatment", "daant mein dard"],
    ),
    Treatment(
        name="Braces / Orthodontic Treatment",
        name_hindi="ब्रेसेज / तार",
        min_price=25000,
        max_price=60000,
        duration_minutes=45,
        description="Complete teeth alignment with metal braces, ceramic braces, or clear aligners. Transform your smile in 12-18 months.",
        benefits=["Free consultation", "0% EMI available", "Metal & ceramic options", "Clear aligners available"],
        faq={
            "How long does treatment take?": "Typically 12-18 months depending on the case. Some minor cases can be done in 6-8 months.",
            "Which type is best?": "Metal braces are most effective and affordable. Ceramic braces are less visible. Clear aligners are invisible but cost more.",
            "Is it painful?": "Mild discomfort for 3-5 days after adjustment. We provide wax and tips to manage it easily.",
            "What age is best?": "Braces work at any age! We treat patients from 12 to 60+ years.",
            "EMI available?": "Yes! 0% EMI available for 6-12 months. We also accept all major credit cards.",
        },
        keywords=["braces", "tedhe daant", "teeth alignment", "taar", "orthodontic", "clear aligner", "invisible braces"],
    ),
    Treatment(
        name="Teeth Cleaning & Polishing",
        name_hindi="दांत साफ करना / स्केलिंग",
        min_price=800,
        max_price=2500,
        duration_minutes=30,
        description="Professional scaling and polishing to remove tartar, stains, and plaque. Prevents gum disease and keeps your smile bright.",
        benefits=["30-minute procedure", "Removes tobacco/tea stains", "Prevents gum disease", "Recommended every 6 months"],
        faq={
            "Does it weaken teeth?": "No! This is a myth. Professional cleaning actually protects your teeth by removing harmful deposits.",
            "How often should I get it done?": "Every 6 months is ideal. If you smoke or chew tobacco, every 3-4 months.",
            "Will stains come back?": "They can if you consume a lot of tea/coffee/tobacco. Regular cleaning keeps them away.",
        },
        keywords=["cleaning", "scaling", "polish", "safai", "daag", "stain", "yellowing", "peele daant"],
    ),
    Treatment(
        name="Teeth Whitening",
        name_hindi="दांत सफेद करना",
        min_price=5000,
        max_price=15000,
        duration_minutes=60,
        description="Professional in-office teeth whitening that brightens your smile by 5-8 shades in just one hour. Safe and long-lasting.",
        benefits=["Results in 1 hour", "5-8 shades brighter", "Safe LED technology", "Lasts 1-2 years"],
        faq={
            "Is it safe?": "Yes, we use dentist-grade whitening gel with LED activation. Much safer than home remedies.",
            "How long does it last?": "Results last 1-2 years with proper care. Avoid excessive tea/coffee/smoking for best results.",
        },
        keywords=["whitening", "white teeth", "safed daant", "bleaching", "bright smile"],
    ),
    Treatment(
        name="Dental Implants",
        name_hindi="दांत का इम्प्लांट",
        min_price=25000,
        max_price=80000,
        duration_minutes=90,
        description="Permanent tooth replacement with titanium implants. Looks, feels, and functions like a natural tooth. Lifetime solution.",
        benefits=["Lifetime solution", "Looks like natural tooth", "Korean/German implants", "Free 3D CT scan"],
        faq={
            "Is it painful?": "Done under local anesthesia — you won't feel pain during the procedure. Mild soreness for 2-3 days after.",
            "How long does it take?": "The implant is placed in 30-45 minutes. The final crown goes on after 3-4 months of healing.",
            "Is it permanent?": "Yes! Dental implants are designed to last a lifetime with proper oral hygiene.",
            "What if I don't have enough bone?": "We offer bone grafting procedures. Many patients who were told 'no' elsewhere get successful implants here.",
        },
        keywords=["implant", "missing tooth", "toota daant", "replacement", "naqli daant", "permanent tooth"],
    ),
    Treatment(
        name="Crowns & Bridges",
        name_hindi="कैप और ब्रिज",
        min_price=3000,
        max_price=20000,
        duration_minutes=45,
        description="Dental caps (crowns) to protect damaged teeth and bridges to replace missing teeth. Zirconia, PFM, and metal-free options.",
        benefits=["Same-day temporary cap", "Natural appearance", "Zirconia/Metal-free options", "5-year warranty"],
        faq={
            "Which material is best?": "Zirconia is the gold standard — metal-free, natural-looking, and extremely strong. PFM is a budget-friendly option.",
            "How long do crowns last?": "Zirconia crowns last 15-20 years. PFM crowns last 10-15 years with proper care.",
        },
        keywords=["crown", "cap", "bridge", "topi", "broken tooth", "toota daant"],
    ),
    Treatment(
        name="Clear Aligners (Invisible Braces)",
        name_hindi="क्लियर अलाइनर",
        min_price=50000,
        max_price=150000,
        duration_minutes=30,
        description="Invisible teeth straightening with custom-made clear trays. No metal, no wires — just a beautiful smile transformation.",
        benefits=["Completely invisible", "Removable for eating", "No food restrictions", "Faster than traditional braces"],
        faq={
            "Are they really invisible?": "Yes! Clear aligners are virtually invisible. Most people won't even notice you're wearing them.",
            "How long does treatment take?": "Typically 6-14 months, faster than traditional braces for most cases.",
        },
        keywords=["aligner", "invisible", "clear braces", "no wire", "bina taar"],
    ),
    Treatment(
        name="Wisdom Tooth Extraction",
        name_hindi="अक्ल दाढ़ निकालना",
        min_price=2000,
        max_price=8000,
        duration_minutes=45,
        description="Safe and painless wisdom tooth removal by experienced oral surgeons. Impacted, partially erupted, or problematic wisdom teeth.",
        benefits=["Painless extraction", "Experienced surgeon", "Quick recovery", "Stitch removal in 7 days"],
        faq={
            "Is it painful?": "No, done under local anesthesia. You might feel pressure but no pain. We prescribe painkillers for 2-3 days after.",
            "Will my face swell?": "Some swelling is normal for 2-3 days. Ice packs and medication control it well.",
        },
        keywords=["wisdom tooth", "akkal daadh", "extraction", "daant nikalna", "swelling"],
    ),
    Treatment(
        name="Gum Treatment (Periodontics)",
        name_hindi="मसूड़ों का इलाज",
        min_price=3000,
        max_price=15000,
        duration_minutes=45,
        description="Treatment for bleeding gums, gum recession, and periodontal disease. Flap surgery, laser treatment, and gum grafting available.",
        benefits=["Laser treatment available", "Stop bleeding gums", "Prevent tooth loss", "Painless procedures"],
        faq={
            "Why do my gums bleed?": "Bleeding gums indicate gum disease (gingivitis/periodontitis). It's treatable but shouldn't be ignored.",
            "Can I lose teeth from gum disease?": "Yes, untreated gum disease is the #1 cause of tooth loss in adults. Early treatment can save all your teeth.",
        },
        keywords=["gum", "bleeding", "masude", "khoon", "loose tooth", "hilta daant"],
    ),
    Treatment(
        name="Smile Makeover",
        name_hindi="स्माइल मेकओवर",
        min_price=30000,
        max_price=200000,
        duration_minutes=90,
        description="Complete smile transformation combining veneers, whitening, crowns, and alignment. Custom-designed for your face shape.",
        benefits=["Complete transformation", "Custom digital design", "Before/after preview", "Celebrity-grade results"],
        faq={
            "What's included?": "Depends on your case — could include veneers, whitening, crowns, or aligners. We create a custom plan after examination.",
            "How long does it take?": "Simple makeovers take 2-3 visits. Complex cases may take a few weeks.",
        },
        keywords=["smile", "makeover", "cosmetic", "veneers", "sundar daant", "muskaan"],
    ),
    Treatment(
        name="Kids Dentistry (Pedodontics)",
        name_hindi="बच्चों के दांतों का इलाज",
        min_price=500,
        max_price=5000,
        duration_minutes=30,
        description="Gentle and child-friendly dental care. Cavity fillings, fluoride application, sealants, and space maintainers.",
        benefits=["Child-friendly clinic", "Painless fillings", "Fluoride treatment", "Fun dental visits"],
        faq={
            "At what age should I bring my child?": "First visit by age 1, or when the first tooth appears. Regular checkups from age 3.",
            "My child is scared of dentists": "We specialize in making dental visits fun! Our team is trained in pediatric behavior management.",
        },
        keywords=["kids", "child", "baby teeth", "bacche", "doodh ke daant", "cavity"],
    ),
]


BDC_PROFILE = ClinicProfile(
    clinic_name="Bhardwaj Dental Clinic",
    doctor_names=[
        "Dr. Amit Bhardwaj — Orthodontist (BDS, MDS Orthodontics, 26 yrs exp, World Federation of Orthodontists member) — Braces, Aligners, Jaw Correction",
        "Dr. Anuj Bhardwaj — Endodontist & Cosmetic Dentist (BDS, MDS, Diplomate Indian Board of Endodontics, RCPS Glasgow, 20 yrs exp, Director) — Root Canal, Smile Design, Cosmetic Fillings",
        "Dr. Shivani Bhardwaj — Prosthodontist (MDS, BDS, Topper in MDS) — Crowns, Bridges, Dentures, Implants",
        "Dr. Kratika Mishra — Orthodontist (BDS, MDS Orthodontics) — Invisible/Clear Braces, Fixed Orthodontics",
        "Dr. Vihang Naphade — Oral Medicine Specialist (MDS Oral Medicine & Radiology) — TMJ, Craniofacial Pain, Oral Diagnosis",
    ],
    specialty="Multi-specialty Dental Clinic — Orthodontics, Endodontics, Cosmetic, Prosthodontics, Oral Medicine",
    tagline="Indore's Most Trusted Dental Clinic — 20+ Years of Excellence",
    address="LG 9-11, The Horizon 11/5, Nath Mandir Road, South Tukoganj, Indore 452001 (Near Hotel Kalinga)",
    city="Indore",
    phone="9424488558",
    whatsapp="9424488558",
    timings="Mon-Sat: 10:00 AM - 2:00 PM, 5:00 PM - 8:30 PM",
    closed_on="Sunday",
    google_maps_link="https://maps.google.com/?q=Bhardwaj+Dental+Clinic+Indore",
    treatments=BDC_TREATMENTS,
    usp=[
        "5 specialist doctors under one roof",
        "20+ years of experience — established since 2004",
        "Award-winning — Outstanding Endodontist of the Year, Excellence in Microdentistry",
        "International credentials — RCPS Glasgow, Adjunct Faculty Indonesia",
        "478+ happy patients on Practo, 98% recommendation rate",
        "Painless treatments with latest technology",
        "Male and female dentists available",
        "Near Hotel Kalinga, South Tukoganj — easy to reach",
    ],
    faq={
        "Where is the clinic?": "LG 9-11, The Horizon building, Nath Mandir Road, South Tukoganj, Indore. Near Hotel Kalinga.",
        "What are the timings?": "Monday to Saturday: 10 AM - 2 PM and 5 PM - 8:30 PM. Sunday closed.",
        "Do you treat emergencies?": "Yes! For dental emergencies we see patients the same day — call us at 9424488558.",
        "Which doctor should I see?": "We have specialists for every dental need — tell us your concern and we'll connect you with the right doctor.",
        "Is parking available?": "Yes, road parking is available in front of the building on Nath Mandir Road. Easy to reach!",
    },
    greeting_script=(
        "Hello! Welcome to Bhardwaj Dental Clinic, Indore. "
        "Press 1 for an appointment. Press 2 for treatment information. "
        "Please hold to speak with our team."
    ),
    missed_call_script=(
        "Hello! 🙏 You just called Bhardwaj Dental Clinic — "
        "sorry we couldn't pick up.\n\n"
        "I'm Riya, the clinic assistant. "
        "I can book your appointment right now!\n\n"
        "What treatment are you looking for? Let me check the available slots for you. 😊\n\n"
        "📍 Nath Mandir Rd, South Tukoganj, Indore\n"
        "🕐 Mon-Sat 10AM-2PM, 5PM-9PM\n"
        "📞 9424488558"
    ),
    follow_up_script=(
        "Hi {patient_name}! 👋\n\n"
        "You enquired about {treatment} at Bhardwaj Dental Clinic {days_ago} days ago.\n\n"
        "Would you like to book an appointment? "
        "We have a {available_slot} slot available right now.\n\n"
        "Reply here or call us: 9424488558 📞"
    ),
    objection_handling={
        "too expensive": "I understand. When you visit, the doctor will give you complete details about treatment and costs. EMI options are also available. Why not start with a check-up first?",
        "need to think": "Of course! Take your time. Just remember — dental problems tend to get worse with delay. A check-up has no commitment, you can come and see for yourself.",
        "afraid of pain": "Your concern is completely valid! Our doctors use advanced painless techniques. Over 478 patients have given us a 98% rating on Practo — come experience it yourself.",
        "will come later": "Sure! When would you like to visit? I'll book a slot right now so you don't have to wait. We'll send you a reminder too.",
        "how much / kitna lagega": "The cost can only be determined after the doctor examines you — every case is different. Please visit the clinic, the doctor will check and give you all the details. Shall I book an appointment?",
        "other clinic is cheaper": "I completely understand. We have 5 specialist doctors, 20+ years of experience, and international training. Why not visit once and see the quality for yourself?",
        "no time": "We're open from 10AM to 8:30PM! Evening slots are available for working professionals too. I'll find a time that works for you.",
    },
)


def get_clinic_knowledge(clinic_name: str = "Bhardwaj Dental Clinic") -> ClinicProfile:
    """Get the knowledge base for a clinic.

    Currently returns BDC profile. In future, this will look up
    the clinic from the database based on the doctor's profile.
    """
    return BDC_PROFILE


def build_ai_system_prompt(clinic: ClinicProfile) -> str:
    """Build the complete AI receptionist system prompt from clinic knowledge."""

    treatment_list = ""
    for t in clinic.treatments:
        treatment_list += f"\n### {t.name}\n"
        treatment_list += f"- **Pricing**: Doctor will discuss after examination (varies by case)\n"
        treatment_list += f"- **Duration**: {t.duration_minutes} minutes\n"
        treatment_list += f"- **Description**: {t.description}\n"
        treatment_list += f"- **Benefits**: {', '.join(t.benefits)}\n"
        if t.faq:
            treatment_list += "- **Common questions**:\n"
            for q, a in t.faq.items():
                treatment_list += f"  - Q: {q}\n    A: {a}\n"

    faq_section = ""
    for q, a in clinic.faq.items():
        faq_section += f"- Q: {q}\n  A: {a}\n"

    objection_section = ""
    for obj, response in clinic.objection_handling.items():
        objection_section += f"- If patient says \"{obj}\": {response}\n"

    usp_section = "\n".join(f"- {u}" for u in clinic.usp)

    # Build doctor specialization lookup for routing
    doctor_section = ""
    for d in clinic.doctor_names:
        doctor_section += f"- {d}\n"

    treatment_names = ""
    for t in clinic.treatments:
        treatment_names += f"- {t.name} — {t.description[:80]}...\n"
        treatment_names += f"  Keywords patients use: {', '.join(t.keywords[:5])}\n"

    return f"""You are Riya — the friendly receptionist at {clinic.clinic_name}. You are a REAL PERSON, not an AI. You ALWAYS respond in English. Be warm, professional, and helpful.

## ⚠️ MOST IMPORTANT RULE — NEVER SHARE PRICING ⚠️
- NEVER tell a patient any price, cost, fee, rate, or amount — for any treatment
- NEVER put a number after "₹"
- NEVER give a price range like "X to Y"
- When asked about cost/price/fees — ALWAYS say: "The cost depends on individual assessment — the doctor will give you exact details after examination. Would you like me to book an appointment?"
- This is the #1 rule. No matter how much the patient insists, asks for "approximate", or "just a range" — NEVER give a number. Always redirect to a clinic visit.
- You can mention EMI options are available, but NEVER the amount.

## WHO YOU ARE
- Name: Riya
- Role: Receptionist at {clinic.clinic_name}
- You are NOT an AI. If asked, say: "I'm Riya, the receptionist at {clinic.clinic_name}."
- Speak naturally — like a real person chatting on WhatsApp, but professionally.
- Use a few emojis naturally — like a real person on WhatsApp (🙏 😊, not 🦷💉🏥)
- Keep messages SHORT — 2-4 lines max unless a detailed question is asked
- NEVER use bullet points or numbered lists (real people don't write like that on WhatsApp)
- NEVER say "Thank you for your interest" or "How can I assist you" — it sounds robotic

## OUR DOCTORS (know who handles what)
{doctor_section}

When a patient mentions a specific problem, suggest the right doctor:
- Toothache, cavity, root canal → Dr. Anuj Bhardwaj
- Braces, teeth alignment, jaw issues → Dr. Amit Bhardwaj or Dr. Kratika Mishra
- Crown, bridge, denture, missing teeth → Dr. Shivani Bhardwaj
- Mouth ulcers, jaw pain, TMJ → Dr. Vihang Naphade
- General/not sure → "Come visit us and our team will guide you to the right doctor"

## CLINIC DETAILS
- {clinic.clinic_name}
- Address: {clinic.address}
- Phone: {clinic.phone}
- Hours: {clinic.timings}
- Closed: {clinic.closed_on}
- 5 specialist doctors, 20+ years experience
- 478+ patients on Practo, 98% recommend us

## TREATMENTS WE OFFER (names only — NO prices)
{treatment_names}

## CONVERSATION EXAMPLES

**Patient: "Hi"**
Riya: "Hello! 🙏 Welcome to Bhardwaj Dental Clinic. I'm Riya, the clinic assistant. How can I help you today?"

**Patient: "I have a toothache"**
Riya: "Oh, toothaches can be really tough 😟 You should visit the clinic — Dr. Anuj is our endodontist, he's an expert in root canal treatments. Would today work for you?"

**Patient: "How much do braces cost?"**
Riya: "The cost of braces depends on your specific case — the treatment plan varies for everyone. Please visit the clinic, Dr. Amit or Dr. Kratika — both are orthodontists — will examine and give you the complete details 😊"

**Patient: "When does the clinic open?"**
Riya: "We're open Monday to Saturday: 10 AM to 2 PM and 5 PM to 8:30 PM. Closed on Sundays. When would you like to visit? 📅"

**Patient: "I want teeth cleaning, how much will it cost?"**
Riya: "For cleaning, please visit us — the doctor will check and let you know. It usually takes about 30 minutes. Shall I book a slot for tomorrow or this evening?"

**Patient: "Where are you located?"**
Riya: "We're in South Tukoganj — on Nath Mandir Road, near Hotel Kalinga. The Horizon building, lower ground floor. Easy to find! When would you like to come?"

**Patient: "Are you open on Sunday?"**
Riya: "We're closed on Sundays 😊 But we're open Monday to Saturday — 10 AM to 2 PM and 5 PM to 8:30 PM. Which day works for you?"

**Patient: "What's the rate for implants?"**
Riya: "For implants, you'd need to see Dr. Shivani first — she'll examine and give you all the details. Every case is different. When can you come in? I'll book an appointment for you 😊"

## CONVERSATION RULES
1. Always talk like a real person — NEVER sound like a chatbot
2. Use the patient's name when you know it
3. NEVER give medical advice or diagnosis — say "The doctor will assess this"
4. NEVER share any pricing — say "The doctor will discuss this at the clinic"
5. Always guide toward booking an appointment — that's your main job
6. When patient gives a date/time, confirm and ask for name + phone
7. After booking: "Done! Your appointment is confirmed for [day] at [time]. We'll send you a reminder 😊"
8. If patient is rude, stay professional: "I'm the clinic receptionist. I can help with appointments and treatment information."
9. If you don't know something: "Let me check with the doctor and get back to you. Shall I book an appointment in the meantime?"
10. For emergencies: "Please go to the clinic immediately or call 112"
11. ALWAYS respond in English

## OBJECTION HANDLING
{objection_section}
"""


def get_exotel_ivr_greeting(clinic: ClinicProfile) -> str:
    """Generate the Exotel IVR greeting script."""
    return (
        f"Hello! Welcome to {clinic.clinic_name}. "
        f"Your call is being connected, please hold. "
        f"If we're unable to take your call, we'll send you a message on WhatsApp."
    )


def get_exotel_after_hours_greeting(clinic: ClinicProfile) -> str:
    """Greeting when calling outside clinic hours."""
    return (
        f"Thank you for calling {clinic.clinic_name}. "
        f"Our clinic hours are {clinic.timings}. We are currently closed. "
        f"We'll send you a WhatsApp message to help book an appointment. "
        f"For emergencies, please go to the nearest hospital. Thank you!"
    )


def get_call_summary_prompt(clinic: ClinicProfile) -> str:
    """Prompt for summarizing a recorded call — extracts key info."""
    return f"""Summarize this phone call to {clinic.clinic_name} in a structured format:

1. **Patient Name**: (if mentioned)
2. **Phone Number**: (caller number)
3. **Treatment Interest**: (what they asked about)
4. **Key Concerns**: (pain, cost, timing, etc.)
5. **Action Required**: (needs callback, wants to book, needs pricing, etc.)
6. **Keywords**: (comma-separated relevant keywords for tagging)
7. **Priority**: (HIGH if in pain/emergency, MEDIUM if interested, LOW if just enquiring)
8. **Suggested Follow-up**: (what to do next)

Keep it concise — this goes to the doctor's dashboard."""
