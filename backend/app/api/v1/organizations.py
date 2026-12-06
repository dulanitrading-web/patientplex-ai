"""Organization management — multi-clinic foundation.

Endpoints:
- POST /organizations             — Create an organization (doctor becomes OWNER)
- GET  /organizations/mine        — Get the requesting doctor's organization
- POST /organizations/invite      — Invite a member by email + role
- GET  /organizations/members     — List organization members
- PUT  /organizations/members/{id}/role — Change a member's role (OWNER only)
- DELETE /organizations/members/{id}    — Remove a member (OWNER/ADMIN only)

All endpoints require authentication.  Organization-specific endpoints verify
the requesting doctor is a member of that organization.
"""

import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.auth import get_current_doctor
from app.db.session import get_db
from app.models.doctor import Doctor
from app.models.organization import Organization, OrganizationMember, OrgRole

router = APIRouter(prefix="/organizations", tags=["organizations"])

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{1,98}[a-z0-9]$")


def _slugify(name: str) -> str:
    """Convert an organization name to a URL-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if len(slug) < 3:
        slug = slug + "-org"
    return slug[:100]


# ─── Schemas ───


class OrganizationCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    slug: str | None = Field(default=None, max_length=100)


class OrganizationResponse(BaseModel):
    id: str
    name: str
    slug: str
    owner_doctor_id: str
    plan_name: str
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


class InviteMemberRequest(BaseModel):
    email: EmailStr
    role: str = Field(default="DOCTOR")


class MemberResponse(BaseModel):
    id: str
    organization_id: str
    doctor_id: str | None = None
    user_email: str
    role: str
    invited_at: datetime
    accepted_at: datetime | None = None
    created_at: datetime

    model_config = {"from_attributes": True}


class UpdateRoleRequest(BaseModel):
    role: str = Field(...)


# ─── Helpers ───


async def _get_membership(
    db: AsyncSession, org_id: uuid.UUID, doctor_id: uuid.UUID
) -> OrganizationMember | None:
    """Return the membership row for a doctor in an org, or None."""
    result = await db.execute(
        select(OrganizationMember).where(
            and_(
                OrganizationMember.organization_id == org_id,
                OrganizationMember.doctor_id == doctor_id,
            )
        )
    )
    return result.scalar_one_or_none()


async def _get_doctor_org(db: AsyncSession, doctor: Doctor) -> Organization | None:
    """Return the organization the doctor belongs to, or None."""
    if doctor.organization_id:
        result = await db.execute(
            select(Organization).where(Organization.id == doctor.organization_id)
        )
        return result.scalar_one_or_none()
    # Fallback: check membership table
    result = await db.execute(
        select(OrganizationMember).where(
            OrganizationMember.doctor_id == doctor.id
        )
    )
    member = result.scalar_one_or_none()
    if member:
        org_result = await db.execute(
            select(Organization).where(Organization.id == member.organization_id)
        )
        return org_result.scalar_one_or_none()
    return None


def _serialize_org(org: Organization) -> dict:
    return {
        "id": str(org.id),
        "name": org.name,
        "slug": org.slug,
        "owner_doctor_id": str(org.owner_doctor_id),
        "plan_name": org.plan_name,
        "created_at": org.created_at.isoformat() if org.created_at else None,
        "updated_at": org.updated_at.isoformat() if org.updated_at else None,
    }


def _serialize_member(m: OrganizationMember) -> dict:
    return {
        "id": str(m.id),
        "organization_id": str(m.organization_id),
        "doctor_id": str(m.doctor_id) if m.doctor_id else None,
        "user_email": m.user_email,
        "role": m.role.value if isinstance(m.role, OrgRole) else str(m.role),
        "invited_at": m.invited_at.isoformat() if m.invited_at else None,
        "accepted_at": m.accepted_at.isoformat() if m.accepted_at else None,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _validate_role(role_str: str) -> OrgRole:
    """Parse and validate a role string."""
    try:
        return OrgRole(role_str.upper())
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid role '{role_str}'. Must be one of: {', '.join(r.value for r in OrgRole)}",
        )


# ─── Endpoints ───


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_organization(
    payload: OrganizationCreate,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Create an organization.  The requesting doctor becomes OWNER."""
    # Check if doctor already has an org
    existing = await _get_doctor_org(db, doctor)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already belong to an organization.",
        )

    slug = payload.slug or _slugify(payload.name)
    if not _SLUG_RE.match(slug):
        slug = _slugify(payload.name)

    # Ensure slug uniqueness — append random suffix if taken
    base_slug = slug
    for _ in range(10):
        dup = await db.execute(
            select(Organization).where(Organization.slug == slug)
        )
        if dup.scalar_one_or_none() is None:
            break
        slug = f"{base_slug}-{uuid.uuid4().hex[:6]}"
    else:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Could not generate a unique slug.  Please provide one.",
        )

    org = Organization(
        name=payload.name,
        slug=slug,
        owner_doctor_id=doctor.id,
        plan_name="free",
    )
    db.add(org)
    await db.flush()

    # Add the creator as OWNER member
    member = OrganizationMember(
        organization_id=org.id,
        doctor_id=doctor.id,
        user_email=doctor.email,
        role=OrgRole.OWNER,
        accepted_at=datetime.now(timezone.utc),
    )
    db.add(member)

    # Link doctor to organization
    doctor.organization_id = org.id

    await db.commit()
    await db.refresh(org)

    return _serialize_org(org)


