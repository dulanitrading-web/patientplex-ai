import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1.seed import seed_status


@pytest.mark.parametrize("doctor", [None, SimpleNamespace(), SimpleNamespace(id=None), SimpleNamespace(id=''), SimpleNamespace(id='  '), SimpleNamespace(id=True), SimpleNamespace(id=False)])
def test_inventory_requires_identity(doctor):
    db = AsyncMock()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(seed_status(db=db, doctor=doctor))
    assert exc.value.status_code == 403
    db.execute.assert_not_called()
