import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from fastapi import HTTPException


@pytest.mark.parametrize("missing", [0, 1, 2, None])
@pytest.mark.parametrize("invalid", [None, -1, False, 1.5, "0"])
def test_inventory_distinguishes_missing_from_zero(missing, invalid):
    from app.api.v1.seed import seed_status

    rows = [Mock() for _ in range(3)]
    for index, row in enumerate(rows):
        row.scalar.return_value = invalid if index == missing else 0
    db = SimpleNamespace(execute=AsyncMock(side_effect=rows))
    doctor = SimpleNamespace(id=UUID(int=1), full_name="", clinic_name="")
    if missing is None:
        data = asyncio.run(seed_status(db=db, doctor=doctor))
        assert [data[k] for k in ("patients", "campaigns", "appointments")] == [0, 0, 0]
        assert data["reconciliation_status"] == "unverified"
    else:
        with pytest.raises(HTTPException) as error:
            asyncio.run(seed_status(db=db, doctor=doctor))
        assert error.value.status_code == 503


def test_authenticated_clinic_cannot_initialize_synthetic_data():
    from app.api.v1.seed import initialize_clinic_data

    doctor = SimpleNamespace(id=UUID(int=1))
    with pytest.raises(HTTPException) as error:
        asyncio.run(initialize_clinic_data(doctor=doctor))
    assert error.value.status_code == 410
