"use client";

import { useState, useEffect, useCallback } from "react";
import {
  Building2, Plus, Users, Loader2, Mail, Shield, Trash2,
  ArrowLeft, UserPlus, Crown, AlertCircle,
} from "lucide-react";
import Link from "next/link";
import {
  getMyOrganization, createOrganization, getOrgMembers,
  inviteOrgMember, updateMemberRole, removeMember, ApiError,
} from "@/lib/api";

const ORG_ROLES = ["OWNER", "ADMIN", "DOCTOR", "RECEPTIONIST", "MARKETING"] as const;

const ROLE_LABELS: Record<string, string> = {
  OWNER: "Owner",
  ADMIN: "Admin",
  DOCTOR: "Doctor",
  RECEPTIONIST: "Receptionist",
  MARKETING: "Marketing",
};

const ROLE_COLORS: Record<string, string> = {
  OWNER: "bg-amber-100 text-amber-800",
  ADMIN: "bg-purple-100 text-purple-800",
  DOCTOR: "bg-emerald-100 text-emerald-800",
  RECEPTIONIST: "bg-blue-100 text-blue-800",
  MARKETING: "bg-pink-100 text-pink-800",
};

interface OrgData {
  id: string;
  name: string;
  slug: string;
  owner_doctor_id: string;
  plan_name: string;
  created_at: string;
}

interface MemberData {
  id: string;
  organization_id: string;
  doctor_id: string | null;
  user_email: string;
  role: string;
  invited_at: string;
  accepted_at: string | null;
}

