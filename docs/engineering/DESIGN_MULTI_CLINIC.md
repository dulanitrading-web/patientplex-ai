# Multi-Clinic Foundation — Design Note

**Status:** Approved for implementation  
**Author:** Engineering  
**Date:** 2026-12-06

---

## 1. Problem

PatientPlex AI is currently single-clinic: every resource is scoped by `doctor_id`
(UUID FK to the `doctors` table). A doctor signs up, gets a `doctor_id`, and all
their data — patients, appointments, campaigns, staff — hangs off that ID.

This works well for solo clinics, but growing clinic chains need:

- A single billing entity across multiple clinics (branches).
- Shared team members who work across branches.
- An owner who sees aggregate analytics and manages billing centrally.
- Role-based access so a receptionist can book appointments but not change ad budgets.

## 2. Organizations Model

### New table: `organizations`

| Column            | Type         | Notes                              |
|-------------------|--------------|------------------------------------|
| id                | UUID PK      | gen_random_uuid()                  |
| name              | VARCHAR(255) | Display name ("Smile Dental Group")|
| slug              | VARCHAR(100) | Unique, URL-safe identifier        |
| owner_doctor_id   | UUID FK      | References doctors(id) — creator   |
| plan_name         | VARCHAR(50)  | 'free', 'pro', 'enterprise'       |
| created_at        | TIMESTAMPTZ  |                                    |
| updated_at        | TIMESTAMPTZ  |                                    |

An organization groups one or more clinics (doctors). It is the future billing
entity — subscriptions and invoices will attach here instead of per-doctor.

### Modified table: `doctors`

Add one nullable column:

```sql
ALTER TABLE doctors ADD COLUMN IF NOT EXISTS organization_id UUID REFERENCES organizations(id)
```

**Backwards compatible:** existing doctors with `organization_id = NULL` continue
to work exactly as today. The column is nullable and optional.

### New table: `organization_members`

| Column           | Type           | Notes                                        |
|------------------|----------------|----------------------------------------------|
| id               | UUID PK        | gen_random_uuid()                            |
| organization_id  | UUID FK        | References organizations(id), NOT NULL       |
| doctor_id        | UUID FK (null) | References doctors(id) — set when accepted   |
| user_email       | VARCHAR(255)   | The invited email address                    |
| role             | org_role_enum  | OWNER / ADMIN / DOCTOR / RECEPTIONIST / MARKETING |
| invited_at       | TIMESTAMPTZ    | When the invite was sent                     |
| accepted_at      | TIMESTAMPTZ    | NULL until accepted                          |
| created_at       | TIMESTAMPTZ    |                                              |

This is a join table between organizations and their members. A member can be
linked to a `doctor_id` (a clinic account) or be an email-only invite that
hasn't been accepted yet.

## 3. Roles

| Role            | Scope        | Permissions                                                   |
|-----------------|-------------|---------------------------------------------------------------|
| OWNER           | Organization | Full access. Create/delete clinics, manage billing, invite anyone, change roles, view all data. |
| ADMIN           | Organization | Same as owner except cannot delete the organization or transfer ownership. |
| DOCTOR          | Clinic       | Manage their own clinic's patients, appointments, campaigns, staff. Cannot manage billing or other clinics. |
| RECEPTIONIST    | Clinic       | View appointments, book/cancel appointments, view patient list. Cannot manage campaigns, billing, or staff. |
| MARKETING       | Organization | View and manage campaigns, analytics, landing pages across all clinics in the org. Cannot manage patients, appointments, or billing. |

### Role hierarchy

```
OWNER > ADMIN > DOCTOR > RECEPTIONIST
                       > MARKETING
```

Owner and Admin are organization-wide. Doctor, Receptionist, and Marketing are
scoped to the clinics they're assigned to (via doctor_id on the member row).

## 4. Migration Path

### Phase 1 (this PR) — Foundation

1. Add `organizations`, `organization_members` tables and `org_role_enum`.
2. Add nullable `organization_id` to `doctors`.
3. New `/organizations` router with CRUD + invite endpoints.
4. Frontend: organization settings page behind sidebar link.
5. **Nothing changes for existing code.** All 34 routers keep their `doctor_id`
   scoping. A doctor without an organization sees no difference.

### Phase 2 (future) — Org-wide views

1. Analytics aggregation across clinics in an org.
2. Billing attached to organization instead of doctor.
3. Marketing team member can manage campaigns for any clinic in the org.

### Phase 3 (future) — Staff logins

1. `organization_members` get their own credentials (or link to a `users` table).
2. JWT tokens carry `org_id` + `role` claims.
3. Middleware checks role before allowing access to specific endpoints.

## 5. Access Control Design

### Current state

```
Request -> JWT (doctor_id) -> get_current_doctor() -> doctor_id scoping
```

Every endpoint calls `get_current_doctor()` which extracts doctor_id from the
JWT. All queries filter by `WHERE doctor_id = :doctor_id`.

### After this PR

```
Request -> JWT (doctor_id) -> get_current_doctor() -> doctor_id scoping  (unchanged)
                                                   -> organization_id from doctor.organization_id  (new, optional)
```

Organization endpoints verify the requesting doctor belongs to the org via
`organization_members` table lookup. The `get_current_doctor()` dependency does
NOT change — existing endpoints are unaffected.

### Future state

```
Request -> JWT (user_id, org_id, role) -> role-based middleware -> scoped queries
```

## 6. What Changes for Existing Code

**Nothing breaks.**

- `get_current_doctor()` is unchanged.
- All 34 existing routers continue to scope by `doctor_id`.
- The `organizations` and `organization_members` tables are purely additive.
- The `doctors.organization_id` column is nullable — existing rows get NULL.
- No existing schema is modified (only new columns added).

## 7. Tenant Isolation

Organization endpoints enforce isolation:

1. **Create:** Any doctor can create an organization (becomes OWNER).
2. **Read:** Only members of an org can read its data.
3. **Invite:** Only OWNER/ADMIN can invite new members.
4. **Role change:** Only OWNER can change roles.
5. **Remove member:** OWNER can remove anyone; ADMIN can remove non-owners.

Doctor A from org X cannot see org Y's members or data. This is enforced by
filtering on `organization_members.organization_id` and checking membership.

## 8. API Endpoints

```
POST   /api/v1/organizations              — Create organization
GET    /api/v1/organizations/mine          — Get my organization
POST   /api/v1/organizations/invite        — Invite member
GET    /api/v1/organizations/members       — List members
PUT    /api/v1/organizations/members/{id}/role — Change member role
DELETE /api/v1/organizations/members/{id}  — Remove member
```

All endpoints require authentication (Bearer token). Organization-specific
endpoints verify the requesting doctor is a member of that organization.
