import asyncio
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import create_engine
from app.api.v1.seed import seed_status, Patient, Campaign, Appointment


def test_inventory_executes_scoped_sql():
    engine = create_engine("sqlite://")
    with engine.connect() as conn:
        class Session:
            async def execute(self, statement):
                return conn.execute(statement)

        for n, model in enumerate((Patient, Campaign, Appointment), 1):
            table = conn.dialect.identifier_preparer.format_table(model.__table__)
            conn.exec_driver_sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, doctor_id TEXT)")
            for owner in [UUID(int=1).hex] * n + [UUID(int=2).hex] * (4-n) + [None]:
                conn.exec_driver_sql(f"INSERT INTO {table} (doctor_id) VALUES (?)", (owner,))

        for tenant, expected in [(1, (1, 2, 3)), (2, (3, 2, 1)), (3, (0, 0, 0))]:
            doctor = SimpleNamespace(id=UUID(int=tenant), full_name="Test", clinic_name="Test")
            result = asyncio.run(seed_status(db=Session(), doctor=doctor))
            assert tuple(result[k] for k in ("patients", "campaigns", "appointments")) == expected
            assert result["reconciliation_status"] == "unverified"
            assert result["initialized"] is False
