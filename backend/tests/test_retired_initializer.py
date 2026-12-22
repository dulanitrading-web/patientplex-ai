import asyncio
import inspect

import pytest
from fastapi import HTTPException


def test_retired_initializer_has_no_direct_session_dependency():
    from app.api.v1.auth import get_current_doctor
    from app.api.v1.seed import initialize_clinic_data

    params = inspect.signature(initialize_clinic_data).parameters
    assert list(params) == ["doctor"]
    assert params["doctor"].default.dependency is get_current_doctor

    with pytest.raises(HTTPException) as exc:
        asyncio.run(initialize_clinic_data(doctor=object()))
    assert exc.value.status_code == 410
