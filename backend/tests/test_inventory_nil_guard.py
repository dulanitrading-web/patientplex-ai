import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import HTTPException


def test_nil_clinic_denied_before_inventory_read():
    from app.api.v1.seed import seed_status

    db = AsyncMock()
    doctor = SimpleNamespace(id=UUID(int=0))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(seed_status(db=db, doctor=doctor))
    assert exc.value.status_code == 403
    db.execute.assert_not_called()
