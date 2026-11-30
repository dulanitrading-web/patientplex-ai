"""PatientPlex AI FastAPI application entry point."""
import logging
from contextlib import asynccontextmanager
import os
import sqlalchemy as sa

# --- Sentry Error Tracking (must be before anything else) ---
try:
    import sentry_sdk
    from sentry_sdk.integrations.fastapi import FastApiIntegration
    from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

    _sentry_dsn = os.getenv("SENTRY_DSN", "")
    if _sentry_dsn:
        sentry_sdk.init(
            dsn=_sentry_dsn,
            integrations=[FastApiIntegration(), SqlalchemyIntegration()],
            traces_sample_rate=0.1,
            profiles_sample_rate=0.1,
            environment=os.getenv("ENVIRONMENT", "production"),
            release=os.getenv("RENDER_GIT_COMMIT", "unknown"),
        )
except ImportError:
    pass  # sentry-sdk not installed — skip

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.api.v1 import (
    analytics, auth, onboarding, whatsapp, appointments, campaigns, chatgpt_ads,
    landing_pages, intelligence, calls, conversions, bookings, billing,
    marketing_brain, ml, webhooks, payments, signals, ehr, compliance,
    knowledge, google_my_business, ga4, seo, integrations, clinic_staff, ai_chat, patients,
    notifications, public_booking, leads, seed,
)
from app.api.v1.agents_router import router as agents_router
from app.core.config import settings

logger = logging.getLogger(__name__)

# --- Rate Limiting ---
_testing = os.environ.get("TESTING", "").lower() == "true"


def _get_real_client_ip(request: Request) -> str:
    """Extract the real client IP from X-Forwarded-For (behind Render proxy)."""
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


limiter = Limiter(
    key_func=_get_real_client_ip,
    default_limits=["100/minute"],
    enabled=not _testing,
)

# --- Agent Scheduler ---
_scheduler = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler
    # Startup
    if settings.SECRET_KEY == "change-this-to-a-random-secret-key-in-production":
        logger.warning("SECRET_KEY is set to the default value.")
    logger.info(f"{settings.PROJECT_NAME} API starting up")

    # Verify database connectivity (schema managed exclusively by Alembic)
    try:
        from app.db.session import engine
        async with engine.begin() as conn:
            result = await conn.execute(sa.text("SELECT 1"))
            result.close()
        logger.info("Database connection verified — schema managed by Alembic migrations")
    except Exception as e:
        logger.error(f"Database connection failed: {e}. Run 'alembic upgrade head' to initialize.")

    # Start agent scheduler + keep-alive + reminders
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from app.services.agent_scheduler import setup_agent_scheduler

        _scheduler = AsyncIOScheduler()
        count = setup_agent_scheduler(_scheduler)

        # Self-ping keep-alive — prevents Render free tier from sleeping
        async def _self_ping():
            try:
                import httpx
                async with httpx.AsyncClient() as client:
                    await client.get("https://patientplex-ai-g7ce.onrender.com/health", timeout=10)
                logger.debug("Keep-alive ping sent")
            except Exception:
                pass

        _scheduler.add_job(_self_ping, "interval", minutes=10, id="keep_alive_ping")
        count += 1

        # Scheduled reminders — sends WhatsApp reminders + marks no-shows
        async def _run_reminders():
            try:
                from app.db.session import async_session_factory
                from app.services.reminder_service import ReminderService
                async with async_session_factory() as db:
                    service = ReminderService()
                    summary = await service.check_and_send_reminders(db)
                    no_shows = await service.mark_no_shows(db)
                    await db.commit()
                    logger.info("Reminders: %s, no-shows marked: %d", summary, no_shows)
            except Exception as exc:
                logger.error("Reminder job failed: %s", exc)

        _scheduler.add_job(_run_reminders, "interval", minutes=30, id="auto_reminders")
        count += 1

        # Campaign data sync — pulls latest from Google Ads / Meta every 4 hours
        async def _run_campaign_sync():
            try:
                from sqlalchemy import select as sa_sel
                from app.db.session import async_session_factory
                from app.models.campaign import Campaign, CampaignStatus

                async with async_session_factory() as db:
                    result = await db.execute(
                        sa_sel(Campaign).where(Campaign.status == CampaignStatus.ACTIVE)
                    )
                    campaigns = result.scalars().all()
                    synced = 0
                    for campaign in campaigns:
                        try:
                            if campaign.platform.value == "GOOGLE":
                                from app.services.google_ads_engine import GoogleAdsEngine
                                engine = GoogleAdsEngine(db)
                                await engine.sync_performance(campaign)
                                synced += 1
                            elif campaign.platform.value == "META":
                                from app.services.meta_ads_engine import MetaAdsEngine
                                engine = MetaAdsEngine(db)
                                await engine.sync_performance(campaign)
                                synced += 1
                        except Exception as exc:
                            logger.error("Campaign sync failed for %s: %s", campaign.name, exc)
                    await db.commit()
                    logger.info("Auto-sync complete: %d/%d campaigns synced", synced, len(campaigns))
            except Exception as exc:
                logger.error("Campaign sync job failed: %s", exc)

        _scheduler.add_job(_run_campaign_sync, "interval", hours=4, id="auto_campaign_sync")
        count += 1

        _scheduler.start()
        logger.info(f"Scheduler started with {count} jobs (incl. keep-alive + reminders + campaign sync)")
    except ImportError:
        logger.warning("APScheduler not installed — scheduling disabled")
    except Exception as e:
        logger.error(f"Failed to start scheduler: {e}")

    yield

    # Shutdown
    if _scheduler:
        _scheduler.shutdown(wait=False)
        logger.info("Agent scheduler stopped")
    logger.info(f"{settings.PROJECT_NAME} API shutting down")


