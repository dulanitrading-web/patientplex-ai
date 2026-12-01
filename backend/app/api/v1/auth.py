"""Authentication endpoints: signup, login, profile, and password reset."""

import hashlib
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from fastapi.responses import JSONResponse
from fastapi.security import OAuth2PasswordBearer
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
)

logger = logging.getLogger(__name__)

_RESET_TOKEN_TTL = 3600  # 1 hour
_VERIFICATION_TOKEN_TTL = 86400  # 24 hours


def _hash_reset_token(token: str) -> str:
    """Return the sha256 hex digest of a raw reset token.

    Only the digest is persisted in doctors.reset_token: the raw token exists
    only in the reset email, so a database dump, backup or SQL read primitive
    cannot be replayed to take over an account with a pending reset. sha256 with
    no salt or stretching is right here because the token is 48 random bytes
    from secrets.token_urlsafe — it has no guessable structure to brute-force —
    and an unsalted digest keeps the lookup a plain indexed equality match.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()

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
        doctor_id: str | None = payload.get("sub")
        if doctor_id is None:
            raise credentials_exception
        if payload.get("type") == "refresh":
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    result = await db.execute(select(Doctor).where(Doctor.id == doctor_id))
    doctor = result.scalar_one_or_none()
    if doctor is None or doctor.deleted_at is not None:
        raise credentials_exception

    if doctor.password_changed_at is not None:
        token_iat = payload.get("iat")
        if token_iat is not None:
            issued_at = datetime.fromtimestamp(token_iat, tz=timezone.utc)
            if issued_at < doctor.password_changed_at:
                raise credentials_exception

    return doctor


async def require_email_verified(
    doctor: Doctor = Depends(get_current_doctor),
) -> Doctor:
    """Return the authenticated doctor only if their email is verified, else 403."""
    if not doctor.email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please verify your email address before continuing.",
        )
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
    """Register a new doctor account and return a JWT.

    Raises 409 if the email is already registered.
    """
    existing = await db.execute(select(Doctor).where(Doctor.email == body.email))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A doctor with this email already exists.",
        )

    doctor = Doctor(
        full_name=body.full_name,
        email=body.email,
        phone=body.phone,
        password_hash=hash_password(body.password),
        email_verified=False,
    )
    db.add(doctor)
    await db.commit()
    await db.refresh(doctor)

    access_token = create_access_token(data={"sub": str(doctor.id)})
    refresh_token = create_refresh_token(data={"sub": str(doctor.id)})

    log_audit(action="signup", actor_id=str(doctor.id), resource="auth", details={"email": doctor.email})

    # Send verification email (best-effort — don't block signup)
    verification_token = secrets.token_urlsafe(32)
    doctor.email_verification_token = hashlib.sha256(verification_token.encode()).hexdigest()
    doctor.email_verification_expires = datetime.now(timezone.utc) + timedelta(seconds=_VERIFICATION_TOKEN_TTL)
    await db.commit()

    try:
        from app.services.email_service import send_email_verification
        await send_email_verification(doctor.email, doctor.full_name, verification_token)
    except Exception:
        logger.warning("Could not send verification email to %s", doctor.email)

    response = JSONResponse(
        content={
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "user": {
                "full_name": doctor.full_name,
                "email": doctor.email,
                "onboarding_completed": doctor.onboarding_completed,
                "email_verified": doctor.email_verified,
            },
        },
        status_code=status.HTTP_201_CREATED,
    )
    return response


@router.post("/login", response_model=TokenResponse)
@limiter.limit("5/15minutes")
async def login(request: Request, body: DoctorLogin, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    """Authenticate a doctor by email/password and return a JWT.

    Raises 401 on invalid credentials.
    """
    result = await db.execute(select(Doctor).where(Doctor.email == body.email))
    doctor = result.scalar_one_or_none()
    if not doctor or not verify_password(body.password, doctor.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if doctor.deleted_at is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="This account has been deleted.")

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
                "email_verified": doctor.email_verified,
            },
        },
    )
    return response


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
):
    """Exchange a valid refresh token for a new access + refresh token pair.

    The old refresh token is not revoked (stateless JWTs) but callers should
    discard it and use the new pair. Access tokens used here are rejected.
    """
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired refresh token.",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = verify_token(token)
        if payload.get("type") != "refresh":
            raise credentials_exception
        doctor_id = payload.get("sub")
        if doctor_id is None:
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    result = await db.execute(select(Doctor).where(Doctor.id == doctor_id))
    doctor = result.scalar_one_or_none()
    if doctor is None or doctor.deleted_at is not None:
        raise credentials_exception

    if doctor.password_changed_at is not None:
        token_iat = payload.get("iat")
        if token_iat is not None:
            issued_at = datetime.fromtimestamp(token_iat, tz=timezone.utc)
            if issued_at < doctor.password_changed_at:
                raise credentials_exception

    new_access = create_access_token(data={"sub": str(doctor.id)})
    new_refresh = create_refresh_token(data={"sub": str(doctor.id)})
    return TokenResponse(access_token=new_access, refresh_token=new_refresh, token_type="bearer")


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


@router.post("/forgot-password")
# Unauthenticated, writes to the DB and sends an email on every call, so it is a
# mail-bombing / email-quota vector without a cap. Keyed on client IP like
# signup and login.
@limiter.limit("5/hour")
async def forgot_password(
    request: Request,
    body: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Request a password reset link. Always returns success to prevent email enumeration."""
    result = await db.execute(select(Doctor).where(Doctor.email == body.email))
    doctor = result.scalar_one_or_none()

    if doctor:
        # Only the sha256 of the token is stored (survives deploys and horizontal
        # scaling); the raw token leaves this process only inside the email.
        token = secrets.token_urlsafe(48)
        doctor.reset_token = _hash_reset_token(token)
        doctor.reset_token_expires = datetime.now(timezone.utc) + timedelta(seconds=_RESET_TOKEN_TTL)
        await db.commit()

        reset_url = f"{settings.FRONTEND_BASE_URL}/reset-password?token={token}"

        # Send email if email service is configured
        try:
            from app.services.email_service import send_password_reset_email, email_service_configured
            if email_service_configured():
                await send_password_reset_email(
                    email=doctor.email,
                    name=doctor.full_name or doctor.clinic_name or "Doctor",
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

        log_audit(
            action="password_reset_requested",
            actor_id=str(doctor.id),
            resource="auth",
            details={"email": doctor.email},
        )

    # Same response whether or not the email matched an account (anti-enumeration).
    return {"message": "If an account with that email exists, a reset link has been sent."}


@router.post("/reset-password")
# Caps blind token guessing and repeated password rewrites from one source.
@limiter.limit("10/hour")
async def reset_password(
    request: Request,
    body: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """Reset password using a valid reset token."""
    # The column holds sha256(token), so hash the presented token to look it up.
    result = await db.execute(
        select(Doctor).where(Doctor.reset_token == _hash_reset_token(body.token))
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
    doctor.password_changed_at = datetime.now(timezone.utc)
    doctor.reset_token = None
    doctor.reset_token_expires = None
    await db.commit()

    log_audit(action="password_reset", actor_id=str(doctor.id), resource="auth", details={})

    return {"message": "Password has been reset successfully. You can now log in."}


class VerifyEmailRequest(BaseModel):
    token: str


@router.post("/verify-email")
async def verify_email(body: VerifyEmailRequest, db: AsyncSession = Depends(get_db)):
    """Verify email address using a token sent to the user's inbox."""
    hashed = hashlib.sha256(body.token.encode()).hexdigest()
    result = await db.execute(
        select(Doctor).where(Doctor.email_verification_token == hashed)
    )
    doctor = result.scalar_one_or_none()
    if not doctor:
        raise HTTPException(status_code=400, detail="Invalid or expired verification token.")
    if not doctor.email_verification_expires or doctor.email_verification_expires < datetime.now(timezone.utc):
        doctor.email_verification_token = None
        doctor.email_verification_expires = None
        await db.commit()
        raise HTTPException(status_code=400, detail="Verification link has expired. Request a new one.")

    doctor.email_verified = True
    doctor.email_verification_token = None
    doctor.email_verification_expires = None
    await db.commit()

    log_audit(action="email_verified", actor_id=str(doctor.id), resource="auth", details={})
    return {"message": "Email verified successfully.", "email_verified": True}


@router.post("/resend-verification")
@limiter.limit("3/hour")
async def resend_verification(
    request: Request,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Resend email verification link."""
    if doctor.email_verified:
        return {"message": "Email is already verified."}

    verification_token = secrets.token_urlsafe(32)
    doctor.email_verification_token = hashlib.sha256(verification_token.encode()).hexdigest()
    doctor.email_verification_expires = datetime.now(timezone.utc) + timedelta(seconds=_VERIFICATION_TOKEN_TTL)
    await db.commit()

    try:
        from app.services.email_service import send_email_verification
        await send_email_verification(doctor.email, doctor.full_name, verification_token)
    except Exception:
        logger.warning("Could not send verification email to %s", doctor.email)
        raise HTTPException(status_code=503, detail="Email service is currently unavailable.")

    return {"message": "Verification email sent."}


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


class DeleteAccountRequest(BaseModel):
    password: str
    confirm_text: str  # must be "DELETE"


@router.delete("/account")
@limiter.limit("3/hour")
async def delete_account(
    request: Request,
    body: DeleteAccountRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Permanently delete the authenticated doctor's account and all related data.

    Implements DPDP Act right-to-erasure. Requires current password and
    the confirmation string "DELETE". Cascades through patients, appointments,
    campaigns, conversations, conversion events, and subscriptions.
    """
    if body.confirm_text != "DELETE":
        raise HTTPException(status_code=400, detail='Type "DELETE" to confirm account deletion.')

    if not verify_password(body.password, doctor.password_hash):
        raise HTTPException(status_code=403, detail="Incorrect password.")

    doctor_id = doctor.id
    log_audit(action="account_delete", actor_id=str(doctor_id), resource="auth", details={})

    from sqlalchemy import delete as sa_delete
    from app.models.call_log import CallLog, ConversionEvent
    from app.models.conversation import Appointment, Conversation
    from app.models.campaign import Campaign
    from app.models.patient import Patient
    from app.models.billing import Subscription, Invoice

    # FK-safe deletion order
    await db.execute(sa_delete(ConversionEvent).where(ConversionEvent.doctor_id == doctor_id))
    await db.execute(sa_delete(CallLog).where(CallLog.doctor_id == doctor_id))
    await db.execute(sa_delete(Appointment).where(Appointment.doctor_id == doctor_id))
    await db.execute(sa_delete(Conversation).where(Conversation.doctor_id == doctor_id))
    await db.execute(sa_delete(Campaign).where(Campaign.doctor_id == doctor_id))
    await db.execute(sa_delete(Patient).where(Patient.doctor_id == doctor_id))
    await db.execute(sa_delete(Invoice).where(Invoice.doctor_id == doctor_id))
    await db.execute(sa_delete(Subscription).where(Subscription.doctor_id == doctor_id))
    await db.execute(sa_delete(Doctor).where(Doctor.id == doctor_id))
    await db.commit()

    return {"message": "Account and all associated data have been permanently deleted."}
