import asyncio
from uuid import UUID
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from app.api.v1.seed import Appointment, Campaign, Patient, seed_status


def test_inventory_binds_authenticated_doctor_on_every_count():
    for tenant in (UUID(int=17), UUID(int=83)):
        db = AsyncMock()
        db.execute.return_value = Mock(scalar=Mock(return_value=0))
        doctor = SimpleNamespace(id=tenant, full_name="Unit", clinic_name="Unit")
        asyncio.run(seed_status(db=db, doctor=doctor))
        assert db.execute.await_count == 3
        for call, model in zip(db.execute.await_args_list, (Patient, Campaign, Appointment)):
            statement = call.args[0]
            predicate = statement.whereclause
            assert predicate is not None
            assert predicate.compare(model.doctor_id == tenant, compare_values=True)