app = FastAPI(
    title=settings.PROJECT_NAME,
    description=(
        "Healthcare Patient Acquisition SaaS — automates Google Ads, Meta Ads, "
        "ChatGPT Ads, Google My Business, WhatsApp AI receptionist, "
        "and smart appointment booking for healthcare clinics across India."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# --- CORS ---
_cors_origins = [
    "http://localhost:3000",
    "http://localhost:5173",
    "https://patientplex.ai",
    "https://www.patientplex.ai",
    "https://app.patientplex.ai",
    "https://patientplex-ai.vercel.app",
]
# Always allow the configured frontend origin (e.g. a non-default local port).
_frontend_origin = (settings.FRONTEND_BASE_URL or "").rstrip("/")
if _frontend_origin and _frontend_origin not in _cors_origins:
    _cors_origins.append(_frontend_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin", "X-Requested-With"],
)


# --- Cache headers for read-only endpoints ---
@app.middleware("http")
async def add_cache_headers(request: Request, call_next):
    """Add Cache-Control headers on read-only GET endpoints to reduce DB load."""
    response = await call_next(request)
    # Routes that set their own Cache-Control (e.g. no-store on GA4 failures)
    # keep it, so error states are never served from a browser cache.
    if (
        request.method == "GET"
        and "/api/v1/" in request.url.path
        and "cache-control" not in response.headers
    ):
        path = request.url.path
        # Cache campaign overview and stats for 5 minutes
        if any(p in path for p in ["/campaigns/overview", "/appointments/stats", "/patients/stats", "/ga4/", "/gmb/"]):
            response.headers["Cache-Control"] = "private, max-age=300"
        # Cache notifications for 1 minute
        elif "/notifications" in path:
            response.headers["Cache-Control"] = "private, max-age=60"
    return response


# --- Routers ---
app.include_router(auth.router, prefix=settings.API_V1_PREFIX)
app.include_router(onboarding.router, prefix=settings.API_V1_PREFIX)
app.include_router(whatsapp.router, prefix=settings.API_V1_PREFIX)
app.include_router(appointments.router, prefix=settings.API_V1_PREFIX)
app.include_router(calls.router, prefix=settings.API_V1_PREFIX)
app.include_router(conversions.router, prefix=settings.API_V1_PREFIX)
app.include_router(bookings.router, prefix=settings.API_V1_PREFIX)
app.include_router(billing.router, prefix=settings.API_V1_PREFIX)
app.include_router(signals.router, prefix=settings.API_V1_PREFIX)

# Ad platform integrations — read-only routes always registered so connected
# integrations display their data. Write/mutation routes gated behind ADS_ENABLED.
# Each write endpoint should use the require_ads_enabled dependency individually.
app.include_router(campaigns.router, prefix=settings.API_V1_PREFIX)
app.include_router(landing_pages.router, prefix=settings.API_V1_PREFIX)
app.include_router(intelligence.router, prefix=settings.API_V1_PREFIX)
app.include_router(chatgpt_ads.router, prefix=settings.API_V1_PREFIX)
app.include_router(marketing_brain.router, prefix=settings.API_V1_PREFIX)
app.include_router(google_my_business.router, prefix=settings.API_V1_PREFIX)
app.include_router(ga4.router, prefix=settings.API_V1_PREFIX)
app.include_router(seo.router, prefix=settings.API_V1_PREFIX)
if settings.ADS_ENABLED:
    app.include_router(ml.router, prefix=settings.API_V1_PREFIX)
    logger.info("Ad platform integrations: all routes enabled (ADS_ENABLED=true)")
else:
    logger.info("Ad platform integrations: read-only enabled (ADS_ENABLED=false, ML parked)")
app.include_router(analytics.router, prefix=settings.API_V1_PREFIX)
app.include_router(webhooks.router, prefix=settings.API_V1_PREFIX)
app.include_router(payments.router, prefix=settings.API_V1_PREFIX)
app.include_router(compliance.router, prefix=settings.API_V1_PREFIX)
app.include_router(knowledge.router, prefix=settings.API_V1_PREFIX)
app.include_router(integrations.router, prefix=settings.API_V1_PREFIX)
app.include_router(clinic_staff.router, prefix=settings.API_V1_PREFIX)
app.include_router(ai_chat.router, prefix=settings.API_V1_PREFIX)
app.include_router(patients.router, prefix=settings.API_V1_PREFIX)
app.include_router(notifications.router, prefix=settings.API_V1_PREFIX)
app.include_router(public_booking.router, prefix=settings.API_V1_PREFIX)
app.include_router(leads.router, prefix=settings.API_V1_PREFIX)
app.include_router(seed.router, prefix=settings.API_V1_PREFIX)

# AI Agents — list, trigger, monitor
app.include_router(agents_router, prefix=settings.API_V1_PREFIX)

# EHR — enable when integration is wired:
# app.include_router(ehr.router, prefix=settings.API_V1_PREFIX)


@app.get("/", tags=["health"])
async def health_check() -> dict:
    """System health check — verifies DB connectivity."""
    jobs = 0
    if _scheduler and _scheduler.running:
        jobs = len(_scheduler.get_jobs())

    db_ok = False
    try:
        from app.db.session import async_session_factory
        async with async_session_factory() as session:
            await session.execute(sa.text("SELECT 1"))
            db_ok = True
    except Exception:
        pass

    return {
        "status": "healthy" if db_ok else "degraded",
        "service": settings.PROJECT_NAME,
        "database": "connected" if db_ok else "unreachable",
        "agents_scheduled": jobs,
    }


@app.get("/health", tags=["health"])
async def health_probe() -> dict:
    """Lightweight health probe for uptime monitors."""
    try:
        from app.db.session import async_session_factory
        async with async_session_factory() as session:
            await session.execute(sa.text("SELECT 1"))
        return {"ok": True}
    except Exception:
        from fastapi.responses import JSONResponse
        return JSONResponse(status_code=503, content={"ok": False, "error": "database unreachable"})


@app.get("/api/v1/diagnostics/twilio", tags=["diagnostics"])
async def twilio_diagnostics(key: str = ""):
    """Check Twilio connectivity — requires diagnostics key for security."""
    from fastapi import HTTPException
    if key != settings.SECRET_KEY:
        raise HTTPException(status_code=403, detail="Invalid diagnostics key")
    result = {
        "twilio_configured": bool(settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN),
        "twilio_phone_set": bool(settings.TWILIO_PHONE_NUMBER),
        "sms_webhook_url": f"{settings.BACKEND_BASE_URL}/api/v1/calls/sms" if hasattr(settings, 'BACKEND_BASE_URL') else "https://patientplex-ai-g7ce.onrender.com/api/v1/calls/sms",
        "call_webhook_url": f"{settings.BACKEND_BASE_URL}/api/v1/calls/incoming" if hasattr(settings, 'BACKEND_BASE_URL') else "https://patientplex-ai-g7ce.onrender.com/api/v1/calls/incoming",
        "free_llm_configured": bool(settings.FREE_LLM_API_KEY and settings.FREE_LLM_BASE_URL),
        "free_llm_model": settings.FREE_LLM_MODEL if settings.FREE_LLM_API_KEY else None,
        "claude_api_configured": bool(settings.CLAUDE_API_KEY),
    }

    # Try Twilio API to check account
    if settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN:
        try:
            import httpx
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}.json",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    timeout=10,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    result["twilio_account_status"] = data.get("status")
                    result["twilio_account_name"] = data.get("friendly_name")
                else:
                    result["twilio_account_status"] = f"error_{resp.status_code}"
        except Exception as e:
            result["twilio_account_status"] = f"connection_error: {str(e)[:50]}"

        # Check phone number config
        try:
            import httpx
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/IncomingPhoneNumbers.json",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    timeout=10,
                )
                if resp.status_code == 200:
                    numbers = resp.json().get("incoming_phone_numbers", [])
                    result["twilio_numbers"] = []
                    for n in numbers:
                        result["twilio_numbers"].append({
                            "number": n.get("phone_number"),
                            "friendly_name": n.get("friendly_name"),
                            "sms_url": n.get("sms_url"),
                            "voice_url": n.get("voice_url"),
                            "sms_method": n.get("sms_method"),
                            "voice_method": n.get("voice_method"),
                        })
        except Exception:
            pass

        # Check recent messages
        try:
            import httpx
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Messages.json?PageSize=5",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    timeout=10,
                )
                if resp.status_code == 200:
                    msgs = resp.json().get("messages", [])
                    result["recent_messages"] = len(msgs)
                    result["messages"] = [
                        {"from": m.get("from"), "to": m.get("to"), "status": m.get("status"), "direction": m.get("direction"), "date": m.get("date_sent"), "body_preview": (m.get("body") or "")[:30]}
                        for m in msgs
                    ]
        except Exception:
            pass

        # Check recent calls
        try:
            import httpx
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"https://api.twilio.com/2010-04-01/Accounts/{settings.TWILIO_ACCOUNT_SID}/Calls.json?PageSize=5",
                    auth=(settings.TWILIO_ACCOUNT_SID, settings.TWILIO_AUTH_TOKEN),
                    timeout=10,
                )
                if resp.status_code == 200:
                    calls = resp.json().get("calls", [])
                    result["recent_calls"] = len(calls)
                    result["calls"] = [
                        {"from": c.get("from"), "to": c.get("to"), "status": c.get("status"), "direction": c.get("direction"), "duration": c.get("duration"), "date": c.get("date_created")}
                        for c in calls
                    ]
        except Exception:
            pass

    return result


