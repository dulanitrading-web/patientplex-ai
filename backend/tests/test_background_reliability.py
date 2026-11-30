"""Background jobs, outreach agents and telephony callbacks.

Meta is simulated with httpx.MockTransport; all numbers are synthetic.
"""

import asyncio
import logging
import uuid
from datetime import date, datetime, time, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.call_log import CallLog, CallStatus
from app.models.conversation import Appointment, AppointmentStatus, Conversation
from app.models.message_delivery import MessageDelivery
from app.models.patient import Patient
from app.services import revenue_agents
from tests.test_whatsapp_reliability import (  # noqa: F401  (fixture re-export)
    healthy_meta, install_meta, make_doctor, meta_config,
)


@pytest.fixture(autouse=True)
def _jobs_use_test_db(engine, monkeypatch):
    """Point run guards and job sessions at the SQLite test database."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core import job_lock
    from app.db import session as db_session_module

    monkeypatch.setattr(job_lock, "_default_engine", lambda: engine)
    monkeypatch.setattr(db_session_module, "async_session_factory",
                        async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False))


def _posts(calls):
    return [c for c in calls if c.method == "POST"]


# ------------------------------------------------------------ run guards

async def test_job_lock_rejects_overlapping_run():
    from app.core.job_lock import job_lock, run_exclusive

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return "done"

    first = asyncio.create_task(run_exclusive("unit-test-job", slow))
    await started.wait()
    assert await run_exclusive("unit-test-job", slow) == {"skipped": "already_running"}
    async with job_lock("unit-test-job") as acquired:
        assert acquired is False
    release.set()
    assert await first == "done"


async def test_failing_job_does_not_raise_into_scheduler():
    from app.core.job_lock import run_exclusive
    from app.services import agent_scheduler

    async def boom():
        raise RuntimeError("synthetic failure +919812345678")

    assert await run_exclusive("unit-test-fail", boom) == {"error": "RuntimeError"}
    # Next run still possible: the lock was released.
    async def ok():
        return 1
    assert await run_exclusive("unit-test-fail", ok) == 1

    class Broken:
        async def execute(self, triggered_by):
            raise RuntimeError("agent down")

    orig = agent_scheduler.get_agent
    agent_scheduler.get_agent = lambda name: Broken()
    try:
        assert await agent_scheduler._run_scheduled_agent("synthetic") is None
    finally:
        agent_scheduler.get_agent = orig


def test_scheduler_jobs_never_overlap():
    from app.main import _build_scheduler

    scheduler, count = _build_scheduler()
    assert count == len(scheduler.get_jobs())
    assert scheduler._job_defaults["max_instances"] == 1
    assert scheduler._job_defaults["coalesce"] is True


async def test_scheduler_disabled_by_env(monkeypatch):
    from app import main

    monkeypatch.setenv("RUN_SCHEDULER", "false")
    assert main._scheduler_enabled() is False
    monkeypatch.setenv("RUN_SCHEDULER", "true")
    assert main._scheduler_enabled() is True


# ------------------------------------------------------------ cron + health

async def test_cron_endpoints_fail_closed_without_secret(client, monkeypatch):
    monkeypatch.setattr(settings, "CRON_SECRET", "")
    resp = await client.post("/api/v1/cron/reminders")
    assert resp.status_code == 503  # was a NameError -> 500


async def test_cron_wrong_key_and_overlap(client, monkeypatch):
    from app.core.job_lock import job_lock

    monkeypatch.setattr(settings, "CRON_SECRET", "synthetic-cron-secret")
    assert (await client.post("/api/v1/cron/win-back", headers={"X-Cron-Key": "nope"})).status_code == 403
    async with job_lock("win_back") as acquired:
        assert acquired
        resp = await client.post("/api/v1/cron/win-back", headers={"X-Cron-Key": "synthetic-cron-secret"})
    assert resp.status_code == 409
    assert resp.json()["skipped"] == "already_running"


async def test_diagnostics_never_accept_secret_key_in_url(client, monkeypatch):
    monkeypatch.setattr(settings, "CRON_SECRET", "synthetic-cron-secret")
    resp = await client.get(f"/api/v1/diagnostics/twilio?key={settings.SECRET_KEY}")
    assert resp.status_code == 403
    resp = await client.get(f"/api/v1/diagnostics/telephony?key={settings.SECRET_KEY}")
    assert resp.status_code == 403


async def test_health_reports_database_state_without_secrets(client, monkeypatch):
    from app.db import session as db_session_module

    resp = await client.get("/health")
    assert resp.status_code == 200 and resp.json() == {"ok": True}

    class BrokenFactory:
        def __call__(self):
            raise OSError("could not connect to postgres://user:pw@db/x")

    monkeypatch.setattr(db_session_module, "async_session_factory", BrokenFactory())
    resp = await client.get("/health")
    assert resp.status_code == 503
    assert "pw" not in resp.text and "postgres" not in resp.text


# ------------------------------------------------------------ outreach agents

@pytest.fixture
def daytime(monkeypatch):
    monkeypatch.setattr(revenue_agents, "_is_quiet_hours", lambda: False)


async def _patient(db, doctor, phone, **extra):
    p = Patient(doctor_id=doctor.id, name="Synthetic", phone=phone, source="Website", **extra)
    db.add(p)
    await db.flush()
    return p


async def test_slot_filler_respects_consent_bookings_and_cooldown(db_session, monkeypatch, meta_config, daytime):
    calls = install_meta(monkeypatch, healthy_meta())
    doctor = await make_doctor(db_session)
    lead = await _patient(db_session, doctor, "+919800000001")
    await _patient(db_session, doctor, "+919800000002", whatsapp_opt_out=True)
    await _patient(db_session, doctor, "+919800000003")
    db_session.add(Appointment(
        doctor_id=doctor.id, patient_name="Synthetic", patient_phone="919800000003", treatment="Cleaning",
        appointment_date=date.today() + timedelta(days=5), appointment_time=time(11, 0),
    ))
    await db_session.commit()

    result = await revenue_agents.SlotFillerAgent(db_session).run()
    assert result["results"][0]["leads_messaged"] == 1
    sent = _posts(calls)
    assert len(sent) == 1
    assert sent[0].read().decode().count("9800000001") == 1
    assert "STOP" in sent[0].read().decode()

    # Next run (e.g. cron fired twice) does not message the same lead again.
    await revenue_agents.SlotFillerAgent(db_session).run()
    assert len(_posts(calls)) == 1
    await db_session.refresh(lead)
    assert lead.last_outreach_at is not None
    rows = (await db_session.scalars(select(MessageDelivery).where(MessageDelivery.purpose == "slot_filler"))).all()
    assert len(rows) == 1 and rows[0].recipient_last4 == "0001"


async def test_win_back_once_per_cooldown(db_session, monkeypatch, meta_config, daytime):
    calls = install_meta(monkeypatch, healthy_meta())
    doctor = await make_doctor(db_session)
    old = datetime.now(timezone.utc) - timedelta(days=200)
    await _patient(db_session, doctor, "+919800000011", total_visits=2, last_visit_date=old)
    await _patient(db_session, doctor, "+919800000012", total_visits=2, last_visit_date=old, whatsapp_opt_out=True)
    await db_session.commit()

    for _ in range(2):
        await revenue_agents.WinBackAgent(db_session).run()
    assert len(_posts(calls)) == 1


async def test_review_agent_sends_once_and_skips_opt_out(db_session, monkeypatch, meta_config, daytime):
    calls = install_meta(monkeypatch, healthy_meta())
    doctor = await make_doctor(db_session)
    three_h = datetime.now(timezone.utc) - timedelta(hours=3)
    for phone in ("919800000021", "919800000022"):
        db_session.add(Appointment(
            doctor_id=doctor.id, patient_name="Synthetic", patient_phone=phone, treatment="Cleaning",
            appointment_date=date.today(), appointment_time=time(9, 0),
            status=AppointmentStatus.ATTENDED, updated_at=three_h,
        ))
    await _patient(db_session, doctor, "+919800000022", whatsapp_opt_out=True)
    await db_session.commit()

    first = await revenue_agents.ReviewAgent(db_session).run()  # used to raise AttributeError
    assert first["review_requests_sent"] == 1 and first["skipped_opt_out"] == 1
    second = await revenue_agents.ReviewAgent(db_session).run()
    assert second["review_requests_sent"] == 0
    assert len(_posts(calls)) == 1


async def test_doctor_digest_runs_and_sends_once_per_day(db_session, monkeypatch, meta_config):
    calls = install_meta(monkeypatch, healthy_meta())
    await make_doctor(db_session)
    await db_session.commit()
    first = await revenue_agents.DoctorDigestAgent(db_session).run()  # used to raise AttributeError
    assert first["digests_sent"] == 1
    second = await revenue_agents.DoctorDigestAgent(db_session).run()
    assert second["digests_sent"] == 0
    assert len(_posts(calls)) == 1


async def test_quiet_hours_send_nothing(db_session, monkeypatch, meta_config):
    calls = install_meta(monkeypatch, healthy_meta())
    monkeypatch.setattr(revenue_agents, "_is_quiet_hours", lambda: True)
    doctor = await make_doctor(db_session)
    await _patient(db_session, doctor, "+919800000031")
    await db_session.commit()
    assert (await revenue_agents.SlotFillerAgent(db_session).run()) == {"skipped": "quiet_hours"}
    assert _posts(calls) == []


# ------------------------------------------------------------ telephony callbacks

TRACKING = "+918000000077"
CALLER = "+919811100099"


@pytest.fixture
async def call_clinic(db_session, monkeypatch, meta_config):
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", "")  # development: unsigned allowed
    doctor = await make_doctor(db_session, twilio_phone_number=TRACKING)
    await db_session.commit()
    return doctor


async def _incoming(client, sid, caller=CALLER):
    return await client.post("/api/v1/calls/incoming", data={"From": caller, "To": TRACKING, "CallSid": sid})


async def _status(client, sid, status="no-answer"):
    return await client.post("/api/v1/calls/status", data={"CallSid": sid, "CallStatus": status, "CallDuration": "0"})


async def test_duplicate_call_webhooks_create_one_log_and_one_followup(client, db_session, monkeypatch, call_clinic, caplog):
    calls = install_meta(monkeypatch, healthy_meta())
    caplog.set_level(logging.INFO)

    assert (await _incoming(client, "CA-dup-1")).status_code == 200
    assert (await _incoming(client, "CA-dup-1")).status_code == 200  # provider retry
    assert await db_session.scalar(select(func.count()).select_from(CallLog)) == 1

    # Intermediate callback must not count as a missed call.
    await _status(client, "CA-dup-1", "ringing")
    assert _posts(calls) == []

    assert (await _status(client, "CA-dup-1")).status_code == 200
    assert (await _status(client, "CA-dup-1")).status_code == 200  # duplicate callback
    assert len(_posts(calls)) == 1
    log = await db_session.scalar(select(CallLog))
    await db_session.refresh(log)
    assert log.status == CallStatus.WHATSAPP_TRIGGERED
    assert await db_session.scalar(select(func.count()).select_from(Conversation)) == 1

    # No caller number in logs.
    assert "9811100099" not in caplog.text


async def test_repeat_missed_calls_get_one_followup(client, db_session, monkeypatch, call_clinic):
    calls = install_meta(monkeypatch, healthy_meta())
    for sid in ("CA-rep-1", "CA-rep-2"):
        await _incoming(client, sid)
        await _status(client, sid)
    assert len(_posts(calls)) == 1


async def test_opted_out_caller_gets_no_followup(client, db_session, monkeypatch, call_clinic):
    calls = install_meta(monkeypatch, healthy_meta())
    await _patient(db_session, call_clinic, CALLER, whatsapp_opt_out=True)
    await db_session.commit()
    await _incoming(client, "CA-opt-1")
    await _status(client, "CA-opt-1")
    assert _posts(calls) == []


async def test_call_to_unknown_number_is_not_a_500(client, db_session, monkeypatch, call_clinic):
    resp = await client.post("/api/v1/calls/incoming",
                             data={"From": CALLER, "To": "+917000000000", "CallSid": "CA-unknown"})
    assert resp.status_code == 200
    assert await db_session.scalar(select(func.count()).select_from(CallLog)) == 0
