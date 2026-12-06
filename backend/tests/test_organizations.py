"""Tests for the multi-clinic organizations layer.

Covers:
- Organization creation
- Inviting a member
- Role-based access (non-owner cannot change roles)
- Tenant isolation (doctor from org A cannot see org B members)
- Backwards compatibility (endpoints work for doctors with no organization)
"""

import uuid
import pytest
import pytest_asyncio

from app.core.security import create_access_token


# ─── Helpers ───

async def _signup(client, label: str) -> tuple[str, str]:
    """Create a doctor and return (token, doctor_id)."""
    email = f"org-test-{label}-{uuid.uuid4().hex[:8]}@patientplex.ai"
    resp = await client.post("/api/v1/auth/signup", json={
        "full_name": f"Dr. {label.title()}",
        "email": email,
        "phone": "+919876543210",
        "password": "TestPass123!",
    })
    assert resp.status_code == 201, resp.text
    token = resp.json()["access_token"]
    me = await client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    return token, me.json()["id"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ─── Tests ───

@pytest.mark.asyncio
async def test_create_organization(client):
    """A doctor can create an organization and becomes OWNER."""
    token, doctor_id = await _signup(client, "owner")

    resp = await client.post("/api/v1/organizations", json={
        "name": "Smile Dental Group",
    }, headers=_auth(token))
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["name"] == "Smile Dental Group"
    assert data["owner_doctor_id"] == doctor_id
    assert "slug" in data
    assert data["plan_name"] == "free"


@pytest.mark.asyncio
async def test_create_org_duplicate_prevented(client):
    """A doctor who already has an org cannot create another."""
    token, _ = await _signup(client, "dup")

    resp1 = await client.post("/api/v1/organizations", json={
        "name": "First Org",
    }, headers=_auth(token))
    assert resp1.status_code == 201

    resp2 = await client.post("/api/v1/organizations", json={
        "name": "Second Org",
    }, headers=_auth(token))
    assert resp2.status_code == 409


@pytest.mark.asyncio
async def test_get_my_organization(client):
    """GET /organizations/mine returns the doctor's org."""
    token, _ = await _signup(client, "mine")

    # Before creating — 404
    resp = await client.get("/api/v1/organizations/mine", headers=_auth(token))
    assert resp.status_code == 404

    # Create
    await client.post("/api/v1/organizations", json={"name": "My Org"}, headers=_auth(token))

    # After — 200
    resp = await client.get("/api/v1/organizations/mine", headers=_auth(token))
    assert resp.status_code == 200
    assert resp.json()["name"] == "My Org"


@pytest.mark.asyncio
async def test_invite_member(client):
    """OWNER can invite a member by email."""
    owner_token, _ = await _signup(client, "inv-owner")
    await client.post("/api/v1/organizations", json={"name": "Invite Org"}, headers=_auth(owner_token))

    resp = await client.post("/api/v1/organizations/invite", json={
        "email": "newdoc@example.com",
        "role": "DOCTOR",
    }, headers=_auth(owner_token))
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["user_email"] == "newdoc@example.com"
    assert data["role"] == "DOCTOR"


@pytest.mark.asyncio
async def test_invite_duplicate_prevented(client):
    """Cannot invite the same email twice."""
    owner_token, _ = await _signup(client, "inv-dup")
    await client.post("/api/v1/organizations", json={"name": "Dup Inv Org"}, headers=_auth(owner_token))

    await client.post("/api/v1/organizations/invite", json={
        "email": "same@example.com", "role": "DOCTOR",
    }, headers=_auth(owner_token))

    resp = await client.post("/api/v1/organizations/invite", json={
        "email": "same@example.com", "role": "RECEPTIONIST",
    }, headers=_auth(owner_token))
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_list_members(client):
    """Members endpoint lists the OWNER plus invited members."""
    owner_token, _ = await _signup(client, "list-owner")
    await client.post("/api/v1/organizations", json={"name": "List Org"}, headers=_auth(owner_token))
    await client.post("/api/v1/organizations/invite", json={
        "email": "member1@example.com", "role": "RECEPTIONIST",
    }, headers=_auth(owner_token))

    resp = await client.get("/api/v1/organizations/members", headers=_auth(owner_token))
    assert resp.status_code == 200
    members = resp.json()
    assert len(members) == 2  # owner + 1 invite
    roles = {m["role"] for m in members}
    assert "OWNER" in roles
    assert "RECEPTIONIST" in roles


@pytest.mark.asyncio
async def test_non_owner_cannot_change_roles(client):
    """A DOCTOR-role member cannot change roles."""
    owner_token, _ = await _signup(client, "rbac-owner")
    member_token, member_id = await _signup(client, "rbac-doc")

    await client.post("/api/v1/organizations", json={"name": "RBAC Org"}, headers=_auth(owner_token))

    # Get the member's email to invite them
    me_resp = await client.get("/api/v1/auth/me", headers=_auth(member_token))
    member_email = me_resp.json()["email"]

    # Invite the second doctor
    inv_resp = await client.post("/api/v1/organizations/invite", json={
        "email": member_email, "role": "DOCTOR",
    }, headers=_auth(owner_token))
    assert inv_resp.status_code == 201

    # List members as the member (now has access via auto-link)
    members_resp = await client.get("/api/v1/organizations/members", headers=_auth(member_token))
    assert members_resp.status_code == 200

    # Find the owner member's ID
    members = members_resp.json()
    owner_member = next(m for m in members if m["role"] == "OWNER")

    # DOCTOR tries to change the owner's role — should fail
    resp = await client.put(
        f"/api/v1/organizations/members/{owner_member['id']}/role",
        json={"role": "ADMIN"},
        headers=_auth(member_token),
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_tenant_isolation_cross_org(client):
    """Doctor from org A cannot see org B's members."""
    owner_a_token, _ = await _signup(client, "iso-a")
    owner_b_token, _ = await _signup(client, "iso-b")

    await client.post("/api/v1/organizations", json={"name": "Org Alpha"}, headers=_auth(owner_a_token))
    await client.post("/api/v1/organizations", json={"name": "Org Beta"}, headers=_auth(owner_b_token))

    # A invites a member
    await client.post("/api/v1/organizations/invite", json={
        "email": "alpha-member@example.com", "role": "DOCTOR",
    }, headers=_auth(owner_a_token))

    # B lists their own members — should NOT see A's invite
    resp_b = await client.get("/api/v1/organizations/members", headers=_auth(owner_b_token))
    assert resp_b.status_code == 200
    b_emails = {m["user_email"] for m in resp_b.json()}
    assert "alpha-member@example.com" not in b_emails

    # A lists their own — should see it
    resp_a = await client.get("/api/v1/organizations/members", headers=_auth(owner_a_token))
    assert resp_a.status_code == 200
    a_emails = {m["user_email"] for m in resp_a.json()}
    assert "alpha-member@example.com" in a_emails


@pytest.mark.asyncio
async def test_remove_member(client):
    """OWNER can remove a non-owner member."""
    owner_token, _ = await _signup(client, "rm-owner")
    await client.post("/api/v1/organizations", json={"name": "Remove Org"}, headers=_auth(owner_token))

    inv_resp = await client.post("/api/v1/organizations/invite", json={
        "email": "removeme@example.com", "role": "RECEPTIONIST",
    }, headers=_auth(owner_token))
    member_id = inv_resp.json()["id"]

    resp = await client.delete(
        f"/api/v1/organizations/members/{member_id}",
        headers=_auth(owner_token),
    )
    assert resp.status_code == 200

    # Verify member is gone
    members_resp = await client.get("/api/v1/organizations/members", headers=_auth(owner_token))
    assert len(members_resp.json()) == 1  # only owner remains


@pytest.mark.asyncio
async def test_cannot_remove_owner(client):
    """The OWNER cannot be removed."""
    owner_token, _ = await _signup(client, "cant-rm")
    await client.post("/api/v1/organizations", json={"name": "No Remove Owner Org"}, headers=_auth(owner_token))

    members_resp = await client.get("/api/v1/organizations/members", headers=_auth(owner_token))
    owner_member = next(m for m in members_resp.json() if m["role"] == "OWNER")

    resp = await client.delete(
        f"/api/v1/organizations/members/{owner_member['id']}",
        headers=_auth(owner_token),
    )
    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_backwards_compat_no_org(client):
    """Existing endpoints work for doctors who have no organization.

    This verifies the foundation layer is purely additive and doesn't
    break single-clinic doctors.
    """
    token, doctor_id = await _signup(client, "compat")

    # Auth/me still works
    me_resp = await client.get("/api/v1/auth/me", headers=_auth(token))
    assert me_resp.status_code == 200
    assert me_resp.json()["id"] == doctor_id

    # Staff endpoints still work (empty list is fine)
    staff_resp = await client.get("/api/v1/staff/", headers=_auth(token))
    assert staff_resp.status_code == 200

    # Organizations/mine returns 404 — not an error, just "no org"
    org_resp = await client.get("/api/v1/organizations/mine", headers=_auth(token))
    assert org_resp.status_code == 404


@pytest.mark.asyncio
async def test_invite_existing_doctor_auto_links(client):
    """Inviting an email that matches an existing doctor auto-links them."""
    owner_token, _ = await _signup(client, "autolink-owner")
    member_token, member_id = await _signup(client, "autolink-member")

    await client.post("/api/v1/organizations", json={"name": "Autolink Org"}, headers=_auth(owner_token))

    # Get the member's email
    me_resp = await client.get("/api/v1/auth/me", headers=_auth(member_token))
    member_email = me_resp.json()["email"]

    inv_resp = await client.post("/api/v1/organizations/invite", json={
        "email": member_email, "role": "DOCTOR",
    }, headers=_auth(owner_token))
    assert inv_resp.status_code == 201
    data = inv_resp.json()
    assert data["doctor_id"] == member_id  # auto-linked
    assert data["accepted_at"] is not None  # auto-accepted