@app.get("/api/v1/diagnostics/telephony", tags=["diagnostics"])
async def telephony_diagnostics(key: str = ""):
    """Check telephony provider status — Exotel (primary) + Twilio (backup)."""
    from fastapi import HTTPException
    if key != settings.SECRET_KEY:
        raise HTTPException(status_code=403, detail="Invalid diagnostics key")

    result = {
        "call_provider": settings.CALL_PROVIDER,
        "exotel_configured": bool(settings.EXOTEL_SID and settings.EXOTEL_API_KEY and settings.EXOTEL_API_TOKEN),
        "exotel_sid": settings.EXOTEL_SID or None,
        "exotel_caller_id": settings.EXOTEL_CALLER_ID or None,
        "exotel_webhook_incoming": f"{settings.BACKEND_BASE_URL}/api/v1/calls/exotel/incoming",
        "exotel_webhook_status": f"{settings.BACKEND_BASE_URL}/api/v1/calls/exotel/status",
        "twilio_configured": bool(settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN),
        "free_llm_configured": bool(settings.FREE_LLM_API_KEY and settings.FREE_LLM_BASE_URL),
        "free_llm_model": settings.FREE_LLM_MODEL if settings.FREE_LLM_API_KEY else None,
        "claude_api_configured": bool(settings.CLAUDE_API_KEY),
        "whatsapp_configured": bool(settings.WHATSAPP_API_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID),
        "whatsapp_phone_number_id": settings.WHATSAPP_PHONE_NUMBER_ID or None,
        "whatsapp_api_url": settings.WHATSAPP_API_URL,
    }

    # Check Exotel API connectivity
    if settings.EXOTEL_SID and settings.EXOTEL_API_KEY:
        try:
            import httpx
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"https://api.exotel.com/v1/Accounts/{settings.EXOTEL_SID}.json",
                    auth=(settings.EXOTEL_API_KEY, settings.EXOTEL_API_TOKEN),
                    timeout=10,
                )
                if resp.status_code == 200:
                    data = resp.json().get("Account", {})
                    result["exotel_account_status"] = data.get("Status", "active")
                    result["exotel_account_name"] = data.get("FriendlyName", "")
                    result["exotel_balance"] = data.get("AccountBalance", "")
                else:
                    result["exotel_account_status"] = f"error_{resp.status_code}"
        except Exception as e:
            result["exotel_account_status"] = f"connection_error: {str(e)[:50]}"

    return result


