import pytest
from sqlalchemy import select

from app.models.doctor import Doctor
from app.models.patient import Patient


@pytest.mark.parametrize("limit", [-1, 0, 201])
async def test_patient_limit_bounds(client, auth_headers, limit):
    response = await client.get("/api/v1/patients/", headers=auth_headers, params={"limit": limit})
    assert response.status_code == 422


async def test_tied_patient_pages(client, auth_headers, db_session):
    doctor = await db_session.scalar(select(Doctor))
    rows = [Patient(doctor_id=doctor.id, name="PageFixture", phone=f"000000000{i}") for i in range(3)]
    db_session.add_all(rows)
    await db_session.flush()
    expected = sorted(str(row.id) for row in rows)
    await db_session.commit()
    for sort in ("name", "visits", "revenue", "last_visit"):
        for offset, patient_id in enumerate(expected):
            response = await client.get("/api/v1/patients/", headers=auth_headers, params={
                "search": "PageFixture", "sort_by": sort, "limit": 1, "offset": offset,
            })
            assert response.status_code == 200
            assert response.json()["total"] == 3
            assert [p["id"] for p in response.json()["patients"]] == [patient_id]


@pytest.mark.parametrize("offset", [-1, 2**63, "not-an-integer"])
async def test_patient_offset_validation_location(client, auth_headers, offset):
    response = await client.get(
        "/api/v1/patients/", headers=auth_headers, params={"offset": offset}
    )
    assert response.status_code == 422
    assert any(error["loc"] == ["query", "offset"] for error in response.json()["detail"])
