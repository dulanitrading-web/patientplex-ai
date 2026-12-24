import asyncio
from uuid import UUID
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.api.v1.seed import seed_status


def test_inventory_is_not_reconciliation():
    doctor = SimpleNamespace(id=UUID(int=1), full_name="Test", clinic_name="Unit")
    for counts in ((0, 0, 0), (0, 2, 3), (9, 2, 3), (10, 2, 3), (100, 2, 3), (10, 0, 0), (0, 0, 1), (0, 1, 0)):
        db = AsyncMock()
        db.execute.side_effect = [Mock(scalar=Mock(return_value=n)) for n in counts]
        result = asyncio.run(seed_status(db=db, doctor=doctor))
        assert result["initialized"] is False
        assert result["reconciliation_status"] == "unverified"
        assert (result["patients"], result["campaigns"], result["appointments"]) == counts
