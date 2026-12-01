"""Audit logging for sensitive operations.

Audit records carry structured fields (action, actor, resource, details) that a
plain `%(message)s` formatter silently drops. `JsonLogFormatter` below renders
every record — message plus any extra fields — as a single JSON object so the
fields survive into the platform's log stream (Render, Docker, etc.).

Call `configure_audit_logging()` once during process startup (web app or
background worker) after any `logging.basicConfig()` call.
"""
import json
import logging
import sys
from datetime import datetime, timezone

audit_logger = logging.getLogger("patientplex.audit")

# LogRecord attributes that are built in; anything else on a record came from
# `extra={...}` and belongs in the JSON payload.
_RESERVED_RECORD_ATTRS = frozenset(
    {
        "args", "asctime", "created", "exc_info", "exc_text", "filename",
        "funcName", "levelname", "levelno", "lineno", "module", "msecs",
        "message", "msg", "name", "pathname", "process", "processName",
        "relativeCreated", "stack_info", "taskName", "thread", "threadName",
    }
)


class JsonLogFormatter(logging.Formatter):
    """Render a LogRecord as one line of JSON, keeping `extra={...}` fields."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_ATTRS or key.startswith("_"):
                continue
            payload[key] = value

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        return json.dumps(payload, default=str)


def configure_audit_logging(stream=None) -> logging.Logger:
    """Attach the JSON formatter to the audit logger.

    Idempotent: repeated calls (e.g. worker + in-app scheduler in one process)
    do not stack handlers. `propagate` is turned off so audit records are not
    re-emitted by the root handler installed by `logging.basicConfig()`, which
    would print them as the bare message with every field dropped.
    """
    handler_name = "patientplex-audit-json"

    for existing in audit_logger.handlers:
        if getattr(existing, "name", None) == handler_name:
            return audit_logger

    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.name = handler_name
    handler.setFormatter(JsonLogFormatter())

    audit_logger.addHandler(handler)
    audit_logger.setLevel(logging.INFO)
    audit_logger.propagate = False
    return audit_logger


def log_audit(action: str, actor_id: str = None, resource: str = None, details: dict = None):
    # A missing handler means startup never configured logging; without this the
    # record would fall through to the root logger and lose every field.
    if not audit_logger.handlers:
        configure_audit_logging()

    audit_logger.info(
        "AUDIT",
        extra={
            "action": action,
            "actor_id": str(actor_id) if actor_id else None,
            "resource": resource,
            "details": details,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
