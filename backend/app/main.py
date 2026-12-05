"""PatientPlex AI FastAPI application entry point."""
import asyncio
import logging
from contextlib import asynccontextmanager
import os
import sqlalchemy as sa

# --- Structured Logging (before anything else logs) ---
from app.core.request_context import configure_logging, RequestIdMiddleware

configure_logging(json_output=os.getenv("ENVIRONMENT", "development") != "development")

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

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.api.v1 import (
    analytics, auth, onboarding, whatsapp, appointments, campaigns, chatgpt_ads,
    landing_pages, intelligence, calls, conversions, bookings, billing,
    marketing_brain, ml, webhooks, payments, signals, ehr, compliance,
    knowledge, google_my_business, ga4, seo, integrations, clinic_staff, ai_chat, patients,
    notifications, public_booking, leads, seed, handoffs, organizations,
)
from app.api.v1.agents_router import router as agents_router
from app.core.config import settings

logger = logging.getLogger(__name__)

# --- Rate Limiting ---
_testing = os.environ.get("TESTING", "").lower() == "true"


def _get_real_client_ip(request: Request) -> str:
    """Extract the real client IP from behind Render's proxy.

    Security: the leftmost X-Forwarded-For entry is client-supplied and
    trivially spoofed to bypass rate limits. On Render (single proxy layer)
    the LAST entry is what Render's own edge added -- the actual client IP.

    If X-Forwarded-For has more than 2 entries it likely contains
    client-injected values, so we take the rightmost non-private IP.
    If nothing usable is found, fall back to request.client.host.
    """
    import ipaddress

    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if len(parts) == 1:
            return parts[0]
        # Walk from the right (proxy-appended entries) and return the
        # first non-private IP, which is the real client IP.
        for ip_str in reversed(parts):
            try:
                addr = ipaddress.ip_address(ip_str)
                if not addr.is_private:
                    return ip_str
            except ValueError:
                continue
        # All entries were private or malformed; use the rightmost one.
        return parts[-1]
    return request.client.host if request.client else get_remote_address(request)


limiter = Limiter(
    key_func=_get_real_client_ip,
    default_limits=["100/minute"],
    enabled=not _testing,
)

# --- Agent Scheduler ---
# Uvicorn runs WEB_CONCURRENCY worker processes, each executing this lifespan.
# Only the process holding the scheduler-leader advisory lock runs the
# scheduler; the others retry periodically and take over if the leader dies.
# Every job additionally runs under a per-job lock (also used by the cron
# endpoints) so a run never overlaps another, and never raises into the loop.
_scheduler = None
_leader_task = None
SCHEDULER_LEADER_RETRY_SECONDS = 60


async def _run_reminders():
    from app.core.job_lock import run_exclusive
    from app.db.session import async_session_factory
    from app.services.reminder_service import ReminderService

    async def _job():
        async with async_session_factory() as db:
            service = ReminderService()
            summary = await service.check_and_send_reminders(db)
            no_shows = await service.mark_no_shows(db)
            await db.commit()
            logger.info("Reminders: %s, no-shows marked: %d", summary, no_shows)
            return {"reminders": summary, "no_shows_marked": no_shows}

    return await run_exclusive("reminders", _job)


async def _sync_campaigns() -> dict:
    """Sync each clinic's ad platforms with that clinic's own credentials.

    Failures are recorded per clinic+platform in ad_platform_syncs and are
    never written as zero metrics.
    """
    from app.db.session import async_session_factory
    from app.services.ad_sync import sync_all_connected

    async with async_session_factory() as db:
        summary = await sync_all_connected(db)
    logger.info("Ad auto-sync complete: %s", {k: v for k, v in summary.items() if k != "errors"})
    return summary


async def _run_campaign_sync():
    from app.core.job_lock import run_exclusive

    return await run_exclusive("campaign_sync", _sync_campaigns)


async def _self_ping():
    """Self-ping keep-alive — prevents Render free tier from sleeping."""
    try:
        import httpx
        async with httpx.AsyncClient() as client:
            await client.get("https://patientplex-ai-g7ce.onrender.com/health", timeout=10)
        logger.debug("Keep-alive ping sent")
    except Exception:
        pass