def _verify_cron_secret(request: Request):
    """Verify X-Cron-Key header matches CRON_SECRET. Fail closed."""
    import hmac
    if not settings.CRON_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Cron endpoints disabled — CRON_SECRET not configured",
        )
    key = request.headers.get("X-Cron-Key", "")
    if not hmac.compare_digest(key, settings.CRON_SECRET):
        raise HTTPException(status_code=403, detail="Invalid cron key")


@app.post("/api/v1/cron/reminders", tags=["cron"])
async def trigger_reminders(request: Request):
    """Trigger appointment reminders — requires X-Cron-Key header.

    Set up a free cron job at cron-job.org to call this every 30 minutes:
    POST https://patientplex-ai-g7ce.onrender.com/api/v1/cron/reminders
    Headers: X-Cron-Key: <your CRON_SECRET value>
    """
    _verify_cron_secret(request)
    from app.db.session import async_session_factory
    from app.services.reminder_service import ReminderService

    async with async_session_factory() as db:
        service = ReminderService()
        reminder_summary = await service.check_and_send_reminders(db)
        no_show_count = await service.mark_no_shows(db)
        await db.commit()

    return {
        "reminders": reminder_summary,
        "no_shows_marked": no_show_count,
    }


@app.post("/api/v1/cron/slot-filler", tags=["cron"])
async def trigger_slot_filler(request: Request):
    """Fill empty next-day slots — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.db.session import async_session_factory
    from app.services.revenue_agents import SlotFillerAgent

    async with async_session_factory() as db:
        agent = SlotFillerAgent(db)
        result = await agent.run()
        await db.commit()
    return result


@app.post("/api/v1/cron/win-back", tags=["cron"])
async def trigger_win_back(request: Request):
    """Win back overdue patients — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.db.session import async_session_factory
    from app.services.revenue_agents import WinBackAgent

    async with async_session_factory() as db:
        agent = WinBackAgent(db)
        result = await agent.run()
        await db.commit()
    return result


