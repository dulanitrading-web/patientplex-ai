"""AI provider service and ChatGPT Ads status — all HTTP is mocked.

No real provider is contacted: every outbound httpx.AsyncClient is replaced
with one backed by httpx.MockTransport.
"""

import json
import logging

import httpx
import pytest

from app.core.config import settings
from app.services import ai
from app.services import chatgpt_ads_engine as cgt
from app.services.ai_receptionist import AIReceptionist, _CLAUDE_FALLBACK_MARKER

_RealAsyncClient = httpx.AsyncClient

FAKE_ANTHROPIC_KEY = "sk-ant-test-0000000000"
FAKE_OPENAI_KEY = "sk-openai-test-0000000000"
FAKE_ADS_KEY = "ads-test-0000000000"
PATIENT_TEXT = "My name is Ravi Sharma, phone 9876543210, I have tooth pain"


@pytest.fixture(autouse=True)
def clean_ai_settings(monkeypatch):
    for name, value in {
        "AI_PROVIDER": "anthropic", "AI_MODEL": "", "AI_EFFORT": "low",
        "ANTHROPIC_API_KEY": "", "CLAUDE_API_KEY": "", "ANTHROPIC_MODEL": "",
        "OPENAI_API_KEY": "", "OPENAI_MODEL": "",
        "FREE_LLM_API_KEY": "", "FREE_LLM_BASE_URL": "", "FREE_LLM_MODEL": "",
        "CHATGPT_ADS_API_KEY": "", "CHATGPT_ADS_API_BASE": "https://api.ads.openai.com/v1",
    }.items():
        monkeypatch.setattr(settings, name, value)
    cgt._status_cache.clear()

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(ai.asyncio, "sleep", no_sleep)