def _build_scheduler():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from app.services.agent_scheduler import setup_agent_scheduler

    # One instance per job at a time; collapse missed runs instead of bursting.
    scheduler = AsyncIOScheduler(job_defaults={"max_instances": 1, "coalesce": True, "misfire_grace_time": 300})
    count = setup_agent_scheduler(scheduler)
    scheduler.add_job(_self_ping, "interval", minutes=10, id="keep_alive_ping", replace_existing=True)
    scheduler.add_job(_run_reminders, "interval", minutes=30, id="auto_reminders", replace_existing=True)
    scheduler.add_job(_run_campaign_sync, "interval", hours=4, id="auto_campaign_sync", replace_existing=True)
    return scheduler, count + 3


def _scheduler_enabled() -> bool:
    return os.environ.get("RUN_SCHEDULER", "true").lower() not in ("0", "false", "no")


async def _scheduler_leader_loop(leadership) -> None:
    """Start the scheduler in exactly one process; fail over if the leader dies."""
    global _scheduler
    while True:
        try:
            if _scheduler is None:
                if await leadership.try_acquire():
                    _scheduler, count = _build_scheduler()
                    _scheduler.start()
                    logger.info("Scheduler leader: started %d jobs in pid %d", count, os.getpid())
            elif not await leadership.still_leader():
                _scheduler.shutdown(wait=False)
                _scheduler = None
                logger.warning("Scheduler leadership lost; scheduler stopped in pid %d", os.getpid())
        except ImportError:
            logger.warning("APScheduler not installed — scheduling disabled")
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Scheduler leader loop error: %s", type(exc).__name__)
        await asyncio.sleep(SCHEDULER_LEADER_RETRY_SECONDS)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _scheduler, _leader_task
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
        # Exception text can include the connection URL; log the type only.
        logger.error("Database connection failed (%s). Run 'alembic upgrade head' to initialize.", type(e).__name__)

    # Credential health checks — warn on missing/expired secrets
    try:
        from app.core.credential_check import check_credentials
        await check_credentials()
    except Exception as e:
        logger.error("Credential check failed (%s)", type(e).__name__)

    leadership = None
    if _scheduler_enabled():
        from app.core.job_lock import SchedulerLeadership

        leadership = SchedulerLeadership()
        _leader_task = asyncio.create_task(_scheduler_leader_loop(leadership))
    else:
        logger.info("RUN_SCHEDULER disabled — this process runs no background jobs")

    yield

    # Shutdown
    if _leader_task:
        _leader_task.cancel()
        try:
            await _leader_task
        except (asyncio.CancelledError, Exception):
            pass
        _leader_task = None
    if _scheduler:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        logger.info("Agent scheduler stopped")
    if leadership is not None:
        await leadership.release()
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
    allow_headers=["Authorization", "Content-Type", "Accept", "Origin", "X-Requested-With", "X-Request-ID"],
)

# --- Request ID Middleware (runs inside CORS) ---
app.add_middleware(RequestIdMiddleware)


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
app.include_router(handoffs.router, prefix=settings.API_V1_PREFIX)
app.include_router(seed.router, prefix=settings.API_V1_PREFIX)
app.include_router(organizations.router, prefix=settings.API_V1_PREFIX)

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
        "scheduler_role": "leader" if jobs else "standby",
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
async def twilio_diagnostics(request: Request):
    """Check Twilio connectivity — requires diagnostics key for security."""
    _verify_cron_secret(request)  # X-Cron-Key header; never the JWT signing key in a URL
    result = {
        "twilio_configured": bool(settings.TWILIO_ACCOUNT_SID and settings.TWILIO_AUTH_TOKEN),
        "twilio_phone_set": bool(settings.TWILIO_PHONE_NUMBER),
        "sms_webhook_url": f"{settings.BACKEND_BASE_URL}/api/v1/calls/sms" if hasattr(settings, 'BACKEND_BASE_URL') else "https://patientplex-ai-g7ce.onrender.com/api/v1/calls/sms",
        "call_webhook_url": f"{settings.BACKEND_BASE_URL}/api/v1/calls/incoming" if hasattr(settings, 'BACKEND_BASE_URL') else "https://patientplex-ai-g7ce.onrender.com/api/v1/calls/incoming",
        "free_llm_configured": bool(settings.FREE_LLM_API_KEY and settings.FREE_LLM_BASE_URL),
        "free_llm_model": settings.FREE_LLM_MODEL if settings.FREE_LLM_API_KEY else None,
        "claude_api_configured": bool(settings.ANTHROPIC_API_KEY or settings.CLAUDE_API_KEY),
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
            result["twilio_account_status"] = f"connection_error: {type(e).__name__}"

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
                        {"status": m.get("status"), "direction": m.get("direction"), "date": m.get("date_sent")}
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
                        {"status": c.get("status"), "direction": c.get("direction"), "duration": c.get("duration"), "date": c.get("date_created")}
                        for c in calls
                    ]
        except Exception:
            pass

    return result