@app.post("/api/v1/cron/review-requests", tags=["cron"])
async def trigger_review_requests(request: Request):
    """Request Google reviews — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.db.session import async_session_factory
    from app.services.revenue_agents import ReviewAgent

    async with async_session_factory() as db:
        agent = ReviewAgent(db)
        result = await agent.run()
        await db.commit()
    return result


@app.post("/api/v1/cron/doctor-digest", tags=["cron"])
async def trigger_doctor_digest(request: Request):
    """Send daily doctor digest — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.db.session import async_session_factory
    from app.services.revenue_agents import DoctorDigestAgent

    async with async_session_factory() as db:
        agent = DoctorDigestAgent(db)
        result = await agent.run()
        await db.commit()
    return result


@app.post("/api/v1/cron/campaign-sync", tags=["cron"])
async def trigger_campaign_sync(request: Request):
    """Sync campaign performance from Google Ads + Meta into local DB.

    Call every 4 hours via cron-job.org:
    POST https://patientplex-ai-g7ce.onrender.com/api/v1/cron/campaign-sync
    Headers: X-Cron-Key: <your CRON_SECRET value>

    This pulls latest spend, clicks, impressions, conversions from ad platforms
    and updates the campaigns table so the dashboard shows fresh data automatically.
    """
    _verify_cron_secret(request)
    from sqlalchemy import select as sa_select
    from app.db.session import async_session_factory
    from app.models.campaign import Campaign, CampaignStatus

    synced = 0
    errors = []
    async with async_session_factory() as db:
        result = await db.execute(
            sa_select(Campaign).where(Campaign.status == CampaignStatus.ACTIVE)
        )
        campaigns = result.scalars().all()

        for campaign in campaigns:
            try:
                if campaign.platform.value == "GOOGLE":
                    from app.services.google_ads_engine import GoogleAdsEngine
                    engine = GoogleAdsEngine(db)
                    await engine.sync_performance(campaign)
                    synced += 1
                elif campaign.platform.value == "META":
                    from app.services.meta_ads_engine import MetaAdsEngine
                    engine = MetaAdsEngine(db)
                    await engine.sync_performance(campaign)
                    synced += 1
            except Exception as exc:
                errors.append({"campaign": campaign.name, "error": str(exc)[:100]})

        await db.commit()

    return {
        "synced": synced,
        "total_campaigns": len(campaigns),
        "errors": errors,
        "next_sync": "auto — runs every 4 hours",
    }


