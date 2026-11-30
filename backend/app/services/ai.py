"""Shared access to AI model providers.

Every outbound call to a model provider goes through this module so that
credentials, model IDs, timeouts, retries, error classification and logging
behave the same everywhere:

* ``generate_text`` — plain text generation with the configured provider
  (``AI_PROVIDER`` = ``anthropic`` or ``openai``), used by the dashboard chat,
  ad-copy generation and the background agents.
* ``anthropic_messages`` / ``openai_compatible_chat`` — raw Messages API and
  chat-completions calls used by the WhatsApp/SMS receptionist, which needs
  tool use.
* ``ai_status`` — a truthful, secret-free summary of what is configured.

Nothing here logs prompts, patient messages, phone numbers or credentials;
log lines carry only the provider name, HTTP status and error class.
"""

import asyncio
import logging
from urllib.parse import urlparse

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"

# Defaults verified against provider docs on 2026-11-30:
#   https://platform.claude.com/docs/en/about-claude/models/overview
#   https://developers.openai.com/api/docs/models
#   https://console.groq.com/docs/models (+ /docs/deprecations)
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
DEFAULT_OPENAI_MODEL = "gpt-6.1-terra"
DEFAULT_FREE_LLM_MODEL = "openai/gpt-oss-120b"

SUPPORTED_PROVIDERS = ("anthropic", "openai")

_RETRY_ATTEMPTS = 3
_DEFAULT_TIMEOUT = httpx.Timeout(30, connect=5)