@router.get("/mine")
async def get_my_organization(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Return the requesting doctor's organization, or 404."""
    org = await _get_doctor_org(db, doctor)
    if not org:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="You do not belong to an organization yet.",
        )
    return _serialize_org(org)


@router.post("/invite", status_code=status.HTTP_201_CREATED)
async def invite_member(
    payload: InviteMemberRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Invite a member to the organization by email.  OWNER or ADMIN only."""
    org = await _get_doctor_org(db, doctor)
    if not org:
        raise HTTPException(status_code=404, detail="You do not belong to an organization.")

    membership = await _get_membership(db, org.id, doctor.id)
    if not membership or membership.role not in (OrgRole.OWNER, OrgRole.ADMIN):
        raise HTTPException(status_code=403, detail="Only the organization owner or admin can invite members.")

    role = _validate_role(payload.role)

    # Prevent duplicate invites
    existing = await db.execute(
        select(OrganizationMember).where(
            and_(
                OrganizationMember.organization_id == org.id,
                OrganizationMember.user_email == payload.email,
            )
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="This email has already been invited.")

    # Check if the email belongs to an existing doctor — auto-link
    doc_result = await db.execute(
        select(Doctor).where(Doctor.email == payload.email)
    )
    target_doctor = doc_result.scalar_one_or_none()

    member = OrganizationMember(
        organization_id=org.id,
        doctor_id=target_doctor.id if target_doctor else None,
        user_email=payload.email,
        role=role,
        accepted_at=datetime.now(timezone.utc) if target_doctor else None,
    )
    db.add(member)

    # If target doctor exists, link them to the org
    if target_doctor and not target_doctor.organization_id:
        target_doctor.organization_id = org.id

    await db.commit()
    await db.refresh(member)

    return _serialize_member(member)


@router.get("/members")
async def list_members(
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """List all members of the requesting doctor's organization."""
    org = await _get_doctor_org(db, doctor)
    if not org:
        raise HTTPException(status_code=404, detail="You do not belong to an organization.")

    # Verify membership (tenant isolation)
    membership = await _get_membership(db, org.id, doctor.id)
    if not membership:
        raise HTTPException(status_code=403, detail="You are not a member of this organization.")

    result = await db.execute(
        select(OrganizationMember).where(
            OrganizationMember.organization_id == org.id
        )
    )
    members = result.scalars().all()
    return [_serialize_member(m) for m in members]


@router.put("/members/{member_id}/role")
async def update_member_role(
    member_id: uuid.UUID,
    payload: UpdateRoleRequest,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Change a member's role.  OWNER only."""
    org = await _get_doctor_org(db, doctor)
    if not org:
        raise HTTPException(status_code=404, detail="You do not belong to an organization.")

    my_membership = await _get_membership(db, org.id, doctor.id)
    if not my_membership or my_membership.role != OrgRole.OWNER:
        raise HTTPException(status_code=403, detail="Only the organization owner can change roles.")

    # Find the target member — scoped to this org (tenant isolation)
    result = await db.execute(
        select(OrganizationMember).where(
            and_(
                OrganizationMember.id == member_id,
                OrganizationMember.organization_id == org.id,
            )
        )
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Member not found in your organization.")

    new_role = _validate_role(payload.role)

    # Cannot demote yourself as owner
    if target.doctor_id == doctor.id and new_role != OrgRole.OWNER:
        raise HTTPException(status_code=400, detail="Cannot change your own role.  Transfer ownership first.")

    target.role = new_role
    await db.commit()
    await db.refresh(target)

    return _serialize_member(target)


@router.delete("/members/{member_id}", status_code=status.HTTP_200_OK)
async def remove_member(
    member_id: uuid.UUID,
    doctor: Doctor = Depends(get_current_doctor),
    db: AsyncSession = Depends(get_db),
):
    """Remove a member from the organization.  OWNER or ADMIN only."""
    org = await _get_doctor_org(db, doctor)
    if not org:
        raise HTTPException(status_code=404, detail="You do not belong to an organization.")

    my_membership = await _get_membership(db, org.id, doctor.id)
    if not my_membership or my_membership.role not in (OrgRole.OWNER, OrgRole.ADMIN):
        raise HTTPException(status_code=403, detail="Only owner or admin can remove members.")

    # Find the target member — scoped to this org
    result = await db.execute(
        select(OrganizationMember).where(
            and_(
                OrganizationMember.id == member_id,
                OrganizationMember.organization_id == org.id,
            )
        )
    )
    target = result.scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="Member not found in your organization.")

    # Cannot remove the owner
    if target.role == OrgRole.OWNER:
        raise HTTPException(status_code=400, detail="Cannot remove the organization owner.")

    # Admin cannot remove other admins
    if my_membership.role == OrgRole.ADMIN and target.role == OrgRole.ADMIN:
        raise HTTPException(status_code=403, detail="Admins cannot remove other admins.")

    # Unlink the doctor from the org if they had one
    if target.doctor_id:
        doc_result = await db.execute(
            select(Doctor).where(Doctor.id == target.doctor_id)
        )
        linked_doc = doc_result.scalar_one_or_none()
        if linked_doc and linked_doc.organization_id == org.id:
            linked_doc.organization_id = None

    await db.delete(target)
    await db.commit()

    return {"detail": "Member removed."}
