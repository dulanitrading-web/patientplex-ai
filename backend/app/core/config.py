"""Application configuration loaded from environment variables."""

import logging
from pydantic import model_validator
from pydantic_settings import BaseSettings

_config_logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    """PatientPlex AI application settings.

    All values can be overridden via environment variables or a .env file
    located in the project root.
    """

    PROJECT_NAME: str = "PatientPlex AI"
    API_V1_PREFIX: str = "/api/v1"
    ENVIRONMENT: str = "development"

    # Sentry error tracking
    SENTRY_DSN: str = ""

    # Deployment URLs (used for OAuth callbacks and redirects)
    BACKEND_BASE_URL: str = "https://patientplex-ai-g7ce.onrender.com"
    FRONTEND_BASE_URL: str = "https://patientplex-ai.vercel.app"

    # Database
    DATABASE_URL: str = "postgresql+asyncpg://cliniccare:cliniccare@localhost:5432/cliniccare"

    # JWT / Auth
    SECRET_KEY: str = "change-this-to-a-random-secret-key-in-production"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 1440  # 24 hours

    # Google OAuth (Calendar integration)
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = "https://patientplex-ai-g7ce.onrender.com/api/v1/onboarding/google-calendar/callback"

    # Meta / Facebook Ads
    META_APP_ID: str = ""
    META_APP_SECRET: str = ""

    # WhatsApp Business API
    WHATSAPP_API_URL: str = "https://graph.facebook.com/v25.0"
    WHATSAPP_API_TOKEN: str = ""
    WHATSAPP_VERIFY_TOKEN: str = ""
    WHATSAPP_PHONE_NUMBER_ID: str = ""  # Meta Cloud API phone number ID
    # Optional WhatsApp Business Account ID. The read-only connection check
    # uses it to confirm the app is subscribed to this account's webhooks.
    WHATSAPP_BUSINESS_ACCOUNT_ID: str = ""
    # Meta app that owns the WhatsApp webhook and token, when it differs from
    # the Meta Ads app (META_APP_ID / META_APP_SECRET). Falls back to those.
    WHATSAPP_APP_ID: str = ""
    WHATSAPP_APP_SECRET: str = ""
    # Approved Meta template names for business-initiated messages. Meta only
    # delivers free-form text inside the 24-hour customer service window, so
    # reminders and website-booking confirmations need approved templates.
    WHATSAPP_TEMPLATE_LANGUAGE: str = "en"
    WHATSAPP_CONFIRMATION_TEMPLATE: str = ""  # body params: doctor, treatment, date, time
    WHATSAPP_REMINDER_TEMPLATE: str = ""      # body params: doctor, treatment, date, time

    # Wall-clock timezone of appointment dates and times (IANA name)
    CLINIC_TIMEZONE: str = "Asia/Kolkata"

    # Exotel (Primary — Indian voice calls + SMS)
    EXOTEL_API_KEY: str = ""
    EXOTEL_API_TOKEN: str = ""
    EXOTEL_SID: str = ""
    EXOTEL_CALLER_ID: str = ""  # ExoPhone virtual number
    EXOTEL_WEBHOOK_SECRET: str = ""  # For verifying Exotel webhook callbacks

    # Twilio (Backup — international only, not used for India)
    TWILIO_ACCOUNT_SID: str = ""
    TWILIO_AUTH_TOKEN: str = ""
    TWILIO_PHONE_NUMBER: str = ""
    TWILIO_WHATSAPP_NUMBER: str = ""

    # Call handling
    CALL_PROVIDER: str = "exotel"  # "exotel" (India) or "twilio" (international)
    MISSED_CALL_WHATSAPP_DELAY_SECONDS: int = 30  # Wait before sending WhatsApp after missed call
    CLINIC_DEFAULT_OPEN_TIME: str = "09:00"
    CLINIC_DEFAULT_CLOSE_TIME: str = "20:00"
    SLOT_DURATION_MINUTES: int = 30

    # Cal.com (Open-source scheduling — replaces Google Calendar for booking)
    CALCOM_API_KEY: str = ""
    CALCOM_BASE_URL: str = "https://api.cal.com/v1"  # Self-hosted: your-domain/api/v1
    CALCOM_EVENT_TYPE_ID: int = 0  # Default event type for appointments

    # Razorpay (Billing / Payments)
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""  # For verifying Razorpay webhook signatures

    # Field-level encryption for sensitive data (e.g. OAuth tokens)
    # Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    ENCRYPTION_KEY: str = ""

    # Redis (caching + rate limiting)
    REDIS_URL: str = "redis://localhost:6379/0"

    # AI model providers (see app/services/ai.py).
    # AI_PROVIDER selects the provider for dashboard chat, ad copy and agents:
    # "anthropic" (ANTHROPIC_API_KEY or legacy CLAUDE_API_KEY) or "openai" (OPENAI_API_KEY).
    # OPENAI_API_KEY is a model API key; it is NOT the ChatGPT Ads advertiser key.
    AI_PROVIDER: str = "anthropic"
    AI_MODEL: str = ""                  # Overrides the model for AI_PROVIDER when set
    AI_EFFORT: str = "low"              # Anthropic output_config.effort / OpenAI reasoning.effort; "" to omit
    OPENAI_API_KEY: str = ""
    OPENAI_MODEL: str = ""              # Default: gpt-6.1-terra
    ANTHROPIC_API_KEY: str = ""
    CLAUDE_API_KEY: str = ""            # Legacy name for ANTHROPIC_API_KEY
    ANTHROPIC_MODEL: str = ""           # Default: claude-sonnet-5-5 (also used by the receptionist)

    # Free/alternative LLM (OpenAI-compatible endpoint — Groq, Together, Ollama, etc.)
    # Tried first by the WhatsApp/SMS receptionist, before Anthropic.
    FREE_LLM_API_KEY: str = ""          # e.g. Groq API key
    FREE_LLM_BASE_URL: str = ""         # e.g. https://api.groq.com/openai/v1
    FREE_LLM_MODEL: str = "openai/gpt-oss-120b"  # Groq shut down llama-3.3-70b-versatile on 2026-08-16

    # Cron endpoint protection — set to a random string; pass as X-Cron-Key header
    CRON_SECRET: str = ""

    # Feature flags
    ADS_ENABLED: bool = False  # Set True to enable ad platform integrations (Google/Meta/GMB/GA4)

    # Google Ads API (requires ADS_ENABLED=true + developer token approval)
    GOOGLE_ADS_DEVELOPER_TOKEN: str = ""
    GOOGLE_ADS_LOGIN_CUSTOMER_ID: str = ""
    GOOGLE_ADS_WEBHOOK_SECRET: str = ""  # Shared secret for /webhooks/google-ads (x-webhook-secret header)

    # Meta Marketing API
    META_ACCESS_TOKEN: str = ""
    META_AD_ACCOUNT_ID: str = ""

    # Google My Business API
    GOOGLE_GMB_API_KEY: str = ""

    # ChatGPT Ads — OpenAI Ads API key (scoped to one ad account, created in
    # OpenAI Ads Manager). Separate credential from OPENAI_API_KEY. Used only
    # for a read-only GET /ad_account status check.
    CHATGPT_ADS_API_KEY: str = ""
    CHATGPT_ADS_API_BASE: str = "https://api.ads.openai.com/v1"

    # Google Analytics 4
    GA4_MEASUREMENT_ID: str = ""      # G-XXXXXXXXXX
    GA4_API_SECRET: str = ""          # Measurement Protocol API secret
    GA4_PROPERTY_ID: str = ""         # GA4 property ID for Data API reporting (numeric)
    # GA4 Data API credentials, checked in this order (see ga4_credentials.py):
    #  1. GA4_SERVICE_ACCOUNT_JSON - service account key (raw JSON or base64).
    #     Preferred: access tokens are minted and renewed automatically.
    #  2. GA4_OAUTH_REFRESH_TOKEN - refresh token issued to GOOGLE_CLIENT_ID /
    #     GOOGLE_CLIENT_SECRET with the analytics.readonly scope.
    #  3. GA4_OAUTH_TOKEN - LEGACY last resort: a raw OAuth *access* token.
    #     It expires after ~1 hour and cannot be renewed by the server.
    GA4_SERVICE_ACCOUNT_JSON: str = ""
    GA4_OAUTH_REFRESH_TOKEN: str = ""
    GA4_OAUTH_TOKEN: str = ""

    # Email (appointment confirmations, reminders, digests)
    # Supports SMTP (Gmail, Zoho, any SMTP) or Resend API
    EMAIL_PROVIDER: str = "smtp"      # "smtp" or "resend"
    SMTP_HOST: str = ""               # e.g. smtp.gmail.com
    SMTP_PORT: int = 587
    SMTP_USER: str = ""               # e.g. noreply@patientplex.ai
    SMTP_PASSWORD: str = ""           # app password
    EMAIL_FROM_NAME: str = "PatientPlex AI"
    EMAIL_FROM_ADDRESS: str = ""      # e.g. noreply@patientplex.ai
    RESEND_API_KEY: str = ""          # If using Resend

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
    }

    @model_validator(mode="after")
    def _block_default_secret_key(self) -> "Settings":
        if (
            self.ENVIRONMENT != "development"
            and self.SECRET_KEY == "change-this-to-a-random-secret-key-in-production"
        ):
            raise ValueError(
                "SECRET_KEY must be changed from the default value in non-development environments. "
                "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        self._validate_encryption_key()
        return self

    def _validate_encryption_key(self) -> None:
        """Fail closed on a missing/invalid ENCRYPTION_KEY outside development.

        Without a usable Fernet key, encrypt_value() would silently write OAuth
        tokens (Google Ads refresh tokens, Meta access tokens, Google Calendar
        tokens) to the database as plaintext. That must stop the process at
        startup rather than degrade quietly — same policy as SECRET_KEY above.
        Development stays permissive (warn only) so local work is unaffected.
        """
        _generate_hint = (
            "Generate one with: python -c "
            "\"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
        is_development = self.ENVIRONMENT == "development"

        if not self.ENCRYPTION_KEY:
            if is_development:
                _config_logger.warning(
                    "ENCRYPTION_KEY is not set — OAuth tokens will be stored "
                    "unencrypted (development only). " + _generate_hint
                )
                return
            raise ValueError(
                "ENCRYPTION_KEY must be set in non-development environments; "
                "without it OAuth tokens would be stored unencrypted. " + _generate_hint
            )

        # A present-but-malformed key is just as dangerous as a missing one:
        # Fernet() raises lazily at first use, which would be mid-request.
        try:
            from cryptography.fernet import Fernet

            key = self.ENCRYPTION_KEY
            Fernet(key.encode() if isinstance(key, str) else key)
        except Exception as exc:  # noqa: BLE001 — any construction failure is fatal
            if is_development:
                _config_logger.warning(
                    "ENCRYPTION_KEY is not a valid Fernet key (%s) — OAuth tokens "
                    "will be stored unencrypted (development only). %s",
                    exc,
                    _generate_hint,
                )
                return
            raise ValueError(
                "ENCRYPTION_KEY is not a valid Fernet key "
                f"({exc}). It must be 32 url-safe base64-encoded bytes. " + _generate_hint
            ) from exc


settings = Settings()
