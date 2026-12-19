"""Prevent accidental logging of provider exception payloads."""
import inspect

from app.main import lifespan


def test_scheduler_errors_log_exception_class_only():
    source = inspect.getsource(lifespan)
    for job in ("Reminder", "Campaign sync"):
        assert f'logger.error("{job} job failed: %s", type(exc).__name__)' in source
        assert f'logger.error("{job} job failed: %s", exc)' not in source