export default function OrganizationPage() {
  const [org, setOrg] = useState<OrgData | null>(null);
  const [members, setMembers] = useState<MemberData[]>([]);
  const [loading, setLoading] = useState(true);
  const [hasOrg, setHasOrg] = useState<boolean | null>(null);

  // Create form
  const [orgName, setOrgName] = useState("");
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState("");

  // Invite form
  const [inviteEmail, setInviteEmail] = useState("");
  const [inviteRole, setInviteRole] = useState("DOCTOR");
  const [inviting, setInviting] = useState(false);
  const [inviteError, setInviteError] = useState("");
  const [inviteSuccess, setInviteSuccess] = useState("");

  const loadOrg = useCallback(async () => {
    try {
      const data = await getMyOrganization();
      setOrg(data);
      setHasOrg(true);
      const membersData = await getOrgMembers();
      setMembers(membersData);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setHasOrg(false);
      }
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadOrg();
  }, [loadOrg]);

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setCreating(true);
    setCreateError("");
    try {
      await createOrganization({ name: orgName });
      await loadOrg();
    } catch (err) {
      setCreateError(err instanceof ApiError ? err.message : "Failed to create organization");
    } finally {
      setCreating(false);
    }
  };

  const handleInvite = async (e: React.FormEvent) => {
    e.preventDefault();
    setInviting(true);
    setInviteError("");
    setInviteSuccess("");
    try {
      await inviteOrgMember({ email: inviteEmail, role: inviteRole });
      setInviteSuccess(`Invited ${inviteEmail} as ${ROLE_LABELS[inviteRole]}`);
      setInviteEmail("");
      const membersData = await getOrgMembers();
      setMembers(membersData);
    } catch (err) {
      setInviteError(err instanceof ApiError ? err.message : "Failed to invite member");
    } finally {
      setInviting(false);
    }
  };

  const handleRemove = async (memberId: string, email: string) => {
    if (!confirm(`Remove ${email} from the organization?`)) return;
    try {
      await removeMember(memberId);
      setMembers((prev) => prev.filter((m) => m.id !== memberId));
    } catch (err) {
      alert(err instanceof ApiError ? err.message : "Failed to remove member");
    }
  };

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <Loader2 className="w-8 h-8 animate-spin text-emerald-500" />
      </div>
    );
  }

  // No organization — show creation prompt
  if (hasOrg === false) {
    return (
      <div className="max-w-lg mx-auto mt-12">
        <div className="bg-white rounded-xl border border-slate-200 p-8 text-center">
          <Building2 className="w-12 h-12 text-emerald-500 mx-auto mb-4" />
          <h2 className="text-xl font-semibold text-slate-900 mb-2">
            Create Your Organization
          </h2>
          <p className="text-slate-500 text-sm mb-6">
            Create your organization to manage multiple clinics and team members
            under a single account. Existing clinic data stays exactly as it is.
          </p>

          <form onSubmit={handleCreate} className="space-y-4 text-left">
            <div>
              <label htmlFor="org-name" className="block text-sm font-medium text-slate-700 mb-1">
                Organization Name
              </label>
              <input
                id="org-name"
                type="text"
                value={orgName}
                onChange={(e) => setOrgName(e.target.value)}
                placeholder="e.g. Smile Dental Group"
                className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm focus:ring-2 focus:ring-emerald-500 focus:border-emerald-500 outline-none"
                required
                minLength={2}
              />
            </div>

            {createError && (
              <div className="flex items-center gap-2 text-red-600 text-sm">
                <AlertCircle className="w-4 h-4 shrink-0" />
                {createError}
              </div>
            )}

            <button
              type="submit"
              disabled={creating || !orgName.trim()}
              className="w-full flex items-center justify-center gap-2 px-4 py-2.5 bg-emerald-600 text-white rounded-lg text-sm font-medium hover:bg-emerald-700 disabled:opacity-50 transition-colors"
            >
              {creating ? <Loader2 className="w-4 h-4 animate-spin" /> : <Plus className="w-4 h-4" />}
              Create Organization
            </button>
          </form>
        </div>
      </div>
    );
  }

  // Has organization — show dashboard
  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center gap-3">
        <Link href="/dashboard" className="text-slate-400 hover:text-slate-600">
          <ArrowLeft className="w-5 h-5" />
        </Link>
        <div>
          <h1 className="text-2xl font-bold text-slate-900">{org?.name}</h1>
          <p className="text-sm text-slate-500">
            Organization &middot; {org?.slug} &middot; {org?.plan_name} plan
          </p>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Members list */}
        <div className="lg:col-span-2 bg-white rounded-xl border border-slate-200">
          <div className="px-5 py-4 border-b border-slate-200 flex items-center justify-between">
            <div className="flex items-center gap-2">
              <Users className="w-5 h-5 text-slate-400" />
              <h2 className="font-semibold text-slate-900">Team Members</h2>
              <span className="text-xs bg-slate-100 text-slate-600 px-2 py-0.5 rounded-full">
                {members.length}
              </span>
            </div>
          </div>

          <div className="divide-y divide-slate-100">
            {members.map((member) => (
              <div key={member.id} className="px-5 py-3 flex items-center gap-3">
                <div className="w-9 h-9 rounded-full bg-slate-100 flex items-center justify-center shrink-0">
                  {member.role === "OWNER" ? (
                    <Crown className="w-4 h-4 text-amber-600" />
                  ) : (
                    <Mail className="w-4 h-4 text-slate-400" />
                  )}
                </div>
                <div className="flex-1 min-w-0">
                  <div className="text-sm font-medium text-slate-900 truncate">
                    {member.user_email}
                  </div>
                  <div className="text-xs text-slate-400">
                    {member.accepted_at ? "Active" : "Pending invite"}
                    {member.doctor_id ? " · Linked" : ""}
                  </div>
                </div>
                <span className={`text-xs px-2 py-0.5 rounded-full font-medium ${ROLE_COLORS[member.role] || "bg-slate-100 text-slate-600"}`}>
                  {ROLE_LABELS[member.role] || member.role}
                </span>
                {member.role !== "OWNER" && (
                  <button
                    onClick={() => handleRemove(member.id, member.user_email)}
                    className="text-slate-300 hover:text-red-500 transition-colors"
                    title="Remove member"
                  >
                    <Trash2 className="w-4 h-4" />
                  </button>
                )}
              </div>
            ))}

            {members.length === 0 && (
              <div className="px-5 py-8 text-center text-sm text-slate-400">
                No team members yet. Invite your first member below.
              </div>
            )}
          </div>
        </div>

        {/* Invite panel */}
        <div className="bg-white rounded-xl border border-slate-200 h-fit">
          <div className="px-5 py-4 border-b border-slate-200">
            <div className="flex items-center gap-2">
              <UserPlus className="w-5 h-5 text-slate-400" />
              <h2 className="font-semibold text-slate-900">Invite Member</h2>
            </div>
          </div>

          <form onSubmit={handleInvite} className="p-5 space-y-4">
            <div>
              <label htmlFor="invite-email" className="block text-sm font-medium text-slate-700 mb-1">
                Email Address
              </label>
              <input
                id="invite-email"
                type="email"
                value={inviteEmail}
                onChange={(e) => setInviteEmail(e.target.value)}
                placeholder="colleague@clinic.com"
                className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm focus:ring-2 focus:ring-emerald-500 focus:border-emerald-500 outline-none"
                required
              />
            </div>

            <div>
              <label htmlFor="invite-role" className="block text-sm font-medium text-slate-700 mb-1">
                Role
              </label>
              <select
                id="invite-role"
                value={inviteRole}
                onChange={(e) => setInviteRole(e.target.value)}
                className="w-full px-3 py-2 border border-slate-300 rounded-lg text-sm focus:ring-2 focus:ring-emerald-500 focus:border-emerald-500 outline-none bg-white"
              >
                {ORG_ROLES.filter((r) => r !== "OWNER").map((role) => (
                  <option key={role} value={role}>{ROLE_LABELS[role]}</option>
                ))}
              </select>
            </div>

            {inviteError && (
              <div className="flex items-center gap-2 text-red-600 text-sm">
                <AlertCircle className="w-4 h-4 shrink-0" />
                {inviteError}
              </div>
            )}
            {inviteSuccess && (
              <div className="flex items-center gap-2 text-emerald-600 text-sm">
                <Shield className="w-4 h-4 shrink-0" />
                {inviteSuccess}
              </div>
            )}

            <button
              type="submit"
              disabled={inviting || !inviteEmail.trim()}
              className="w-full flex items-center justify-center gap-2 px-4 py-2.5 bg-emerald-600 text-white rounded-lg text-sm font-medium hover:bg-emerald-700 disabled:opacity-50 transition-colors"
            >
              {inviting ? <Loader2 className="w-4 h-4 animate-spin" /> : <UserPlus className="w-4 h-4" />}
              Send Invite
            </button>
          </form>

          {/* Role descriptions */}
          <div className="px-5 pb-5">
            <h3 className="text-xs font-semibold text-slate-400 uppercase tracking-wider mb-2">Role Permissions</h3>
            <dl className="space-y-1.5 text-xs text-slate-500">
              <div><dt className="font-medium text-slate-700 inline">Admin:</dt> <dd className="inline">Full access except delete org</dd></div>
              <div><dt className="font-medium text-slate-700 inline">Doctor:</dt> <dd className="inline">Manage own clinic data</dd></div>
              <div><dt className="font-medium text-slate-700 inline">Receptionist:</dt> <dd className="inline">Appointments and patients only</dd></div>
              <div><dt className="font-medium text-slate-700 inline">Marketing:</dt> <dd className="inline">Campaigns and analytics only</dd></div>
            </dl>
          </div>
        </div>
      </div>
    </div>
  );
}
