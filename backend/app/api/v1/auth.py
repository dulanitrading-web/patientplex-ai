"""Authentication endpoints: signup, login, profile, token refresh, email verification, and password reset."""

import hashlib
import logging
import secrets
import time

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
import os
from slowapi import Limiter
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address, enabled=os.environ.get("TESTING", "").lower() != "true")
from jwt.exceptions import InvalidTokenError as JWTError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import log_audit
from app.core.config import settings
from app.core.security import create_access_token, create_refresh_token, hash_password, verify_password, verify_token
from app.db.session import get_db
from app.models.doctor import Doctor
from app.schemas.doctor import (
    DoctorCreate, DoctorLogin, DoctorResponse, TokenResponse,
    ProfileUpdate, ForgotPasswordRequest, ResetPasswordRequest,
    RefreshTokenRequest, VerifyEmailRequest, ResendVerificationRequest,
)

logger = logging.getLogger(__name__)

_RESET_TOKEN_TTL = 3600  # 1 hour
_VERIFICATION_TOKEN_TTL = 86400  # 24 hours

router = APIRouter(prefix="/auth", tags=["auth"])

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


async def get_current_doctor(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Doctor:
    """Decode the JWT and return the authenticated Doctor, or raise 401."""
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = verify_token(token)
        # Only access tokens may be used for API authentication
        if payload.get("type") == "refresh":
            raise credentials_exception
        doctor_id: str | None = payload.get("sub")
        if doctor_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    result = await db.execute(select(Doctor).where(Doctor.id == doctor_id))
    doctor = result.scalar_one_or_none()
    if doctor is None:
        raise credentials_exception
    return doctor


# Roles allowed to view or change billing. Every login today is a clinic owner
# (Doctor); ClinicStaff rows have no credentials. If staff logins are added, their
# tokens must carry a "role" claim; a token without one is an owner token.
BILLING_ROLES = frozenset({"OWNER", "ADMIN"})


async def require_billing_role(
    token: str = Depends(oauth2_scheme),
    doctor: Doctor = Depends(get_current_doctor),
) -> Doctor:
    """Return the authenticated clinic principal if it may manage billing, else 403."""
    role = str(verify_token(token).get("role") or "OWNER").upper()
    if role not in BILLING_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the clinic owner or an admin can manage billing.",
        )
    return doctor