class AIProviderError(RuntimeError):
    """A provider failure with a safe, caller-facing description.

    ``kind`` is one of: not_configured, auth, timeout, unreachable,
    rate_limited, model_unavailable, invalid_request, provider_error,
    bad_response.
    """

    def __init__(self, message: str, *, kind: str = "provider_error", status_code: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code


# ─── Configuration helpers ──────────────────────────────────────────────────


def provider() -> str:
    return (settings.AI_PROVIDER or "").strip().lower()


def anthropic_api_key() -> str:
    return settings.ANTHROPIC_API_KEY or settings.CLAUDE_API_KEY


def anthropic_model() -> str:
    return settings.ANTHROPIC_MODEL or DEFAULT_ANTHROPIC_MODEL


def openai_model() -> str:
    return settings.OPENAI_MODEL or DEFAULT_OPENAI_MODEL


def free_llm_configured() -> bool:
    return bool(settings.FREE_LLM_API_KEY and settings.FREE_LLM_BASE_URL)


def free_llm_model() -> str:
    return settings.FREE_LLM_MODEL or DEFAULT_FREE_LLM_MODEL


def text_model() -> str:
    """Model used by ``generate_text`` for the configured provider."""
    if settings.AI_MODEL:
        return settings.AI_MODEL
    return openai_model() if provider() == "openai" else anthropic_model()


def configured() -> bool:
    """True when the provider selected by AI_PROVIDER has a key set."""
    if provider() == "anthropic":
        return bool(anthropic_api_key())
    if provider() == "openai":
        return bool(settings.OPENAI_API_KEY)
    return False


def ai_status() -> dict:
    """Describe AI configuration without revealing any secret values.

    Reports key *presence* only. It does not call the providers, so a present
    key may still be rejected; such failures surface as errors at call time.
    """
    active = provider()
    if active == "anthropic":
        key_vars, key_present = ["ANTHROPIC_API_KEY", "CLAUDE_API_KEY"], bool(anthropic_api_key())
    elif active == "openai":
        key_vars, key_present = ["OPENAI_API_KEY"], bool(settings.OPENAI_API_KEY)
    else:
        key_vars, key_present = [], False

    text_generation = {
        "provider": active or None,
        "provider_supported": active in SUPPORTED_PROVIDERS,
        "model": text_model() if active in SUPPORTED_PROVIDERS else None,
        "key_env_vars": key_vars,
        "key_present": key_present,
        "configured": configured(),
        "used_by": ["dashboard_ai_chat", "ad_copy_generation", "agents"],
    }

    free_llm_host = urlparse(settings.FREE_LLM_BASE_URL).hostname if settings.FREE_LLM_BASE_URL else None
    receptionist_chain = []
    if free_llm_configured():
        receptionist_chain.append(f"free_llm:{free_llm_model()}")
    if anthropic_api_key():
        receptionist_chain.append(f"anthropic:{anthropic_model()}")
    receptionist_chain.append("rule_based_template")

    return {
        "text_generation": text_generation,
        "receptionist": {
            "chain": receptionist_chain,
            "ai_available": len(receptionist_chain) > 1,
            "note": "The WhatsApp/SMS receptionist uses FREE_LLM_* first, then Anthropic; "
                    "it does not use OPENAI_API_KEY.",
        },
        "free_llm": {
            "configured": free_llm_configured(),
            "api_key_present": bool(settings.FREE_LLM_API_KEY),
            "base_url_host": free_llm_host,
            "model": free_llm_model(),
        },
        "anthropic": {"key_present": bool(anthropic_api_key()), "model": anthropic_model()},
        "openai": {"key_present": bool(settings.OPENAI_API_KEY), "model": openai_model()},
    }


# ─── Transport ──────────────────────────────────────────────────────────────


def _classify_status(provider_name: str, status: int) -> AIProviderError:
    if status in (401, 403):
        return AIProviderError(f"{provider_name} rejected the API key (HTTP {status})", kind="auth", status_code=status)
    if status == 404:
        return AIProviderError(
            f"{provider_name} model or endpoint not found (HTTP 404) — check the model ID",
            kind="model_unavailable", status_code=status,
        )
    if status == 429:
        return AIProviderError(f"{provider_name} rate limit or quota exceeded (HTTP 429)", kind="rate_limited", status_code=status)
    if status >= 500:
        return AIProviderError(f"{provider_name} is unavailable (HTTP {status})", kind="provider_error", status_code=status)
    return AIProviderError(f"{provider_name} rejected the request (HTTP {status})", kind="invalid_request", status_code=status)


async def _post_json(provider_name: str, url: str, headers: dict, payload: dict, timeout: httpx.Timeout | float) -> dict:
    """POST with retries on 429/5xx; raise AIProviderError on any failure."""
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(_RETRY_ATTEMPTS):
                response = await client.post(url, headers=headers, json=payload)
                if response.status_code != 429 and response.status_code < 500:
                    break
                if attempt < _RETRY_ATTEMPTS - 1:
                    await asyncio.sleep(2 ** attempt)
    except httpx.TimeoutException:
        logger.warning("AI provider timeout: provider=%s", provider_name)
        raise AIProviderError(f"{provider_name} timed out", kind="timeout") from None
    except httpx.HTTPError as exc:
        logger.warning("AI provider transport error: provider=%s kind=%s", provider_name, type(exc).__name__)
        raise AIProviderError(f"{provider_name} could not be reached", kind="unreachable") from None

    if not response.is_success:
        logger.warning("AI provider rejected request: provider=%s status=%s", provider_name, response.status_code)
        raise _classify_status(provider_name, response.status_code)
    try:
        data = response.json()
    except ValueError:
        raise AIProviderError(f"{provider_name} returned an invalid response", kind="bad_response") from None
    if not isinstance(data, dict):
        raise AIProviderError(f"{provider_name} returned an invalid response", kind="bad_response")
    return data


def _effort() -> str:
    return (settings.AI_EFFORT or "").strip().lower()


async def anthropic_messages(payload: dict, *, timeout: httpx.Timeout | float = _DEFAULT_TIMEOUT) -> dict:
    """Call the Anthropic Messages API and return the raw response JSON."""
    key = anthropic_api_key()
    if not key:
        raise AIProviderError("Anthropic API key is not configured", kind="not_configured")
    body = {"model": anthropic_model(), **payload}
    if _effort() and "output_config" not in body:
        body["output_config"] = {"effort": _effort()}
    headers = {
        "x-api-key": key,
        "anthropic-version": ANTHROPIC_VERSION,
        "content-type": "application/json",
    }
    return await _post_json("anthropic", ANTHROPIC_MESSAGES_URL, headers, body, timeout)


async def openai_compatible_chat(
    payload: dict, *, timeout: httpx.Timeout | float = _DEFAULT_TIMEOUT,
) -> dict:
    """Call the FREE_LLM_* OpenAI-compatible chat-completions endpoint (e.g. Groq)."""
    if not free_llm_configured():
        raise AIProviderError("FREE_LLM_API_KEY / FREE_LLM_BASE_URL are not configured", kind="not_configured")
    url = f"{settings.FREE_LLM_BASE_URL.rstrip('/')}/chat/completions"
    headers = {"Authorization": f"Bearer {settings.FREE_LLM_API_KEY}", "Content-Type": "application/json"}
    body = {"model": free_llm_model(), **payload}
    return await _post_json("free_llm", url, headers, body, timeout)


# ─── Text generation ────────────────────────────────────────────────────────


async def generate_text(
    system_prompt: str,
    user_prompt: str,
    *,
    max_tokens: int = 2048,
    history: list[dict] | None = None,
) -> str:
    """Generate text with the configured provider.

    ``history`` is an optional list of ``{"role": "user"|"assistant", "content": str}``
    turns placed before ``user_prompt``. Raises AIProviderError on any failure;
    callers must not present a substitute as AI output.
    """
    active = provider()
    if active not in SUPPORTED_PROVIDERS:
        raise AIProviderError(f"Unsupported AI_PROVIDER '{active}'", kind="not_configured")
    if not configured():
        raise AIProviderError("AI provider credentials are not configured", kind="not_configured")

    turns = [
        {"role": turn["role"], "content": turn["content"]}
        for turn in (history or [])
        if turn.get("role") in ("user", "assistant") and turn.get("content")
    ]
    while turns and turns[0]["role"] == "assistant":
        turns.pop(0)  # Conversations must open with a user turn
    turns.append({"role": "user", "content": user_prompt})

    if active == "anthropic":
        # Thinking counts toward max_tokens on current Claude models.
        data = await anthropic_messages({
            "model": text_model(),
            "system": system_prompt,
            "messages": turns,
            "max_tokens": max_tokens,
        })
        try:
            blocks = data["content"]
            text = "\n".join(b["text"] for b in blocks if b.get("type") == "text").strip()
        except (KeyError, TypeError, AttributeError):
            raise AIProviderError("anthropic returned an invalid response", kind="bad_response") from None
    else:
        payload = {
            "model": text_model(),
            "instructions": system_prompt,
            "input": turns,
            "max_output_tokens": max_tokens,
            "store": False,
        }
        if _effort():
            payload["reasoning"] = {"effort": _effort()}
        data = await _post_json(
            "openai", OPENAI_RESPONSES_URL,
            {"Authorization": f"Bearer {settings.OPENAI_API_KEY}", "Content-Type": "application/json"},
            payload, _DEFAULT_TIMEOUT,
        )
        try:
            text = "\n".join(
                block["text"]
                for item in data["output"] if item.get("type") == "message"
                for block in item["content"] if block.get("type") == "output_text"
            ).strip()
        except (KeyError, TypeError, AttributeError):
            raise AIProviderError("openai returned an invalid response", kind="bad_response") from None

    if not text:
        raise AIProviderError(f"{active} returned no text", kind="bad_response")
    return text
