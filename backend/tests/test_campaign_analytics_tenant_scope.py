from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.models.campaign import AdPlatform, CampaignStatus
from app.services.analytics_service import AnalyticsService


@pytest.mark.asyncio
async def test_campaign_booking_query_scopes_conversion_to_tenant():
    tenant_id, campaign_id = uuid4(), uuid4()
    campaign = SimpleNamespace(
        id=campaign_id, name="isolated test", platform=AdPlatform.GOOGLE,
        status=CampaignStatus.ACTIVE, spend=0, impressions=0, clicks=0,
        conversions=0, daily_budget=0, cost_per_conversion=0, last_synced_at=None,
    )
    campaigns = MagicMock()
    campaigns.scalars.return_value.all.return_value = [campaign]
    bookings = MagicMock()
    bookings.scalar.return_value = 0
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[campaigns, bookings])

    result = await AnalyticsService(db).get_campaign_performance(tenant_id)

    query = db.execute.await_args_list[1].args[0]
    compiled = query.compile()
    assert "doctor_id" in str(compiled)
    assert tenant_id in compiled.params.values()
    assert campaign_id in compiled.params.values()
    assert result["campaigns"][0]["bookings"] == 0