@pytest.fixture
def mock_http(monkeypatch):
    """Route all outbound httpx.AsyncClient traffic to a handler; record requests."""
    state = {"handler": None, "requests": []}

    def handler(request: httpx.Request):
        state["requests"].append(request)
        return state["handler"](request)

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return _RealAsyncClient(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(ai.httpx, "AsyncClient", factory)
    return state


def anthropic_ok(text="Hello from Claude", **extra):
    return httpx.Response(200, json={
        "content": [{"type": "thinking", "thinking": "", "signature": "sig"}, {"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 10, "output_tokens": 5},
        **extra,
    })


# ─── Shared text service ────────────────────────────────────────────────────


async def test_missing_key_raises_without_calling_provider(mock_http):
    mock_http["handler"] = lambda r: pytest.fail("provider must not be called")
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", "hi")
    assert err.value.kind == "not_configured"
    assert mock_http["requests"] == []


async def test_unsupported_provider_is_not_configured(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "AI_PROVIDER", "groq")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", FAKE_OPENAI_KEY)
    assert ai.configured() is False
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", "hi")
    assert err.value.kind == "not_configured"


async def test_invalid_key_401_is_auth_error_and_secret_free(monkeypatch, mock_http, caplog):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    mock_http["handler"] = lambda r: httpx.Response(401, json={"error": {"type": "authentication_error"}})
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", PATIENT_TEXT)
    assert err.value.kind == "auth"
    assert err.value.status_code == 401
    assert len(mock_http["requests"]) == 1  # 401 is not retried
    assert FAKE_ANTHROPIC_KEY not in str(err.value)
    assert FAKE_ANTHROPIC_KEY not in caplog.text
    assert "9876543210" not in caplog.text and "Ravi" not in caplog.text


async def test_timeout_is_reported(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)

    def raise_timeout(request):
        raise httpx.ReadTimeout("timed out", request=request)

    mock_http["handler"] = raise_timeout
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", "hi")
    assert err.value.kind == "timeout"


async def test_provider_5xx_is_retried_then_raised(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    mock_http["handler"] = lambda r: httpx.Response(529, json={"error": {"type": "overloaded_error"}})
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", "hi")
    assert err.value.kind == "provider_error"
    assert len(mock_http["requests"]) == 3


async def test_retired_model_404_is_model_unavailable(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    monkeypatch.setattr(settings, "AI_MODEL", "claude-sonnet-4-20250514")
    mock_http["handler"] = lambda r: httpx.Response(404, json={"error": {"type": "not_found_error"}})
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", "hi")
    assert err.value.kind == "model_unavailable"


async def test_empty_text_is_an_error_not_a_canned_reply(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    mock_http["handler"] = lambda r: httpx.Response(200, json={
        "content": [{"type": "thinking", "thinking": "", "signature": "s"}], "stop_reason": "max_tokens",
    })
    with pytest.raises(ai.AIProviderError) as err:
        await ai.generate_text("sys", "hi")
    assert err.value.kind == "bad_response"


async def test_anthropic_success_uses_current_model_and_legacy_key(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", FAKE_ANTHROPIC_KEY)
    mock_http["handler"] = lambda r: anthropic_ok("Namaste")
    text = await ai.generate_text(
        "sys", "hi", history=[{"role": "assistant", "content": "lead-in"}, {"role": "user", "content": "q1"},
                              {"role": "assistant", "content": "a1"}],
    )
    assert text == "Namaste"
    req = mock_http["requests"][0]
    body = json.loads(req.content)
    assert str(req.url) == "https://api.anthropic.com/v1/messages"
    assert req.headers["x-api-key"] == FAKE_ANTHROPIC_KEY
    assert body["model"] == "claude-sonnet-5-5"
    assert body["output_config"] == {"effort": "low"}
    assert "temperature" not in body
    assert body["messages"][0]["role"] == "user"  # leading assistant turn dropped
    assert body["messages"][-1] == {"role": "user", "content": "hi"}


async def test_openai_success_uses_responses_api(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "AI_PROVIDER", "openai")
    monkeypatch.setattr(settings, "OPENAI_API_KEY", FAKE_OPENAI_KEY)
    mock_http["handler"] = lambda r: httpx.Response(200, json={"output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": "Hi from OpenAI"}]},
    ]})
    assert await ai.generate_text("sys", "hi") == "Hi from OpenAI"
    req = mock_http["requests"][0]
    body = json.loads(req.content)
    assert str(req.url) == "https://api.openai.com/v1/responses"
    assert req.headers["authorization"] == f"Bearer {FAKE_OPENAI_KEY}"
    assert body["model"] == "gpt-6.1-terra"
    assert body["reasoning"] == {"effort": "low"}
    assert body["store"] is False


def test_ai_status_reports_presence_only(monkeypatch):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", FAKE_OPENAI_KEY)
    monkeypatch.setattr(settings, "FREE_LLM_API_KEY", "gsk-test")
    monkeypatch.setattr(settings, "FREE_LLM_BASE_URL", "https://api.groq.com/openai/v1")
    status = ai.ai_status()
    dumped = json.dumps(status)
    for secret in (FAKE_ANTHROPIC_KEY, FAKE_OPENAI_KEY, "gsk-test"):
        assert secret not in dumped
    assert status["text_generation"]["provider"] == "anthropic"
    assert status["text_generation"]["key_present"] is True
    assert status["text_generation"]["model"] == "claude-sonnet-5-5"
    assert status["free_llm"]["model"] == "openai/gpt-oss-120b"
    assert status["receptionist"]["chain"] == [
        "free_llm:openai/gpt-oss-120b", "anthropic:claude-sonnet-5-5", "rule_based_template",
    ]


# ─── Receptionist ───────────────────────────────────────────────────────────


def _bare_receptionist():
    return AIReceptionist.__new__(AIReceptionist)


async def test_receptionist_without_keys_uses_fallback(mock_http):
    mock_http["handler"] = lambda r: pytest.fail("provider must not be called")
    assert await _bare_receptionist()._call_claude_api("sys", [{"role": "user", "content": "hi"}]) is None


async def test_receptionist_free_llm_failure_falls_through_to_anthropic(monkeypatch, mock_http, caplog):
    monkeypatch.setattr(settings, "FREE_LLM_API_KEY", "gsk-test")
    monkeypatch.setattr(settings, "FREE_LLM_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr(settings, "CLAUDE_API_KEY", FAKE_ANTHROPIC_KEY)

    def handler(request):
        if request.url.host == "api.groq.com":
            return httpx.Response(500)
        return anthropic_ok("Booked")

    mock_http["handler"] = handler
    caplog.set_level(logging.DEBUG)
    result = await _bare_receptionist()._call_claude_api("sys", [{"role": "user", "content": PATIENT_TEXT}])
    assert result["content"][-1]["text"] == "Booked"
    groq_body = json.loads(mock_http["requests"][0].content)
    assert groq_body["model"] == "openai/gpt-oss-120b"
    anthropic_body = json.loads(mock_http["requests"][-1].content)
    assert anthropic_body["model"] == "claude-sonnet-5-5"
    assert anthropic_body["tools"]
    assert "9876543210" not in caplog.text and "gsk-test" not in caplog.text


async def test_receptionist_tool_loop_preserves_thinking_blocks(monkeypatch):
    r = _bare_receptionist()
    tool_turn = {
        "stop_reason": "tool_use",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "sig-1"},
            {"type": "tool_use", "id": "toolu_1", "name": "get_clinic_directions", "input": {}},
        ],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
    final_turn = {"stop_reason": "end_turn", "content": [{"type": "text", "text": "Here you go"}], "usage": {}}
    seen = []

    async def fake_call(system_prompt, messages):
        seen.append([dict(m) for m in messages])
        return tool_turn if len(seen) == 1 else final_turn

    async def fake_tool(*args, **kwargs):
        return "directions"

    monkeypatch.setattr(r, "_call_claude_api", fake_call)
    monkeypatch.setattr(r, "_execute_tool", fake_tool)
    text, usage = await r._call_claude_with_tools("sys", [{"role": "user", "content": "where?"}], None, "x")
    assert text == "Here you go"
    assert usage["source"] == "ai"
    assert seen[1][1]["content"][0]["type"] == "thinking"


async def test_receptionist_no_text_goes_to_labelled_fallback(monkeypatch):
    r = _bare_receptionist()

    async def fake_call(system_prompt, messages):
        return {"stop_reason": "max_tokens", "content": [{"type": "thinking", "thinking": ""}], "usage": {}}

    monkeypatch.setattr(r, "_call_claude_api", fake_call)
    text, _ = await r._call_claude_with_tools("sys", [{"role": "user", "content": "hi"}], None, "x")
    assert text == _CLAUDE_FALLBACK_MARKER


# ─── Dashboard AI chat ──────────────────────────────────────────────────────


async def test_ai_chat_without_key_is_labelled_template(client, auth_headers):
    resp = await client.post("/api/v1/ai-chat/message", headers=auth_headers, json={"message": "hello"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["source"] == "template"
    assert data["ai_error"] == "not_configured"


async def test_ai_chat_invalid_key_is_labelled_template(client, auth_headers, monkeypatch, mock_http):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    mock_http["handler"] = lambda r: httpx.Response(401)
    resp = await client.post("/api/v1/ai-chat/message", headers=auth_headers, json={"message": "hello"})
    data = resp.json()
    assert data["source"] == "template"
    assert data["ai_error"] == "auth"
    assert data["reply"].startswith("AI provider unavailable")


async def test_ai_chat_success_is_labelled_ai(client, auth_headers, monkeypatch, mock_http):
    monkeypatch.setattr(settings, "ANTHROPIC_API_KEY", FAKE_ANTHROPIC_KEY)
    mock_http["handler"] = lambda r: anthropic_ok("You have 0 appointments today.")
    resp = await client.post("/api/v1/ai-chat/message", headers=auth_headers, json={"message": "appointments?"})
    data = resp.json()
    assert data["source"] == "ai"
    assert data["reply"] == "You have 0 appointments today."


async def test_ai_status_endpoint(client, auth_headers, monkeypatch):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", FAKE_OPENAI_KEY)
    resp = await client.get("/api/v1/ai-chat/status", headers=auth_headers)
    assert resp.status_code == 200
    assert FAKE_OPENAI_KEY not in resp.text
    assert resp.json()["text_generation"]["configured"] is False  # anthropic selected, no key


# ─── ChatGPT Ads status ─────────────────────────────────────────────────────


async def test_chatgpt_ads_not_configured(client, auth_headers, mock_http):
    mock_http["handler"] = lambda r: pytest.fail("no call without a key")
    resp = await client.get("/api/v1/chatgpt-ads/status", headers=auth_headers)
    data = resp.json()
    assert data["status"] == "not_configured"
    assert data["credential_env_var"] == "CHATGPT_ADS_API_KEY"
    integrations = (await client.get("/api/v1/auth/integrations", headers=auth_headers)).json()
    assert integrations["chatgpt_ads"]["status"] == "not_configured"
    assert integrations["ai_provider"]["status"] == "not_connected"


async def test_chatgpt_ads_rejects_model_key(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "OPENAI_API_KEY", FAKE_OPENAI_KEY)
    monkeypatch.setattr(settings, "CHATGPT_ADS_API_KEY", FAKE_OPENAI_KEY)
    mock_http["handler"] = lambda r: pytest.fail("no call with a model key")
    assert (await cgt.check_chatgpt_ads_status())["status"] == "misconfigured"


@pytest.mark.parametrize("code,expected", [
    (401, "credentials_invalid"), (403, "not_eligible"), (404, "not_supported"), (500, "error"),
])
async def test_chatgpt_ads_error_statuses(monkeypatch, mock_http, code, expected):
    monkeypatch.setattr(settings, "CHATGPT_ADS_API_KEY", FAKE_ADS_KEY)
    mock_http["handler"] = lambda r: httpx.Response(code, json={"error": "x"})
    result = await cgt.check_chatgpt_ads_status()
    assert result["status"] == expected
    assert FAKE_ADS_KEY not in json.dumps(result)


async def test_chatgpt_ads_timeout(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "CHATGPT_ADS_API_KEY", FAKE_ADS_KEY)

    def raise_timeout(request):
        raise httpx.ConnectTimeout("timeout", request=request)

    mock_http["handler"] = raise_timeout
    assert (await cgt.check_chatgpt_ads_status())["status"] == "error"


async def test_chatgpt_ads_connected_only_after_read_only_check(client, auth_headers, monkeypatch, mock_http):
    monkeypatch.setattr(settings, "CHATGPT_ADS_API_KEY", FAKE_ADS_KEY)
    mock_http["handler"] = lambda r: httpx.Response(200, json={
        "id": "acct_1", "account_name": "Test Dental", "status": "active",
        "currency_code": "USD", "review": {"status": "approved"},
    })
    resp = await client.get("/api/v1/chatgpt-ads/status?refresh=true", headers=auth_headers)
    data = resp.json()
    assert data["status"] == "connected"
    assert data["account"]["account_name"] == "Test Dental"
    req = mock_http["requests"][0]
    assert req.method == "GET"
    assert str(req.url) == "https://api.ads.openai.com/v1/ad_account"
    assert req.content == b""  # nothing about the clinic or patients is sent
    assert req.headers["authorization"] == f"Bearer {FAKE_ADS_KEY}"


async def test_chatgpt_ads_rejected_account_is_not_eligible(monkeypatch, mock_http):
    monkeypatch.setattr(settings, "CHATGPT_ADS_API_KEY", FAKE_ADS_KEY)
    mock_http["handler"] = lambda r: httpx.Response(200, json={"id": "a", "review": {"status": "rejected"}})
    assert (await cgt.check_chatgpt_ads_status())["status"] == "not_eligible"


async def test_chatgpt_campaign_is_local_draft_and_cannot_resume(client, onboarded_doctor, db_session, mock_http):
    from sqlalchemy import select

    from app.models.campaign import CampaignStatus
    from app.models.doctor import Doctor

    mock_http["handler"] = lambda r: pytest.fail("no outbound call when drafting")
    resp = await client.post("/api/v1/chatgpt-ads/campaigns", headers=onboarded_doctor, json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == CampaignStatus.DRAFT.value
    assert "does not create or launch" in body["note"]
    campaign_id = body["campaign_id"]

    resume = await client.put(f"/api/v1/chatgpt-ads/campaigns/{campaign_id}/resume", headers=onboarded_doctor)
    assert resume.status_code == 409
    perf = await client.get(f"/api/v1/chatgpt-ads/campaigns/{campaign_id}/performance", headers=onboarded_doctor)
    assert perf.status_code == 200
    assert perf.json()["data_source"] == "local_only"
    assert mock_http["requests"] == []

    # Another doctor cannot read this campaign.
    other = await client.post("/api/v1/auth/signup", json={
        "full_name": "Dr. Other", "email": "other-cgt@patientplex.ai",
        "phone": "+919888888888", "password": "TestPass123!",
    })
    other_headers = {"Authorization": f"Bearer {other.json()['access_token']}"}
    denied = await client.get(f"/api/v1/chatgpt-ads/campaigns/{campaign_id}/performance", headers=other_headers)
    assert denied.status_code == 404
    assert (await db_session.execute(select(Doctor))).scalars().first() is not None
