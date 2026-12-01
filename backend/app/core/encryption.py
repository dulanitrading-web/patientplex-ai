"""Field-level encryption for sensitive data (OAuth tokens, API keys).

ENCRYPTION_KEY (Fernet) is REQUIRED outside development and is validated at
startup by Settings._validate_encryption_key() in app.core.config, so a
deployment without a usable key never boots. These helpers additionally fail
closed at call time: outside development they raise rather than write/return
plaintext, so a key cleared or corrupted after startup cannot cause tokens to
be stored unencrypted. In development without a key, encrypt/decrypt are
no-ops with a loud warning so tokens can still be tested.

Reads stay backward compatible: rows written before encryption was introduced
(or while the key was missing) hold plaintext, and decrypt_* return them as-is
so existing deployments do not break on read. See decrypt_value().
"""
import json
import logging
from cryptography.fernet import Fernet, InvalidToken
from app.core.config import settings

_logger = logging.getLogger(__name__)
_warned = False

_MISSING_KEY_MESSAGE = (
    "ENCRYPTION_KEY is not set or is not a valid Fernet key in a "
    "non-development environment. Refusing to handle OAuth tokens, as they "
    "would be stored UNENCRYPTED. Generate one: python -c "
    "\"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
)


class EncryptionKeyMissingError(RuntimeError):
    """Raised outside development when no usable ENCRYPTION_KEY is configured."""


def get_fernet():
    """Return a Fernet instance, or None in development without a usable key.

    Raises EncryptionKeyMissingError outside development — callers must never
    fall back to plaintext there.
    """
    global _warned
    key = settings.ENCRYPTION_KEY
    is_development = settings.ENVIRONMENT == "development"

    if not key:
        if not is_development:
            _logger.error(_MISSING_KEY_MESSAGE)
            raise EncryptionKeyMissingError(_MISSING_KEY_MESSAGE)
        if not _warned:
            _logger.warning("ENCRYPTION_KEY not set — tokens stored unencrypted (dev mode)")
            _warned = True
        return None

    try:
        return Fernet(key.encode() if isinstance(key, str) else key)
    except Exception as exc:  # noqa: BLE001 — malformed key is as bad as none
        if not is_development:
            _logger.error("%s (%s)", _MISSING_KEY_MESSAGE, exc)
            raise EncryptionKeyMissingError(f"{_MISSING_KEY_MESSAGE} ({exc})") from exc
        if not _warned:
            _logger.warning(
                "ENCRYPTION_KEY is not a valid Fernet key (%s) — tokens stored "
                "unencrypted (dev mode)",
                exc,
            )
            _warned = True
        return None


def encrypt_value(value: str) -> str:
    """Encrypt a string. Returns base64 ciphertext, or plaintext in dev without key.

    Outside development get_fernet() raises instead of returning None, so this
    can never silently persist plaintext.
    """
    if not value:
        return value
    f = get_fernet()
    if not f:
        return value
    return f.encrypt(value.encode()).decode()


def decrypt_value(value: str) -> str:
    """Decrypt a string, tolerating pre-encryption plaintext (encrypt-on-read).

    BACKWARD COMPATIBILITY: rows written before field encryption existed (or
    while ENCRYPTION_KEY was unset) hold plaintext. Fernet rejects those with
    InvalidToken. Reads must keep working for existing deployments, so the
    stored value is returned as-is and re-encrypted on the next write. This is
    deliberately tolerant on the READ path only — the WRITE path above fails
    closed, so no new plaintext is created outside development.
    """
    if not value:
        return value
    f = get_fernet()
    if not f:
        return value
    try:
        return f.decrypt(value.encode()).decode()
    except InvalidToken:
        # Legacy plaintext row — return as-is; caller encrypts on next save.
        _logger.info("Found pre-encryption plaintext token — will encrypt on next save")
        return value
    except Exception:  # noqa: BLE001 — e.g. non-ascii/undecodable stored value
        _logger.warning("Could not decrypt stored token — returning stored value as-is")
        return value


def encrypt_json(data) -> str:
    """Encrypt a dict/list as JSON. Returns ciphertext or plain JSON in dev."""
    if data is None:
        return None
    f = get_fernet()
    raw = json.dumps(data) if not isinstance(data, str) else data
    if not f:
        return raw
    return f.encrypt(raw.encode()).decode()


def decrypt_json(data) -> dict:
    """Decrypt JSON, tolerating pre-encryption plain JSON and dicts.

    BACKWARD COMPATIBILITY: same read-path tolerance as decrypt_value() — a
    legacy row holding plain JSON (e.g. a Google Calendar token written before
    encryption) is parsed and returned so existing deployments keep working.
    """
    if data is None:
        return None
    if isinstance(data, (dict, list)):
        return data  # Already decoded (e.g. from JSON column)
    f = get_fernet()
    if not f:
        return json.loads(data) if isinstance(data, str) else data
    try:
        return json.loads(f.decrypt(data.encode()).decode())
    except Exception:  # noqa: BLE001 — InvalidToken, bad JSON, bad type
        # Pre-encryption plain JSON fallback
        try:
            return json.loads(data)
        except (json.JSONDecodeError, TypeError):
            _logger.error("Failed to decrypt or parse token data")
            return {}
