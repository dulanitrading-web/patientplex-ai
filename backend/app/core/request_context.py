"""Request context: per-request ID via contextvars + ASGI middleware.

The request_id is generated for every inbound request and propagated through
all log records via RequestIdFilter.  When the client sends an X-Request-ID
header the value is reused; otherwise a new UUID4 is minted.
"""

import logging
import uuid
from contextvars import ContextVar

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

# ------------------------------------------------------------------ context var
request_id_var: ContextVar[str] = ContextVar("request_id", default="")


def get_request_id() -> str:
    """Return the current request ID (empty string outside a request)."""
    return request_id_var.get()


# ------------------------------------------------------------------ middleware
class RequestIdMiddleware(BaseHTTPMiddleware):
    """Attach a unique request ID to every request/response cycle.

    * Reuses the client-supplied ``X-Request-ID`` header when present.
    * Sets the ``X-Request-ID`` response header so callers can correlate.
    * Stores the ID in :data:`request_id_var` for the logging filter.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex
        token = request_id_var.set(rid)
        try:
            response: Response = await call_next(request)
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            request_id_var.reset(token)


# ------------------------------------------------------------------ log filter
class RequestIdFilter(logging.Filter):
    """Inject ``request_id`` into every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()  # type: ignore[attr-defined]
        return True


# ------------------------------------------------------------------ log setup
def configure_logging(*, json_output: bool = True) -> None:
    """Configure the root logger.

    Parameters
    ----------
    json_output:
        When *True* (non-development), use ``python-json-logger`` for
        structured JSON output.  When *False*, keep the default
        human-readable format for local development.
    """
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # Remove any existing handlers to avoid duplicates on reload.
    root.handlers.clear()

    handler = logging.StreamHandler()
    handler.addFilter(RequestIdFilter())

    if json_output:
        try:
            from pythonjsonlogger.json import JsonFormatter

            formatter = JsonFormatter(
                fmt="%(asctime)s %(levelname)s %(name)s %(request_id)s %(message)s",
                rename_fields={"asctime": "timestamp", "levelname": "level", "name": "logger"},
            )
        except ImportError:
            # Fallback if python-json-logger is not installed (e.g. lightweight dev).
            formatter = logging.Formatter(
                "%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s - %(message)s"
            )
    else:
        formatter = logging.Formatter(
            "%(asctime)s %(levelname)-8s [%(request_id)s] %(name)s - %(message)s"
        )

    handler.setFormatter(formatter)
    root.addHandler(handler)
