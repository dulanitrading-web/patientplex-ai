import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from app.api.v1.seed import seed_status


@pytest.mark.parametrize('identity', [None, True, False, '', '  ', [], {}, 1.0, b'1', 1, 'invalid'])
def test_invalid_identity_never_queries_inventory(identity):
    db = AsyncMock()
    with pytest.raises(HTTPException) as error:
        asyncio.run(seed_status(db=db, doctor=SimpleNamespace(id=identity)))
    assert error.value.status_code == 403
    db.execute.assert_not_called()
