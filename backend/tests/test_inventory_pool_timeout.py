import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import TimeoutError as PoolTimeout

from app.api.v1.seed import seed_status


@pytest.mark.parametrize("index", range(3))
def test_pool_timeout_stops_inventory_and_hides_details(index):
    result = Mock()
    result.scalar.return_value = 0
    execute = AsyncMock(side_effect=[result] * index + [PoolTimeout("private")])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(seed_status(
            db=SimpleNamespace(execute=execute),
            doctor=SimpleNamespace(id=UUID(int=1)),
        ))
    assert exc.value.status_code == 503
    assert exc.value.detail == "Inventory count unavailable"
    assert exc.value.__suppress_context__
    assert execute.await_count == index + 1
