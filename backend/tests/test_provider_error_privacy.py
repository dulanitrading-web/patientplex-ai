import inspect
import pytest
from app import main


@pytest.mark.parametrize("handler", [main.twilio_diagnostics, main.telephony_diagnostics, main.trigger_campaign_sync])
def test_provider_errors_do_not_reflect_exception_text(handler):
    source = inspect.getsource(handler)
    assert "str(e)" not in source
    assert "str(exc)" not in source
    if handler is main.trigger_campaign_sync:
        assert '"sync_failed"' in source
        assert "campaign.name" not in source
    else:
        assert '"connection_error"' in source
