"""Lead capture API — receives inquiries from landing pages and Google Ads forms.

No authentication required. Rate-limited to prevent abuse.
When a patient submits a form on a landing page or Google Ads lead form extension,
this endpoint:
1. Saves the lead to the database (patients table)
2. Sends an email alert to the doctor
3. Triggers WhatsApp follow-up if configured
4. Tracks UTM attribution for the conversion funnel
"""

import logging
import os
import re
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from app.services.patient_records import find_patient, normalize_phone, upsert_patient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(
    key_func=get_remote_address,
    enabled=os.environ.get("TESTING", "").lower() != "true",
)

from app.db.session import get_db
from app.models.doctor import Doctor

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/leads", tags=["leads"])


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# A repeat submission from the same phone inside this window is treated as a
# duplicate (double-click, ad-platform webhook retry): no second alert.
DUPLICATE_LEAD_WINDOW = timedelta(minutes=10)


class LeadCaptureRequest(BaseModel):
    """Incoming lead from a landing page or ad form."""
    patient_name: str = Field(min_length=1, max_length=255)
    patient_phone: str = Field(min_length=1, max_length=32)
    patient_email: str | None = Field(default=None, max_length=255)
    treatment: str = Field(default="General Consultation", max_length=255)
    keyword: str | None = Field(default=None, max_length=255)  # Search keyword that triggered the ad
    lead_source: str = Field(default="Website", max_length=50)  # "Google Ads", "Meta Ads", "Website", etc.
    landing_page: str | None = Field(default=None, max_length=500)  # Which LP they came from
    doctor_slug: str | None = Field(default=None, max_length=255)  # To identify which doctor
    doctor_id: str | None = Field(default=None, max_length=64)
    # UTM tracking
    utm_source: str | None = Field(default=None, max_length=255)
    utm_medium: str | None = Field(default=None, max_length=255)
    utm_campaign: str | None = Field(default=None, max_length=255)
    utm_term: str | None = Field(default=None, max_length=255)
    utm_content: str | None = Field(default=None, max_length=255)

    @field_validator("patient_name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = " ".join(v.split())
        if not v:
            raise ValueError("Name is required")
        return v

    @field_validator("patient_phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        normalized = normalize_phone(v)
        if normalized is None:
            raise ValueError("Enter a valid phone number")
        return normalized

    @field_validator("patient_email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        v = v.strip()
        if not _EMAIL_RE.match(v):
            raise ValueError("Enter a valid email address")
        return v

    @field_validator("treatment")
    @classmethod
    def _treatment(cls, v: str) -> str:
        return v.strip() or "General Consultation"

    @field_validator("lead_source")
    @classmethod
    def _source(cls, v: str) -> str:
        return v.strip() or "Website"


class LeadCaptureResponse(BaseModel):
    success: bool
    message: str
    lead_id: str | None = None
    duplicate: bool = False


@router.post("", response_model=LeadCaptureResponse)
@router.post("/", response_model=LeadCaptureResponse)
@limiter.limit("10/minute")
async def capture_lead(
    body: LeadCaptureRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Capture a lead from landing page form submission.

    This is a public endpoint — no auth required.
    Rate limited to 10 requests per minute per IP.
    """
    # Explicit clinic routing: never assign an inquiry to an arbitrary clinic.
    from uuid import UUID

    doctor = None
    if body.doctor_id:
        try:
            doctor_uuid = UUID(body.doctor_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid clinic identifier")
        doctor = await db.get(Doctor, doctor_uuid)
        if doctor is None:
            raise HTTPException(status_code=404, detail="Clinic not found")

    if body.doctor_slug:
        result = await db.execute(
            select(Doctor).where(Doctor.subdomain_slug == body.doctor_slug)
        )
        slug_doctor = result.scalar_one_or_none()
        if slug_doctor is None:
            raise HTTPException(status_code=404, detail="Clinic not found")
        if doctor is not None and doctor.id != slug_doctor.id:
            raise HTTPException(status_code=422, detail="Conflicting clinic identifiers")
        doctor = slug_doctor

    if doctor is None:
        raise HTTPException(status_code=422, detail="Clinic identifier required")

    # Save lead to patients table, one row per clinic + phone.
    lead_id = None
    duplicate = False
    try:
        inquiry_note = (
            f"Treatment: {body.treatment} | Keyword: {body.keyword or 'N/A'} "
            f"| LP: {body.landing_page or 'N/A'}"
        )
        existing = await find_patient(db, doctor.id, body.patient_phone)
        last_touch = existing.updated_at if existing is not None else None
        patient, created = await upsert_patient(
            db, doctor.id, body.patient_phone, body.patient_name,
            email=body.patient_email,
            source=body.lead_source,
            utm_source=body.utm_source,
            utm_campaign=body.utm_campaign,
            notes=inquiry_note,
        )
        if patient is None:  # validator already normalised; defensive
            raise HTTPException(status_code=422, detail="Enter a valid phone number")
        if not created:
            # A second submission moments after the last one is a resubmission
            # of the same inquiry, not a new lead.
            duplicate = _is_recent(last_touch)
            if not duplicate and inquiry_note not in (patient.notes or ""):
                patient.notes = f"{patient.notes}\n{inquiry_note}" if patient.notes else inquiry_note
        await db.flush()
        lead_id = str(patient.id)
        await db.commit()
        logger.info("Lead saved: patient_id=%s new=%s duplicate=%s", lead_id, created, duplicate)
    except HTTPException:
        await db.rollback()
        raise
    except Exception as exc:
        logger.error("Lead persistence failed (%s)", type(exc).__name__)
        await db.rollback()
        raise HTTPException(status_code=503, detail="Unable to save inquiry; please retry") from exc

    if duplicate:
        # Same person resubmitted moments ago (double submit / webhook retry):
        # the clinic was already alerted.
        return LeadCaptureResponse(
            success=True,
            message="Thank you! The clinic will call you within 10-15 minutes.",
            lead_id=lead_id,
            duplicate=True,
        )

    # Send email alert to doctor
    try:
        await _send_lead_alert_email(
            doctor=doctor,
            patient_name=body.patient_name,
            patient_phone=body.patient_phone,
            patient_email=body.patient_email,
            treatment=body.treatment,
            keyword=body.keyword,
            lead_source=body.lead_source,
            landing_page=body.landing_page,
        )
    except Exception as exc:
        logger.error("Lead notification failed (%s)", type(exc).__name__)

    # Lead attribution remains on the patient record; a dedicated funnel stage is pending.

    return LeadCaptureResponse(
        success=True,
        message="Thank you! The clinic will call you within 10-15 minutes.",
        lead_id=lead_id,
    )


def _is_recent(moment: datetime | None) -> bool:
    if moment is None:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - moment < DUPLICATE_LEAD_WINDOW


async def _send_lead_alert_email(
    doctor: Doctor,
    patient_name: str,
    patient_phone: str,
    patient_email: str | None,
    treatment: str,
    keyword: str | None,
    lead_source: str,
    landing_page: str | None,
) -> None:
    """Send a lead alert email to the doctor — matches the format they expect."""
    from app.services.email_service import send_email, _is_configured
    from html import escape
    from urllib.parse import quote
    import re

    if not _is_configured():
        logger.warning("Email not configured — lead alert not sent")
        return

    now = datetime.now(timezone.utc)
    # Convert to IST
    from datetime import timedelta
    ist = now + timedelta(hours=5, minutes=30)
    timestamp = ist.strftime("%d/%m/%Y, %I:%M:%S %p").lower()

    clinic_name = doctor.clinic_name or "Clinic"
    doctor_email = doctor.email

    subject = f"[Lead Alert] {patient_name} — {treatment}".replace('\r', ' ').replace('\n', ' ')
    digits = re.sub(r'[^0-9]', '', patient_phone)
    if len(digits) == 10:
        digits = '91' + digits
    whatsapp_text = quote(f'Hi {patient_name.split()[0] if patient_name.split() else "there"}, this is {clinic_name}. We received your inquiry about {treatment}. When would you like to visit?', safe='')
    patient_name, patient_phone, treatment, clinic_name, lead_source = map(escape, (patient_name, patient_phone, treatment, clinic_name, lead_source))
    patient_email, keyword, landing_page = (escape(v) if v else None for v in (patient_email, keyword, landing_page))

    html = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 560px; margin: 0 auto; padding: 24px;">
        <div style="background: linear-gradient(135deg, #10b981, #059669); color: white; padding: 20px 24px; border-radius: 12px 12px 0 0; text-align: center;">
            <h2 style="margin: 0; font-size: 20px; font-weight: 700;">New Consultation Inquiry</h2>
        </div>
        <div style="border: 1px solid #e2e8f0; border-top: none; padding: 24px; border-radius: 0 0 12px 12px; background: white;">
            <table style="width: 100%; border-collapse: collapse;">
                <tr>
                    <td style="padding: 10px 0; color: #64748b; font-weight: 600; width: 160px;">Patient Name:</td>
                    <td style="padding: 10px 0; color: #0f172a; font-weight: 700;">{patient_name}</td>
                </tr>
                <tr>
                    <td style="padding: 10px 0; color: #64748b; font-weight: 600;">Phone Number:</td>
                    <td style="padding: 10px 0;">
                        <a href="tel:{patient_phone}" style="color: #10b981; font-weight: 700; text-decoration: none; font-size: 16px;">{patient_phone}</a>
                    </td>
                </tr>
                {"<tr><td style='padding: 10px 0; color: #64748b; font-weight: 600;'>Email:</td><td style='padding: 10px 0; color: #0f172a;'>" + patient_email + "</td></tr>" if patient_email else ""}
                <tr>
                    <td style="padding: 10px 0; color: #64748b; font-weight: 600;">Treatment Requested:</td>
                    <td style="padding: 10px 0; color: #0f172a;">{treatment}</td>
                </tr>
                {"<tr><td style='padding: 10px 0; color: #64748b; font-weight: 600;'>Keyword / Query:</td><td style='padding: 10px 0; color: #0f172a;'>" + keyword + "</td></tr>" if keyword else ""}
                <tr>
                    <td style="padding: 10px 0; color: #64748b; font-weight: 600;">Lead Source:</td>
                    <td style="padding: 10px 0; color: #0f172a;">{lead_source}{' (' + landing_page + ')' if landing_page else ''}</td>
                </tr>
                <tr>
                    <td style="padding: 10px 0; color: #64748b; font-weight: 600;">Received:</td>
                    <td style="padding: 10px 0; color: #0f172a;">{timestamp}</td>
                </tr>
            </table>

            <div style="margin-top: 20px; padding: 16px; background: #fef3c7; border-radius: 8px; border: 1px solid #fde68a;">
                <p style="margin: 0; color: #92400e; font-weight: 600;">
                    ⚡ Action required: Please call the patient within 10–15 minutes.
                </p>
            </div>

            <div style="margin-top: 20px; text-align: center;">
                <a href="https://wa.me/{digits}?text={whatsapp_text}"
                   style="display: inline-block; background: #25D366; color: white; padding: 12px 28px; border-radius: 8px; text-decoration: none; font-weight: 600; font-size: 15px;">
                    💬 WhatsApp the Patient
                </a>
            </div>
        </div>
        <p style="text-align: center; margin: 16px 0 0; color: #94a3b8; font-size: 12px;">
            Sent by {clinic_name} via <strong>PatientPlex AI</strong>
        </p>
    </div>
    """

    # Send to doctor's email
    result = await send_email(doctor_email, subject, html)
    if result.get("sent"):
        logger.info("Lead alert sent")
    else:
        logger.warning("Lead alert failed")