@app.get("/api/v1/diagnostics/telephony", tags=["diagnostics"])
async def telephony_diagnostics(request: Request):
    """Check telephony provider status — Exotel (primary) + Twilio (backup)."""
    _verify_cron_secret(request)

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
        "claude_api_configured": bool(settings.ANTHROPIC_API_KEY or settings.CLAUDE_API_KEY),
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
            result["exotel_account_status"] = f"connection_error: {type(e).__name__}"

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
    if not hmac.compare_digest(key.encode(), settings.CRON_SECRET.encode()):
        raise HTTPException(status_code=403, detail="Invalid cron key")


async def _cron_response(job_name: str, fn):
    """Run a cron job under the shared run guard (409 if it is already running)."""
    from app.core.job_lock import job_lock

    async with job_lock(job_name) as acquired:
        if not acquired:
            return JSONResponse(status_code=409, content={"skipped": "already_running", "job": job_name})
        return await fn()


async def _run_revenue_agent(agent_cls):
    from app.db.session import async_session_factory

    async with async_session_factory() as db:
        result = await agent_cls(db).run()
        await db.commit()
    return result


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

    async def _job():
        async with async_session_factory() as db:
            service = ReminderService()
            reminder_summary = await service.check_and_send_reminders(db)
            no_show_count = await service.mark_no_shows(db)
            await db.commit()
        return {"reminders": reminder_summary, "no_shows_marked": no_show_count}

    return await _cron_response("reminders", _job)


@app.post("/api/v1/cron/slot-filler", tags=["cron"])
async def trigger_slot_filler(request: Request):
    """Fill empty next-day slots — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.services.revenue_agents import SlotFillerAgent

    return await _cron_response("slot_filler", lambda: _run_revenue_agent(SlotFillerAgent))


@app.post("/api/v1/cron/win-back", tags=["cron"])
async def trigger_win_back(request: Request):
    """Win back overdue patients — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.services.revenue_agents import WinBackAgent

    return await _cron_response("win_back", lambda: _run_revenue_agent(WinBackAgent))


@app.post("/api/v1/cron/review-requests", tags=["cron"])
async def trigger_review_requests(request: Request):
    """Request Google reviews — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.services.revenue_agents import ReviewAgent

    return await _cron_response("review_requests", lambda: _run_revenue_agent(ReviewAgent))


@app.post("/api/v1/cron/doctor-digest", tags=["cron"])
async def trigger_doctor_digest(request: Request):
    """Send daily doctor digest — requires X-Cron-Key header."""
    _verify_cron_secret(request)
    from app.services.revenue_agents import DoctorDigestAgent

    return await _cron_response("doctor_digest", lambda: _run_revenue_agent(DoctorDigestAgent))


@app.post("/api/v1/cron/campaign-sync", tags=["cron"])
async def trigger_campaign_sync(request: Request):
    """Sync campaign performance from Google Ads + Meta into local DB.

    Call every 4 hours via cron-job.org:
    POST https://patientplex-ai-g7ce.onrender.com/api/v1/cron/campaign-sync
    Headers: X-Cron-Key: <your CRON_SECRET value>
    """
    _verify_cron_secret(request)

    async def _job():
        return {**await _sync_campaigns(), "next_sync": "auto — runs every 4 hours"}

    return await _cron_response("campaign_sync", _job)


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
