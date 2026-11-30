"""Human handoff: escalated conversations reach staff and the AI stays silent."""

import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.conversation import Conversation, ConversationStatus
from app.models.doctor import Doctor
from app.models.patient import Patient
from app.services.ai_receptionist import AIReceptionist, HumanHandoffActive

PHONE = "919800022222"


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch):
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", "")
    monkeypatch.setattr(settings, "FREE_LLM_API_KEY", "")
    monkeypatch.setattr(settings, "WHATSAPP_API_TOKEN", "")


async def _doctor(db_session, clinic) -> Doctor:
    return await db_session.get(Doctor, uuid.UUID(clinic["doctor_id"]))


async def _escalate(db_session, doctor) -> Conversation:
    receptionist = AIReceptionist(doctor, db_session)
    conv = Conversation(doctor_id=doctor.id, patient_phone=PHONE, messages=[
        {"role": "user", "content": "I want to talk to the doctor"},
    ])
    db_session.add(conv)
    await db_session.flush()
    await receptionist._handle_escalate_to_human({"reason": "Patient asked for a person"}, conv)
    await db_session.commit()
    return conv


async def test_escalated_conversation_stops_ai_replies(client, db_session, two_clinics):
    doctor = await _doctor(db_session, two_clinics["A"])
    conv = await _escalate(db_session, doctor)
    assert conv.status == ConversationStatus.ESCALATED

    with pytest.raises(HumanHandoffActive):
        await AIReceptionist(doctor, db_session).process_message(PHONE, "Hello? anyone there")

    # Message kept on the escalated thread; no new AI conversation was opened.
    await db_session.refresh(conv)
    assert conv.messages[-1]["content"] == "Hello? anyone there"
    total = await db_session.scalar(select(func.count()).select_from(Conversation))
    assert total == 1


async def test_whatsapp_webhook_sends_nothing_while_escalated(engine, db_session, two_clinics, monkeypatch):
    from app.api.v1 import whatsapp as wa_api

    doctor = await _doctor(db_session, two_clinics["A"])
    await _escalate(db_session, doctor)

    sent = []

    async def fake_send(**kwargs):
        sent.append(kwargs)
        return {"messages": [{"id": "wamid.x"}]}

    async def fake_find(db, value):
        return await db.get(Doctor, doctor.id)

    monkeypatch.setattr(wa_api.whatsapp_service, "send_message", fake_send)
    monkeypatch.setattr(wa_api, "_find_doctor_by_whatsapp", fake_find)
    monkeypatch.setattr(wa_api, "async_session_factory",
                        async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False))

    await wa_api._process_whatsapp_message(PHONE, "still waiting", "pnid", "+91 99999 99999")
    assert sent == []


async def test_staff_see_and_resolve_handoffs(client, db_session, two_clinics):
    doctor = await _doctor(db_session, two_clinics["A"])
    conv = await _escalate(db_session, doctor)
    with pytest.raises(HumanHandoffActive):
        await AIReceptionist(doctor, db_session).process_message(PHONE, "please call me")

    a, b = two_clinics["A"], two_clinics["B"]
    listing = await client.get("/api/v1/handoffs", headers=a["receptionist"])
    assert listing.status_code == 200
    items = listing.json()["handoffs"]
    assert [h["id"] for h in items] == [str(conv.id)]
    assert items[0]["messages_waiting"] == 1
    assert "Patient asked for a person" in items[0]["reason"]

    # Escalations are also visible via the conversations filter.
    convs = await client.get("/api/v1/whatsapp/conversations?status=ESCALATED", headers=a["owner"])
    assert [c["id"] for c in convs.json()["conversations"]] == [str(conv.id)]

    # Other clinic can neither see nor resolve it.
    assert (await client.get("/api/v1/handoffs", headers=b["owner"])).json()["count"] == 0
    resp = await client.post(f"/api/v1/handoffs/{conv.id}/resolve", headers=b["owner"], json={})
    assert resp.status_code == 404

    resp = await client.post(f"/api/v1/handoffs/{conv.id}/resolve", headers=a["owner"], json={"resume_ai": True})
    assert resp.status_code == 200 and resp.json()["status"] == "ACTIVE"
    resp = await client.post(f"/api/v1/handoffs/{conv.id}/resolve", headers=a["owner"], json={})
    assert resp.status_code == 409

    # AI answers again once handed back.
    reply = await AIReceptionist(doctor, db_session).process_message(PHONE, "hi")
    assert isinstance(reply, str) and reply


async def test_sms_reply_suppressed_while_escalated(client, db_session, two_clinics, monkeypatch):
    doctor = await _doctor(db_session, two_clinics["A"])
    doctor.twilio_phone_number = "+919812345678"
    await db_session.commit()
    await _escalate(db_session, doctor)
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", "")
    resp = await client.post("/api/v1/calls/sms", data={
        "From": PHONE, "To": "+919812345678", "Body": "hello",
    })
    assert resp.status_code == 200
    assert "<Message>" not in resp.text


async def test_stop_opts_patient_out_and_start_opts_back_in(db_session, two_clinics):
    doctor = await _doctor(db_session, two_clinics["A"])
    reply = await AIReceptionist(doctor, db_session).process_message(PHONE, "STOP")
    assert "START" in reply
    patient = await db_session.scalar(select(Patient).where(Patient.doctor_id == doctor.id))
    assert patient.whatsapp_opt_out is True and patient.phone == "+919800022222"

    await AIReceptionist(doctor, db_session).process_message(PHONE, "start")
    await db_session.refresh(patient)
    assert patient.whatsapp_opt_out is False