@router.post("/signup", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def signup(request: Request, body: DoctorCreate, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    """Register a new doctor account and return JWT tokens.

    Raises 409 if the email is already registered.
    Also sends a verification email if the email service is configured.
    """
    existing = await db.execute(select(Doctor).where(Doctor.email == body.email))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A doctor with this email already exists.",
        )

    # Generate email verification token
    verification_token = secrets.token_urlsafe(48)
    verification_expires = datetime.now(timezone.utc) + timedelta(seconds=_VERIFICATION_TOKEN_TTL)

    doctor = Doctor(
        full_name=body.full_name,
        email=body.email,
        phone=body.phone,
        password_hash=hash_password(body.password),
        email_verified=False,
        verification_token=verification_token,
        verification_token_expires=verification_expires,
    )
    db.add(doctor)
    await db.commit()
    await db.refresh(doctor)

    access_token = create_access_token(data={"sub": str(doctor.id)})
    refresh_token = create_refresh_token(data={"sub": str(doctor.id)})

    log_audit(action="signup", actor_id=str(doctor.id), resource="auth", details={"email": doctor.email})

    # Send verification email asynchronously (best-effort)
    try:
        from app.services.email_service import send_verification_email, email_service_configured
        if email_service_configured():
            await send_verification_email(
                email=doctor.email,
                name=doctor.full_name,
                token=verification_token,
            )
            logger.info("Verification email sent to %s", doctor.email)
        else:
            logger.warning(
                "Verification email not sent for %s — email service not configured.", doctor.email
            )
    except Exception as e:
        logger.error("Failed to send verification email: %s", e)

    response = JSONResponse(
        content={
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "user": {
                "full_name": doctor.full_name,
                "email": doctor.email,
                "onboarding_completed": doctor.onboarding_completed,
            },
        },
        status_code=status.HTTP_201_CREATED,
    )
    return response


@router.post("/login", response_model=TokenResponse)
@limiter.limit("5/15minutes")
async def login(request: Request, body: DoctorLogin, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    """Authenticate a doctor by email/password and return JWT tokens.

    Raises 401 on invalid credentials.
    """
    result = await db.execute(select(Doctor).where(Doctor.email == body.email))
    doctor = result.scalar_one_or_none()
    if not doctor or not verify_password(body.password, doctor.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    access_token = create_access_token(data={"sub": str(doctor.id)})
    refresh_token = create_refresh_token(data={"sub": str(doctor.id)})

    log_audit(action="login", actor_id=str(doctor.id), resource="auth", details={"email": doctor.email})

    response = JSONResponse(
        content={
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "user": {
                "full_name": doctor.full_name,
                "email": doctor.email,
                "onboarding_completed": doctor.onboarding_completed,
            },
        },
    )
    return response


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token_endpoint(
    body: RefreshTokenRequest,
    db: AsyncSession = Depends(get_db),
):
    """Issue a new access token and refresh token pair (rotation).

    Accepts a refresh_token in the request body (no auth header required).
    The old refresh token should be discarded by the client.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired refresh token.",
    )
    try:
        payload = verify_token(body.refresh_token)
        if payload.get("type") != "refresh":
            raise credentials_exception
        doctor_id: str | None = payload.get("sub")
        if doctor_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    # Verify doctor still exists and is active
    result = await db.execute(select(Doctor).where(Doctor.id == doctor_id))
    doctor = result.scalar_one_or_none()
    if doctor is None or not doctor.is_active:
        raise credentials_exception

    # Issue new token pair (rotation)
    new_access = create_access_token(data={"sub": str(doctor.id)})
    new_refresh = create_refresh_token(data={"sub": str(doctor.id)})

    return TokenResponse(
        access_token=new_access,
        refresh_token=new_refresh,
        token_type="bearer",
    )


@router.get("/me", response_model=DoctorResponse)
async def get_me(doctor: Doctor = Depends(get_current_doctor)) -> DoctorResponse:
    """Return the profile of the currently authenticated doctor."""
    return DoctorResponse.model_validate(doctor)


@router.put("/profile", response_model=DoctorResponse)
async def update_profile(
    body: ProfileUpdate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
) -> DoctorResponse:
    """Update the authenticated doctor's profile. Only provided fields are changed."""
    update_data = body.model_dump(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update.")

    if "whatsapp_number" in update_data and update_data["whatsapp_number"] != doctor.whatsapp_number:
        # A new number must pass "Check connection" again before the badge is green.
        doctor.whatsapp_verified = False
    for field_name, value in update_data.items():
        setattr(doctor, field_name, value)

    await db.commit()
    await db.refresh(doctor)

    log_audit(
        action="profile_update",
        actor_id=str(doctor.id),
        resource="auth",
        details={"fields": list(update_data.keys())},
    )

    return DoctorResponse.model_validate(doctor)


# ---------------------------------------------------------------------------
# Email Verification
# ---------------------------------------------------------------------------


@router.post("/verify-email")
async def verify_email(
    body: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db),
):
    """Verify a doctor's email address using the verification token."""
    result = await db.execute(
        select(Doctor).where(Doctor.verification_token == body.token)
    )
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=400, detail="Invalid or expired verification token.")

    # Compare in a timezone-safe way (SQLite returns naive datetimes)
    now_utc = datetime.now(timezone.utc)
    token_expires = doctor.verification_token_expires
    if token_expires and token_expires.tzinfo is None:
        token_expires = token_expires.replace(tzinfo=timezone.utc)
    if not token_expires or token_expires < now_utc:
        # Clear expired token
        doctor.verification_token = None
        doctor.verification_token_expires = None
        await db.commit()
        raise HTTPException(status_code=400, detail="Verification token has expired. Please request a new one.")

    doctor.email_verified = True
    doctor.verification_token = None
    doctor.verification_token_expires = None
    await db.commit()

    log_audit(action="email_verified", actor_id=str(doctor.id), resource="auth", details={"email": doctor.email})

    return {"message": "Email verified successfully."}


@router.post("/resend-verification")
@limiter.limit("3/15minutes")
async def resend_verification(
    request: Request,
    body: ResendVerificationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Resend verification email. Always returns success to prevent email enumeration."""
    result = await db.execute(select(Doctor).where(Doctor.email == body.email))
    doctor = result.scalar_one_or_none()

    if doctor and not doctor.email_verified:
        # Generate a new token
        verification_token = secrets.token_urlsafe(48)
        doctor.verification_token = verification_token
        doctor.verification_token_expires = datetime.now(timezone.utc) + timedelta(seconds=_VERIFICATION_TOKEN_TTL)
        await db.commit()

        try:
            from app.services.email_service import send_verification_email, email_service_configured
            if email_service_configured():
                await send_verification_email(
                    email=doctor.email,
                    name=doctor.full_name,
                    token=verification_token,
                )
                logger.info("Verification email resent to %s", doctor.email)
        except Exception as e:
            logger.error("Failed to resend verification email: %s", e)

    return {"message": "If an unverified account with that email exists, a verification link has been sent."}


# ---------------------------------------------------------------------------
# Password Reset
# ---------------------------------------------------------------------------


@router.post("/forgot-password")
async def forgot_password(
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Request a password reset link. Always returns success to prevent email enumeration."""
    result = await db.execute(select(Doctor).where(Doctor.email == body.email))
    doctor = result.scalar_one_or_none()

    if doctor:
        # Generate token and store its SHA-256 hash in the database so a DB
        # read cannot be used for account takeover.
        token = secrets.token_urlsafe(48)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        from datetime import datetime, timezone, timedelta
        doctor.reset_token = token_hash
        doctor.reset_token_expires = datetime.now(timezone.utc) + timedelta(seconds=_RESET_TOKEN_TTL)
        await db.commit()

        reset_url = f"{settings.FRONTEND_BASE_URL}/reset-password?token={token}"

        # Send email if email service is configured
        try:
            from app.services.email_service import send_password_reset_email, email_service_configured
            if email_service_configured():
                await send_password_reset_email(
                    email=doctor.email,
                    name=doctor.clinic_name or doctor.full_name or "Doctor",
                    reset_token=token,
                )
                logger.info("Password reset email sent to %s", body.email)
            else:
                logger.warning(
                    "Password reset requested for %s but email service not configured. "
                    "Token generated but not delivered — configure EMAIL_PROVIDER.", body.email
                )
        except Exception as e:
            logger.error("Failed to send password reset email: %s", e)

    return {"message": "If an account with that email exists, a reset link has been sent."}


@router.post("/reset-password")
async def reset_password(
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Reset password using a valid reset token."""
    from datetime import datetime, timezone
    token_hash = hashlib.sha256(body.token.encode()).hexdigest()
    result = await db.execute(
        select(Doctor).where(Doctor.reset_token == token_hash)
    )
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token.")
    if not doctor.reset_token_expires or doctor.reset_token_expires < datetime.now(timezone.utc):
        # Clear expired token
        doctor.reset_token = None
        doctor.reset_token_expires = None
        await db.commit()
        raise HTTPException(status_code=400, detail="Invalid or expired reset token.")

    doctor.password_hash = hash_password(body.new_password)
    doctor.reset_token = None
    doctor.reset_token_expires = None
    await db.commit()

    log_audit(action="password_reset", actor_id=str(doctor.id), resource="auth", details={})

    return {"message": "Password has been reset successfully. You can now log in."}


class AccountDeleteRequest(BaseModel):
    """Confirm account deletion with the user's current password."""
    password: str


@router.delete("/account")
async def delete_account(
    body: AccountDeleteRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Soft-delete the doctor account and anonymize associated patient data.

    Requires password confirmation. Sets is_active = False, clears PII,
    anonymizes patients, cancels appointments, and clears conversations.
    """
    if not verify_password(body.password, doctor.password_hash):
        raise HTTPException(status_code=403, detail="Incorrect password.")

    from datetime import datetime, timezone as tz
    from app.models.patient import Patient
    from app.models.conversation import Conversation, Appointment, AppointmentStatus

    # Soft-delete the doctor
    doctor.is_active = False
    doctor.full_name = "Deleted Account"
    doctor.phone = ""
    doctor.clinic_name = None
    doctor.clinic_address = None
    doctor.whatsapp_number = None
    doctor.reset_token = None
    doctor.reset_token_expires = None
    doctor.google_ads_refresh_token = None
    doctor.meta_ads_access_token = None
    doctor.google_calendar_token = None

    # Anonymize associated patients
    patients_result = await db.execute(
        select(Patient).where(Patient.doctor_id == doctor.id)
    )
    patients = patients_result.scalars().all()
    for patient in patients:
        patient.name = "Deleted"
        patient.phone = ""
        patient.email = None
        patient.notes = None

    # Cancel future appointments
    appointments_result = await db.execute(
        select(Appointment).where(
            Appointment.doctor_id == doctor.id,
            Appointment.status.in_([AppointmentStatus.CONFIRMED, AppointmentStatus.REMINDED]),
        )
    )
    appointments = appointments_result.scalars().all()
    for appt in appointments:
        appt.status = AppointmentStatus.CANCELLED
        appt.patient_name = "Deleted"
        appt.patient_phone = ""
        appt.patient_email = None

    # Clear conversation PII
    conversations_result = await db.execute(
        select(Conversation).where(Conversation.doctor_id == doctor.id)
    )
    conversations = conversations_result.scalars().all()
    for conv in conversations:
        conv.patient_name = "Deleted"
        conv.patient_phone = ""
        conv.messages = []

    await db.commit()

    log_audit(
        action="account_deleted",
        actor_id=str(doctor.id),
        resource="auth",
        details={"patients_anonymized": len(patients)},
    )

    return {"message": "Account deleted and data anonymized.", "patients_anonymized": len(patients)}


def _ai_provider_integration(status: dict) -> dict:
    """Settings-row view of the AI provider config (presence only, never key values)."""
    text = status["text_generation"]
    provider_name = {"anthropic": "Anthropic", "openai": "OpenAI"}.get(text["provider"], text["provider"] or "none")
    if not text["provider_supported"]:
        state, detail = "not_connected", f"AI_PROVIDER '{text['provider'] or ''}' is not supported (use anthropic or openai)"
    elif text["configured"]:
        state, detail = "ready", f"{provider_name} · {text['model']} · key present (verified on first request)"
    else:
        state, detail = "not_connected", f"{provider_name} selected but {' / '.join(text['key_env_vars'])} is not set — AI answers fall back to labelled templates"
    return {
        "status": state,
        "detail": detail,
        "provider": text["provider"],
        "model": text["model"],
        "key_present": text["key_present"],
        "receptionist_chain": status["receptionist"]["chain"],
    }


@router.get("/integrations")
async def get_integration_status(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Return real-time connection status of all integrations.

    Checks actual API keys/credentials configured on the backend
    and whether campaigns exist for each platform.
    """
    from app.models.campaign import Campaign, AdPlatform
    from app.services import ai as ai_service
    from app.services.chatgpt_ads_engine import check_chatgpt_ads_status

    # Check which platforms have campaigns
    result = await db.execute(
        select(Campaign.platform).where(Campaign.doctor_id == doctor.id).distinct()
    )
    active_platforms = {row[0].value for row in result.all()}

    # Ad platforms: "connected" only when the clinic's own OAuth credentials
    # exist AND the last provider check/sync succeeded (see ad_sync.describe_state).
    from app.services import ad_sync
    ads_state = {
        platform: ad_sync.describe_state(
            doctor, platform, await ad_sync.get_sync_state(db, doctor.id, platform)
        )
        for platform in ad_sync.PLATFORMS
    }
    chatgpt_ads = await check_chatgpt_ads_status()
    twilio_configured = bool(settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN)
    whatsapp_server_ready = bool(settings.WHATSAPP_API_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID)

    from sqlalchemy import func
    from app.models.message_delivery import MessageDelivery
    whatsapp_problems = await db.scalar(
        select(func.count()).select_from(MessageDelivery).where(
            MessageDelivery.doctor_id == doctor.id,
            MessageDelivery.status.in_(("failed", "rejected", "unknown")),
            MessageDelivery.created_at >= datetime.now(timezone.utc) - timedelta(days=7),
        )
    ) or 0

    def _status(platform_key: str, credentials_ok: bool, doctor_oauth: bool = False) -> str:
        """Determine integration status: connected, active, pending, not_connected."""
        has_campaigns = platform_key in active_platforms
        if doctor_oauth:
            return "connected"  # Doctor personally connected via OAuth
        if has_campaigns and credentials_ok:
            return "connected"
        if has_campaigns and not credentials_ok:
            return "active_draft"  # Campaigns exist but in draft/demo mode
        if credentials_ok:
            return "ready"  # Global credentials set, no per-doctor OAuth yet
        return "not_connected"

    return {
        "google_calendar": {
            "status": "connected" if doctor.google_calendar_connected else "not_connected",
            "detail": "Syncing appointments" if doctor.google_calendar_connected else "Connect to sync appointments",
        },
        "whatsapp": {
            "status": (
                "not_connected" if not whatsapp_server_ready
                else "connected" if (doctor.whatsapp_number and doctor.whatsapp_verified)
                else ("pending" if doctor.whatsapp_number else "not_connected")
            ),
            "detail": (
                "WhatsApp is not configured on the server (WHATSAPP_API_TOKEN / WHATSAPP_PHONE_NUMBER_ID)"
                if not whatsapp_server_ready
                else f"{doctor.whatsapp_number} — verified with Meta" if (doctor.whatsapp_number and doctor.whatsapp_verified)
                else f"{doctor.whatsapp_number} — run Check connection" if doctor.whatsapp_number
                else "No number configured"
            ),
            "delivery_problems_7d": whatsapp_problems,
            "number": doctor.whatsapp_number,
            "verified": doctor.whatsapp_verified if doctor.whatsapp_number else False,
        },
        "google_ads": {
            **ads_state["GOOGLE"],
            "has_campaigns": "GOOGLE" in active_platforms,
            "credentials_configured": ad_sync.server_configured("GOOGLE"),
            "doctor_connected": ad_sync.is_connected_locally(doctor, "GOOGLE"),
        },
        "meta_ads": {
            **ads_state["META"],
            "has_campaigns": "META" in active_platforms,
            "credentials_configured": ad_sync.server_configured("META"),
            "doctor_connected": ad_sync.is_connected_locally(doctor, "META"),
        },
        # Truthful status from a read-only GET /ad_account; "connected" only if it passed.
        "chatgpt_ads": {**chatgpt_ads, "has_campaigns": "CHATGPT" in active_platforms},
        # Key presence only; a present key is not verified until a request succeeds.
        "ai_provider": _ai_provider_integration(ai_service.ai_status()),
        "whatsapp_ads": {
            # Click-to-WhatsApp ads run through the clinic's Meta Ads account.
            "status": (
                "connected" if ads_state["META"]["status"] in ("connected", "empty")
                else "disabled" if ads_state["META"]["status"] == "disabled"
                else "not_connected"
            ),
            "detail": (
                "Click-to-WhatsApp via your Meta Ads account"
                if ads_state["META"]["status"] in ("connected", "empty")
                else "Requires a working Meta Ads connection"
            ),
            "has_campaigns": "WHATSAPP" in active_platforms,
        },
        "twilio_calls": {
            "status": "connected" if twilio_configured else "not_connected",
            "detail": "Call tracking active" if twilio_configured else "Add Twilio credentials for call tracking",
            "credentials_configured": twilio_configured,
        },
        "exotel_calls": {
            "status": "connected" if (settings.EXOTEL_API_KEY and settings.EXOTEL_API_TOKEN) else "not_connected",
            "detail": (
                f"Call tracking active — SID {settings.EXOTEL_SID}" if (settings.EXOTEL_API_KEY and settings.EXOTEL_API_TOKEN)
                else "Configure Exotel credentials"
            ),
            "credentials_configured": bool(settings.EXOTEL_API_KEY and settings.EXOTEL_API_TOKEN),
        },
    }
