import asyncio

import pytest
from fastapi import HTTPException


def test_retired_initializer_never_touches_session():
    from app.api.v1.seed import initialize_clinic_data

    class ForbiddenSession:
        def __getattribute__(self, name):
            pytest.fail(f"unexpected session access: {name}")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(initialize_clinic_data(db=ForbiddenSession(), doctor=object()))
    assert exc.value.status_code == 410
