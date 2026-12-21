from sqlalchemy import select

from app.models.doctor import Doctor
from app.models.patient import Patient


async def test_filtered_total_before_pagination(client, auth_headers, db_session):
    doctor = await db_session.scalar(select(Doctor))
    for i, name in enumerate(("MatchAlpha", "MatchBeta", "Excluded")):
        db_session.add(Patient(doctor_id=doctor.id, name=name, phone=f"900000000{i}"))
    await db_session.commit()
    for term, offset, total, count in [
        ("Match", 0, 2, 1), ("Match", 1, 2, 1), ("NoSuchName", 0, 0, 0)
    ]:
        response = await client.get(
            "/api/v1/patients/", headers=auth_headers,
            params={"search": term, "offset": offset, "limit": 1},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == total
        assert len(data["patients"]) == count


async def test_patient_offset_bounds(client, auth_headers):
    for offset in (-1, 2**63, 10**40):
        response = await client.get(
            "/api/v1/patients/", headers=auth_headers, params={"offset": offset},
        )
        assert response.status_code == 422
        assert any(error["loc"] == ["query", "offset"] for error in response.json()["detail"])