@app.post("/api/v1/cron/lead-sync", tags=["cron"])
async def trigger_lead_sync(request: Request):
    """Sync lead counts and update dashboard metrics.

    Call every hour via cron-job.org to keep lead counts fresh:
    POST https://patientplex-ai-g7ce.onrender.com/api/v1/cron/lead-sync
    Headers: X-Cron-Key: <your CRON_SECRET value>
    """
    _verify_cron_secret(request)
    from sqlalchemy import func as sa_func, select as sa_select
    from app.db.session import async_session_factory
    from app.models.patient import Patient
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    async with async_session_factory() as db:
        # Count today's leads
        today_result = await db.execute(
            sa_select(sa_func.count(Patient.id)).where(
                Patient.created_at >= today_start
            )
        )
        today_leads = today_result.scalar() or 0

        # Count this week's leads
        week_start = today_start - timedelta(days=today_start.weekday())
        week_result = await db.execute(
            sa_select(sa_func.count(Patient.id)).where(
                Patient.created_at >= week_start
            )
        )
        week_leads = week_result.scalar() or 0

        # Count this month's leads
        month_start = today_start.replace(day=1)
        month_result = await db.execute(
            sa_select(sa_func.count(Patient.id)).where(
                Patient.created_at >= month_start
            )
        )
        month_leads = month_result.scalar() or 0

        # Total leads all time
        total_result = await db.execute(
            sa_select(sa_func.count(Patient.id))
        )
        total_leads = total_result.scalar() or 0

    return {
        "today": today_leads,
        "this_week": week_leads,
        "this_month": month_leads,
        "total": total_leads,
        "synced_at": now.isoformat(),
    }


@app.get("/api/v1/cron/keep-alive", tags=["cron"])
async def keep_alive():
    """Keep-alive endpoint to prevent Render free tier from sleeping.

    Set up a free cron job to ping this every 10 minutes:
    GET https://patientplex-ai-g7ce.onrender.com/api/v1/cron/keep-alive
    """
    return {"alive": True}
