"use client";

import { useState, useEffect } from "react";
import {
  Loader2,
  User,
  Building2,
  Link2,
  CreditCard,
  AlertTriangle,
  Calendar,
  MessageCircle,
  BarChart3,
  CheckCircle2,
  XCircle,
  Clock,
  Pencil,
  Save,
  Info,
  Camera,
} from "lucide-react";
import {
  getMe,
  getSubscription,
  getIntegrationStatus,
  getGoogleCalendarUrl,
  connectGoogleAds,
  disconnectGoogleAds,
  connectMetaAds,
  disconnectMetaAds,
  verifyWhatsApp,
  sendWhatsAppTest,
  checkAdPlatform,
  syncAdPlatform,
  provisionExotelNumber,
  updateProfile,
  deleteAccount,
} from "@/lib/api";

interface DoctorProfile {
  id: string;
  full_name: string;
  email: string;
  phone: string;
  clinic_name: string | null;
  specialty: string | null;
  services: string[] | null;
  clinic_address: string | null;
  city: string | null;
  state: string | null;
  pincode: string | null;
  monthly_budget: number;
  currency: string;
  google_calendar_connected: boolean;
  whatsapp_number: string | null;
  whatsapp_verified: boolean;
  clinic_logo: string | null;
  onboarding_completed: boolean;
  created_at: string;
}

interface SubscriptionData {
  id: string;
  plan: string;
  status: string;
  price_inr: number;
  trial_ends_at: string | null;
  current_period_end: string | null;
  conversations_used: number;
  conversations_limit: number;
  campaigns_used: number;
  campaigns_limit: number;
}

interface IntegrationInfo {
  status: string;
  detail: string;
  has_campaigns?: boolean;
  credentials_configured?: boolean;
  number?: string;
  verified?: boolean;
  delivery_problems_7d?: number;
  credential_env_var?: string;
  credential_kind?: string;
  eligibility_note?: string;
  docs_url?: string;
  // Ad platforms (google_ads / meta_ads)
  needs_reconnect?: boolean;
  doctor_connected?: boolean;
  last_successful_sync?: string | null;
  last_error_category?: string | null;
  currency?: string | null;
  timezone?: string | null;
}

// Messages for ?google_ads=error&reason=… / ?meta_ads=error&reason=… after OAuth.
const OAUTH_ERROR_REASONS: Record<string, string> = {
  token_exchange: "the provider did not issue a token",
  no_refresh_token: "Google did not return offline access; try again and approve all requested access",
  no_accounts: "this login has no ad accounts",
  account_not_accessible: "this login cannot access the clinic’s previously selected ad account",
  upstream: "the provider did not respond; try again later",
};

export default function SettingsPage() {
  const [doctor, setDoctor] = useState<DoctorProfile | null>(null);
  const [subscription, setSubscription] = useState<SubscriptionData | null>(null);
  const [integrations, setIntegrations] = useState<Record<string, IntegrationInfo> | null>(null);
  const [loading, setLoading] = useState(true);
  const [adBusy, setAdBusy] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<{ text: string; type: "success" | "error" | "info" } | null>(null);
  const [waCheck, setWaCheck] = useState<WhatsAppCheck | null>(null);
  const [waChecking, setWaChecking] = useState(false);
  const [waTesting, setWaTesting] = useState(false);
  const [waTestResult, setWaTestResult] = useState<{ success: boolean; message?: string; error?: string } | null>(null);
  const [provisioningExotel, setProvisioningExotel] = useState(false);
  const [editingProfile, setEditingProfile] = useState(false);
  const [savingProfile, setSavingProfile] = useState(false);
  const [profileForm, setProfileForm] = useState({
    full_name: "",
    phone: "",
    clinic_name: "",
    city: "",
    state: "",
    pincode: "",
    whatsapp_number: "",
  });

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    for (const [key, label] of [["google_ads", "Google Ads"], ["meta_ads", "Meta Ads"]] as const) {
      const result = params.get(key);
      const reason = OAUTH_ERROR_REASONS[params.get("reason") || ""];
      if (result === "connected") {
        setStatusMessage({ text: `${label} authorization completed. Import campaigns to load data.`, type: "success" });
      } else if (result === "error") {
        setStatusMessage({
          text: `${label} authorization did not complete${reason ? `: ${reason}` : ""}. Use a login with access to the clinic’s existing ad account.`,
          type: "error",
        });
      }
    }

    async function load() {
      try {
        const [profile, subRes, intRes] = await Promise.allSettled([
          getMe(),
          getSubscription(),
          getIntegrationStatus(),
        ]);
        if (profile.status === "fulfilled") setDoctor(profile.value);
        if (subRes.status === "fulfilled") setSubscription(subRes.value.subscription);
        if (intRes.status === "fulfilled") setIntegrations(intRes.value);
      } catch {
        /* use defaults */
      } finally {
        setLoading(false);
      }
    }
    load();
  }, []);

  async function startAdAuthorization(platform: "google-ads" | "meta-ads") {
    const label = platform === "google-ads" ? "Google Ads" : "Meta Ads";
    try {
      const { auth_url } = await (platform === "google-ads" ? connectGoogleAds() : connectMetaAds());
      if (!auth_url) throw new Error(`${label} authorization link is unavailable`);
      window.location.assign(auth_url);
    } catch (error) {
      setStatusMessage({
        text: error instanceof Error ? error.message : `Could not start ${label} authorization`,
        type: "error",
      });
    }
  }

  async function disconnectAdPlatform(platform: "google-ads" | "meta-ads") {
    const label = platform === "google-ads" ? "Google Ads" : "Meta Ads";
    if (!confirm(`Disconnect ${label}? Imported campaigns are kept.`)) return;
    try {
      await (platform === "google-ads" ? disconnectGoogleAds() : disconnectMetaAds());
      setStatusMessage({ text: `${label} disconnected.`, type: "success" });
      await refreshIntegrationStatus();
    } catch (error) {
      setStatusMessage({
        text: error instanceof Error ? error.message : `Could not disconnect ${label}`,
        type: "error",
      });
    }
  }

  async function runAdAction(platform: "google-ads" | "meta-ads", action: "check" | "import-campaigns" | "resync-all") {
    const label = platform === "google-ads" ? "Google Ads" : "Meta Ads";
    setAdBusy(`${platform}:${action}`);
    try {
      if (action === "check") {
        const result = await checkAdPlatform(platform);
        setStatusMessage(
          result.ok
            ? { text: `${label} responded: ${result.detail}`, type: "success" }
            : { text: `${label} check failed: ${result.message || result.detail}${result.action ? ` ${result.action}` : ""}`, type: "error" },
        );
      } else {
        const result = await syncAdPlatform(platform, action);
        setStatusMessage({ text: result.message || `${label} sync succeeded`, type: "success" });
      }
    } catch (err: unknown) {
      // A failed sync is an error, never "0 campaigns".
      setStatusMessage({ text: err instanceof Error ? err.message : `${label} request failed`, type: "error" });
    } finally {
      setAdBusy(null);
      await refreshIntegrationStatus();
    }
  }

  async function refreshIntegrationStatus() {
    try {
      setIntegrations(await getIntegrationStatus());
    } catch {
      setStatusMessage((message) => ({
        text: `${message?.text ?? "Action completed."} Refresh Settings to check the current connection status.`,
        type: "info",
      }));
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-20">
        <Loader2 className="w-8 h-8 animate-spin text-emerald-500" />
      </div>
    );
  }

  return (
    <div className="space-y-6 max-w-3xl">
      <div>
        <h1 className="text-2xl font-bold text-slate-900">Settings</h1>
        <p className="text-slate-600 text-sm mt-1">Manage your clinic profile, integrations, and subscription.</p>
      </div>

      {/* Profile Section */}
      <div className="bg-white rounded-xl border border-slate-200 p-5">
        <div className="flex items-center justify-between">
          <SectionHeader icon={<User className="w-5 h-5 text-emerald-600" />} title="Profile" />
          {!editingProfile ? (
            <button
              onClick={() => {
                setProfileForm({
                  full_name: doctor?.full_name || "",
                  phone: doctor?.phone || "",
                  clinic_name: doctor?.clinic_name || "",
                  city: doctor?.city || "",
                  state: doctor?.state || "",
                  pincode: doctor?.pincode || "",
                  whatsapp_number: doctor?.whatsapp_number || "",
                });
                setEditingProfile(true);
              }}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-slate-600 hover:text-emerald-600 hover:bg-emerald-50 rounded-lg transition-colors"
            >
              <Pencil className="w-3.5 h-3.5" /> Edit Profile
            </button>
          ) : (
            <div className="flex items-center gap-2">
              <button
                onClick={() => setEditingProfile(false)}
                className="px-3 py-1.5 text-xs font-medium text-slate-500 hover:bg-slate-100 rounded-lg transition-colors"
              >
                Cancel
              </button>
              <button
                disabled={savingProfile}
                onClick={async () => {
                  setSavingProfile(true);
                  try {
                    const updated = await updateProfile({
                      ...profileForm,
                      whatsapp_number: profileForm.whatsapp_number.trim() || undefined,
                    });
                    setDoctor(updated);
                    setEditingProfile(false);
                    setWaCheck(null);
                    await refreshIntegrationStatus();
                    setStatusMessage({ text: "Profile updated successfully!", type: "success" });
                  } catch (err: unknown) {
                    const msg = err instanceof Error ? err.message : "Failed to update profile";
                    setStatusMessage({ text: msg, type: "error" });
                  } finally {
                    setSavingProfile(false);
                  }
                }}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium bg-emerald-500 text-white hover:bg-emerald-600 rounded-lg transition-colors disabled:opacity-50"
              >
                {savingProfile ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
                Save Changes
              </button>
            </div>
          )}
        </div>
        {editingProfile ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 mt-4">
            <EditField label="Full Name" value={profileForm.full_name} onChange={(v) => setProfileForm({ ...profileForm, full_name: v })} />
            <InfoField label="Email" value={doctor?.email} />
            <EditField label="Phone" value={profileForm.phone} onChange={(v) => setProfileForm({ ...profileForm, phone: v })} placeholder="10-digit mobile number" />
            <InfoField label="Member Since" value={doctor?.created_at ? new Date(doctor.created_at).toLocaleDateString("en-IN", { year: "numeric", month: "long", day: "numeric" }) : undefined} />
            <EditField label="Clinic Name" value={profileForm.clinic_name} onChange={(v) => setProfileForm({ ...profileForm, clinic_name: v })} />
            <EditField label="City" value={profileForm.city} onChange={(v) => setProfileForm({ ...profileForm, city: v })} />
            <EditField label="State" value={profileForm.state} onChange={(v) => setProfileForm({ ...profileForm, state: v })} />
            <EditField label="Pincode" value={profileForm.pincode} onChange={(v) => setProfileForm({ ...profileForm, pincode: v })} />
            <EditField label="Clinic WhatsApp Business Number" value={profileForm.whatsapp_number} onChange={(v) => setProfileForm({ ...profileForm, whatsapp_number: v })} placeholder="With country code, e.g. +91 98765 43210" />
          </div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 mt-4">
            <InfoField label="Full Name" value={doctor?.full_name} />
            <InfoField label="Email" value={doctor?.email} />
            <InfoField label="Phone" value={doctor?.phone} />
            <InfoField label="Member Since" value={doctor?.created_at ? new Date(doctor.created_at).toLocaleDateString("en-IN", { year: "numeric", month: "long", day: "numeric" }) : undefined} />
          </div>
        )}
      </div>

      {/* Clinic Details */}
      <div className="bg-white rounded-xl border border-slate-200 p-5">
        <SectionHeader icon={<Building2 className="w-5 h-5 text-cyan-600" />} title="Clinic Details" />
        {/* Logo Upload */}
        <div className="flex items-center gap-4 mt-4 mb-4 pb-4 border-b border-slate-100">
          <div className="w-16 h-16 rounded-xl bg-slate-100 border-2 border-dashed border-slate-300 flex items-center justify-center overflow-hidden shrink-0">
            {doctor?.clinic_logo ? (
              <img src={doctor.clinic_logo} alt="Clinic logo" className="w-full h-full object-cover rounded-xl" />
            ) : (
              <span className="text-xl font-bold text-slate-400">
                {(doctor?.clinic_name || "C").charAt(0).toUpperCase()}
              </span>
            )}
          </div>
          <div className="flex-1 min-w-0">
            <p className="text-sm font-medium text-slate-900">Clinic Logo</p>
            <p className="text-xs text-slate-500 mb-2">Upload your clinic logo (max 200KB, PNG/JPG)</p>
            <label className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-medium bg-emerald-50 text-emerald-700 hover:bg-emerald-100 cursor-pointer transition-colors">
              <Camera className="w-3.5 h-3.5" />
              {doctor?.clinic_logo ? "Change Logo" : "Upload Logo"}
              <input
                type="file"
                accept="image/png,image/jpeg,image/webp"
                className="hidden"
                onChange={async (e) => {
                  const file = e.target.files?.[0];
                  if (!file) return;
                  if (file.size > 200 * 1024) {
                    setStatusMessage({ text: "Logo must be under 200KB", type: "error" });
                    return;
                  }
                  const reader = new FileReader();
                  reader.onload = async () => {
                    const base64 = reader.result as string;
                    try {
                      await updateProfile({ clinic_logo: base64 });
                      setStatusMessage({ text: "Logo uploaded!", type: "success" });
                      setTimeout(() => window.location.reload(), 1000);
                    } catch {
                      setStatusMessage({ text: "Failed to upload logo", type: "error" });
                    }
                  };
                  reader.readAsDataURL(file);
                }}
              />
            </label>
          </div>
        </div>
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <InfoField label="Clinic Name" value={doctor?.clinic_name} />
          <InfoField label="Specialty" value={doctor?.specialty ? formatSpecialty(doctor.specialty) : undefined} />
          <InfoField label="City" value={doctor?.city} />
          <InfoField label="State" value={doctor?.state} />
          <InfoField label="Address" value={doctor?.clinic_address} className="sm:col-span-2" />
        </div>
        {doctor?.services && doctor.services.length > 0 && (
          <div className="mt-4">
            <label className="block text-sm font-medium text-slate-600 mb-2">Services</label>
            <div className="flex flex-wrap gap-2">
              {doctor.services.map((s) => (
                <span key={s} className="inline-flex items-center px-2.5 py-1 rounded-full text-xs font-medium bg-emerald-50 text-emerald-600">
                  {s}
                </span>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Google OAuth Verification Warning */}
      <div className="bg-amber-50 border border-amber-200 rounded-xl p-4 flex items-start gap-3">
        <AlertTriangle className="w-5 h-5 text-amber-500 mt-0.5 flex-shrink-0" />
        <div>
          <p className="text-sm font-medium text-amber-800">Google OAuth in Testing Mode</p>
          <p className="text-xs text-amber-700 mt-1">
            Google Ads and Calendar connections work for 1 test user only until Google verification is complete.
            New clinic owners will see &quot;Google hasn&apos;t verified this app&quot; — click Advanced → Go to PatientPlex → Allow.
          </p>
          <p className="text-xs text-amber-600 mt-1">
            <strong>To fix:</strong> Google Cloud Console → APIs → OAuth consent screen → Publish to Production → Submit for verification.
          </p>
        </div>
      </div>

      {/* Integration Status */}
      <div className="bg-white rounded-xl border border-slate-200 p-5">
        <SectionHeader icon={<Link2 className="w-5 h-5 text-violet-600" />} title="Integration Status" />

        {statusMessage && (
          <div role={statusMessage.type === "error" ? "alert" : "status"} className={`mt-3 p-3 rounded-lg text-sm ${statusMessage.type === "success" ? "bg-green-50 text-green-800 border border-green-200" : statusMessage.type === "info" ? "bg-blue-50 text-blue-800 border border-blue-200" : "bg-red-50 text-red-800 border border-red-200"}`}>
            {typeof statusMessage.text === "string" ? statusMessage.text : JSON.stringify(statusMessage.text)}
            <button onClick={() => setStatusMessage(null)} className="ml-2 text-xs underline">Dismiss</button>
          </div>
        )}

        <div className="space-y-3 mt-4">
          <IntegrationRow
            icon={<Calendar className="w-4 h-4" />}
            name="Google Calendar"
            status={mapIntegrationStatus(integrations?.google_calendar?.status)}
            detail={integrations?.google_calendar?.detail || "Connect to sync appointments"}
            onConnect={async () => {
              try {
                const data = await getGoogleCalendarUrl();
                if (data.auth_url) window.location.href = data.auth_url;
                else alert("Google Calendar OAuth not configured on server. Please ensure GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are set in the backend environment.");
              } catch (err: unknown) {
                const msg = err instanceof Error ? err.message : "Could not start Google Calendar connection";
                alert(msg);
              }
            }}
          />
          {mapIntegrationStatus(integrations?.google_calendar?.status) !== "connected" && (
            <div className="flex items-start gap-2 ml-7 -mt-1 mb-2">
              <Info className="w-3 h-3 text-slate-400 flex-shrink-0 mt-0.5" />
              <p className="text-xs text-slate-400 italic">
                After clicking Connect, if you see {"“"}Google hasn{"'"}t verified this app{"”"}, click <strong>Advanced</strong> {"→"} <strong>Go to PatientPlex</strong> {"→"} <strong>Allow</strong>
              </p>
            </div>
          )}
          <IntegrationRow
            icon={<MessageCircle className="w-4 h-4" />}
            name="WhatsApp"
            status={mapIntegrationStatus(integrations?.whatsapp?.status)}
            detail={integrations?.whatsapp?.detail || "No number configured"}
            onConnect={async () => {
              setWaChecking(true);
              try {
                const result = await verifyWhatsApp();
                if (typeof result?.detail === "string" && !result.status) {
                  setWaCheck(null);
                  setStatusMessage({ text: result.detail, type: "error" });
                } else {
                  setWaCheck(result as WhatsAppCheck);
                }
              } catch (err: unknown) {
                setWaCheck(null);
                const msg = err instanceof Error ? err.message : "WhatsApp check failed";
                setStatusMessage({ text: msg, type: "error" });
              } finally {
                setWaChecking(false);
                await refreshIntegrationStatus();
              }
            }}
            connectLabel={waChecking ? "Checking…" : "Check connection"}
          />
          {waCheck && <WhatsAppCheckPanel check={waCheck} />}
          {mapIntegrationStatus(integrations?.whatsapp?.status) === "connected" && (
            <div className="flex items-start gap-2 ml-7 -mt-1 mb-2">
              <button
                className="text-xs px-3 py-1 rounded bg-green-600 text-white hover:bg-green-700 disabled:opacity-50"
                disabled={waTesting}
                onClick={async () => {
                  setWaTesting(true);
                  setWaTestResult(null);
                  try {
                    const result = await sendWhatsAppTest();
                    setWaTestResult(result);
                  } catch (err: unknown) {
                    setWaTestResult({ success: false, error: err instanceof Error ? err.message : "Test failed" });
                  } finally {
                    setWaTesting(false);
                  }
                }}
              >
                {waTesting ? "Sending…" : "Send Test Message"}
              </button>
              {waTestResult && (
                <span className={`text-xs mt-0.5 ${waTestResult.success ? "text-green-600" : "text-red-500"}`}>
                  {waTestResult.success ? waTestResult.message : waTestResult.error}
                </span>
              )}
            </div>
          )}
          {Number(integrations?.whatsapp?.delivery_problems_7d || 0) > 0 && (
            <div className="flex items-start gap-2 ml-7 -mt-1 mb-2">
              <AlertTriangle className="w-3 h-3 text-amber-500 flex-shrink-0 mt-0.5" />
              <p className="text-xs text-amber-700">
                {integrations?.whatsapp?.delivery_problems_7d} patient message(s) failed or were not accepted in the last 7 days.{" "}
                <a href="/dashboard/conversations#delivery-problems" className="underline">Review and follow up</a>
              </p>
            </div>
          )}
          {(["google-ads", "meta-ads"] as const).map((platform) => {
            const info = integrations?.[platform === "google-ads" ? "google_ads" : "meta_ads"];
            const label = platform === "google-ads" ? "Google Ads" : "Meta Ads";
            const status = mapIntegrationStatus(info?.status);
            const hasCredentials = Boolean(info?.doctor_connected);
            const canSync = hasCredentials && status !== "disabled";
            const busy = adBusy?.startsWith(`${platform}:`) ?? false;
            const syncedAt = info?.last_successful_sync
              ? `Last successful sync ${new Date(info.last_successful_sync).toLocaleString("en-IN")}`
              : hasCredentials ? "Never synced" : null;
            const account = [info?.currency, info?.timezone].filter(Boolean).join(" · ");
            return (
              <IntegrationRow
                key={platform}
                icon={<BarChart3 className="w-4 h-4" />}
                name={label}
                status={status}
                detail={[info?.detail || `Connect your ${label} account`, syncedAt, account].filter(Boolean).join(" — ")}
                connectLabel={info?.needs_reconnect || status === "expired" ? "Reconnect" : undefined}
                onConnect={status === "disabled" || (hasCredentials && !info?.needs_reconnect) ? undefined : () => startAdAuthorization(platform)}
                onDisconnect={hasCredentials ? () => disconnectAdPlatform(platform) : undefined}
                extraAction={canSync ? (
                  <div className="flex flex-wrap gap-2">
                    <button
                      type="button"
                      onClick={() => runAdAction(platform, "check")}
                      disabled={busy}
                      className="rounded-lg border border-slate-300 px-3 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-50"
                    >
                      {adBusy === `${platform}:check` ? "Checking…" : "Check connection"}
                    </button>
                    <button
                      type="button"
                      onClick={() => runAdAction(platform, "import-campaigns")}
                      disabled={busy}
                      className="px-3 py-1 rounded-lg text-xs font-medium bg-cyan-500 text-white hover:bg-cyan-600 transition-colors disabled:opacity-50"
                    >
                      {adBusy === `${platform}:import-campaigns` ? "Importing…" : "Import Campaigns"}
                    </button>
                    <button
                      type="button"
                      onClick={() => runAdAction(platform, "resync-all")}
                      disabled={busy}
                      className="px-3 py-1 rounded-lg text-xs font-medium bg-violet-500 text-white hover:bg-violet-600 transition-colors disabled:opacity-50"
                    >
                      {adBusy === `${platform}:resync-all` ? "Syncing…" : "Re-sync Data"}
                    </button>
                  </div>
                ) : undefined}
              />
            );
          })}
          <IntegrationRow
            icon={<BarChart3 className="w-4 h-4" />}
            name="ChatGPT Ads"
            status={mapIntegrationStatus(integrations?.chatgpt_ads?.status)}
            detail={integrations?.chatgpt_ads?.detail || "Status unavailable"}
            connectLabel="Setup instructions"
            onConnect={() => {
              const info = integrations?.chatgpt_ads;
              setStatusMessage({
                text:
                  `ChatGPT Ads needs ${info?.credential_env_var || "CHATGPT_ADS_API_KEY"} on the server: ` +
                  `${info?.credential_kind || "an OpenAI Ads API key from OpenAI Ads Manager (not OPENAI_API_KEY)"}. ` +
                  "PatientPlex only checks the key read-only; campaigns are created and funded in OpenAI Ads Manager. " +
                  (info?.eligibility_note ? `${info.eligibility_note} ` : "") +
                  (info?.docs_url ? `Docs: ${info.docs_url}` : ""),
                type: "info",
              });
            }}
          />
          <IntegrationRow
            icon={<MessageCircle className="w-4 h-4" />}
            name="AI Model Provider"
            status={mapIntegrationStatus(integrations?.ai_provider?.status)}
            detail={integrations?.ai_provider?.detail || "Status unavailable"}
          />
          <IntegrationRow
            icon={<MessageCircle className="w-4 h-4" />}
            name="WhatsApp Ads (CTWA)"
            status={mapIntegrationStatus(integrations?.whatsapp_ads?.status)}
            detail={integrations?.whatsapp_ads?.detail || "Click-to-WhatsApp ads via Meta"}
          />
          <IntegrationRow
            icon={<BarChart3 className="w-4 h-4" />}
            name="Exotel Call Tracking"
            status={mapIntegrationStatus(integrations?.exotel_calls?.status || integrations?.twilio_calls?.status)}
            detail={integrations?.exotel_calls?.detail || integrations?.twilio_calls?.detail || "AI call tracking & recording"}
            extraAction={mapIntegrationStatus(integrations?.exotel_calls?.status || integrations?.twilio_calls?.status) === "connected" ? (
              <button
                onClick={async () => {
                  setProvisioningExotel(true);
                  try {
                    const result = await provisionExotelNumber();
                    if (result.status === "success") {
                      setStatusMessage({ text: result.message || `Number: ${result.phone_number}`, type: "success" });
                      await refreshIntegrationStatus();
                    } else {
                      setStatusMessage({ text: result.message || "Provisioning failed", type: "error" });
                    }
                  } catch (err: unknown) {
                    const msg = err instanceof Error ? err.message : "Failed to provision number";
                    setStatusMessage({ text: msg, type: "error" });
                  }
                  finally { setProvisioningExotel(false); }
                }}
                disabled={provisioningExotel}
                className="px-3 py-1 rounded-lg text-xs font-medium bg-cyan-500 text-white hover:bg-cyan-600 transition-colors disabled:opacity-50"
              >
                {provisioningExotel ? "Provisioning…" : "Provision Number"}
              </button>
            ) : undefined}
          />
        </div>
      </div>

      {/* Subscription */}
      <div className="bg-white rounded-xl border border-slate-200 p-5">
        <SectionHeader icon={<CreditCard className="w-5 h-5 text-amber-600" />} title="Subscription" />
        {subscription ? (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 mt-4">
            <InfoField label="Plan" value={formatPlanName(subscription.plan)} />
            <InfoField label="Status" value={formatStatus(subscription.status)} />
            <InfoField label="Price" value={subscription.price_inr === 0 ? "Free" : `₹${subscription.price_inr.toLocaleString("en-IN")}/mo`} />
            {subscription.trial_ends_at && (
              <InfoField label="Trial Ends" value={new Date(subscription.trial_ends_at).toLocaleDateString("en-IN", { year: "numeric", month: "long", day: "numeric" })} />
            )}
          </div>
        ) : (
          <div className="mt-4">
            <p className="text-sm text-slate-600">No active subscription. Start a free trial from the <a href="/dashboard/billing" className="text-emerald-600 hover:text-emerald-700 underline">Billing</a> page.</p>
          </div>
        )}
      </div>

      {/* Danger Zone */}
      <DangerZone />
    </div>
  );
}

/* ---------- Sub-components ---------- */

function DangerZone() {
  const [showConfirm, setShowConfirm] = useState(false);
  const [password, setPassword] = useState("");
  const [confirmText, setConfirmText] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleDelete = async () => {
    if (confirmText !== "DELETE") {
      setError('Please type "DELETE" to confirm.');
      return;
    }
    setDeleting(true);
    setError(null);
    try {
      await deleteAccount(password, confirmText);
      localStorage.removeItem("pp_token");
      document.cookie = "pp_token=; path=/; max-age=0";
      window.location.href = "/login";
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to delete account.");
      setDeleting(false);
    }
  };

  return (
    <div className="bg-white rounded-xl border border-red-500/20 p-5">
      <SectionHeader icon={<AlertTriangle className="w-5 h-5 text-red-600" />} title="Danger Zone" className="text-red-600" />
      <p className="text-sm text-slate-600 mt-2">Once you delete your account, there is no going back. All data will be permanently removed.</p>
      {!showConfirm ? (
        <div className="mt-4">
          <button onClick={() => setShowConfirm(true)} className="px-4 py-2 rounded-lg text-sm font-medium bg-red-50 text-red-600 hover:bg-red-100 transition-colors">
            Delete Account
          </button>
        </div>
      ) : (
        <div className="mt-4 space-y-3 max-w-sm">
          <div>
            <label className="block text-sm font-medium text-slate-700 mb-1">Your password</label>
            <input type="password" value={password} onChange={e => setPassword(e.target.value)} className="w-full px-3 py-2 rounded-lg border border-slate-300 text-sm focus:ring-2 focus:ring-red-500 focus:border-transparent" placeholder="Enter your password" />
          </div>
          <div>
            <label className="block text-sm font-medium text-slate-700 mb-1">Type <span className="font-mono text-red-600">DELETE</span> to confirm</label>
            <input type="text" value={confirmText} onChange={e => setConfirmText(e.target.value)} className="w-full px-3 py-2 rounded-lg border border-slate-300 text-sm focus:ring-2 focus:ring-red-500 focus:border-transparent" placeholder="DELETE" />
          </div>
          {error && <p className="text-sm text-red-600">{error}</p>}
          <div className="flex gap-2">
            <button onClick={handleDelete} disabled={deleting || confirmText !== "DELETE" || !password} className="px-4 py-2 rounded-lg text-sm font-medium bg-red-600 text-white hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors">
              {deleting ? "Deleting..." : "Permanently Delete"}
            </button>
            <button onClick={() => { setShowConfirm(false); setError(null); setPassword(""); setConfirmText(""); }} className="px-4 py-2 rounded-lg text-sm font-medium bg-slate-100 text-slate-700 hover:bg-slate-200 transition-colors">
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function SectionHeader({ icon, title, className }: { icon: React.ReactNode; title: string; className?: string }) {
  return (
    <h3 className={`font-semibold text-slate-900 flex items-center gap-2 ${className || ""}`}>
      {icon} {title}
    </h3>
  );
}

function InfoField({ label, value, className }: { label: string; value?: string | null; className?: string }) {
  return (
    <div className={className}>
      <label className="block text-sm font-medium text-slate-600">{label}</label>
      <p className="mt-0.5 text-sm text-slate-800">{value || <span className="text-slate-600">Not set</span>}</p>
    </div>
  );
}

function EditField({ label, value, onChange, placeholder }: {
  label: string; value: string; onChange: (v: string) => void; placeholder?: string;
}) {
  return (
    <div>
      <label className="block text-sm font-medium text-slate-600 mb-1">{label}</label>
      <input
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="w-full px-3 py-2 text-sm border border-slate-200 rounded-lg focus:outline-none focus:ring-2 focus:ring-emerald-500/30 focus:border-emerald-400 text-slate-800"
      />
    </div>
  );
}

type RowStatus =
  | "connected" | "pending" | "not_connected" | "ready" | "active_draft"
  | "disabled" | "unverified" | "empty" | "stale" | "expired"
  | "permission" | "account_selection" | "upstream_error"
  | "not_configured" | "invalid" | "not_eligible" | "not_supported" | "error";

const ROW_STATUSES: RowStatus[] = [
  "connected", "pending", "not_connected", "ready", "active_draft",
  "disabled", "unverified", "empty", "stale", "expired",
  "permission", "account_selection", "upstream_error",
  "not_configured", "invalid", "not_eligible", "not_supported", "error",
];

function mapIntegrationStatus(s?: string): RowStatus {
  if (s === "credentials_invalid" || s === "misconfigured") return "invalid";
  return ROW_STATUSES.includes(s as RowStatus) ? (s as RowStatus) : "not_connected";
}

function IntegrationRow({ icon, name, status, detail, onConnect, onDisconnect, connectLabel, extraAction }: {
  icon: React.ReactNode;
  name: string;
  status: RowStatus;
  detail: string;
  onConnect?: () => void;
  onDisconnect?: () => void;
  connectLabel?: string;
  extraAction?: React.ReactNode;
}) {
  const ok = <CheckCircle2 className="w-4 h-4 text-emerald-600" />;
  const wait = <Clock className="w-4 h-4 text-amber-600" />;
  const bad = <XCircle className="w-4 h-4 text-red-600" />;
  const warn = <AlertTriangle className="w-4 h-4 text-amber-600" />;
  const statusConfig: Record<RowStatus, { icon: React.ReactNode; label: string; cls: string }> = {
    connected: { icon: ok, label: "Connected", cls: "bg-emerald-50 text-emerald-600" },
    empty: { icon: ok, label: "Connected · no campaigns", cls: "bg-emerald-50 text-emerald-600" },
    ready: { icon: <CheckCircle2 className="w-4 h-4 text-cyan-600" />, label: "Ready", cls: "bg-cyan-50 text-cyan-600" },
    active_draft: { icon: wait, label: "Draft Mode", cls: "bg-amber-50 text-amber-600" },
    pending: { icon: wait, label: "Pending", cls: "bg-amber-50 text-amber-600" },
    unverified: { icon: wait, label: "Not verified", cls: "bg-amber-50 text-amber-600" },
    stale: { icon: warn, label: "Stale data", cls: "bg-amber-50 text-amber-700" },
    upstream_error: { icon: warn, label: "Sync failed", cls: "bg-red-50 text-red-600" },
    expired: { icon: bad, label: "Expired — reconnect", cls: "bg-red-50 text-red-600" },
    permission: { icon: bad, label: "Permission problem", cls: "bg-red-50 text-red-600" },
    account_selection: { icon: bad, label: "Account problem", cls: "bg-red-50 text-red-600" },
    disabled: { icon: <XCircle className="w-4 h-4 text-slate-500" />, label: "Disabled", cls: "bg-slate-100 text-slate-600" },
    not_connected: { icon: <XCircle className="w-4 h-4 text-slate-600" />, label: "Not Connected", cls: "bg-slate-50 text-slate-600" },
    not_configured: { icon: <XCircle className="w-4 h-4 text-slate-600" />, label: "Not Configured", cls: "bg-slate-50 text-slate-600" },
    invalid: { icon: <AlertTriangle className="w-4 h-4 text-red-600" />, label: "Credentials Invalid", cls: "bg-red-50 text-red-600" },
    not_eligible: { icon: <AlertTriangle className="w-4 h-4 text-amber-600" />, label: "Not Eligible", cls: "bg-amber-50 text-amber-600" },
    not_supported: { icon: <XCircle className="w-4 h-4 text-slate-600" />, label: "Not Supported", cls: "bg-slate-50 text-slate-600" },
    error: { icon: <AlertTriangle className="w-4 h-4 text-red-600" />, label: "Check Failed", cls: "bg-red-50 text-red-600" },
  };
  const cfg = statusConfig[status];

  return (
    <div className="flex flex-col gap-3 py-3 border-b border-slate-200 last:border-0 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex items-center gap-3">
        <div className="text-slate-600">{icon}</div>
        <div>
          <div className="text-sm font-medium text-slate-800">{name}</div>
          <div className="text-xs text-slate-600">{detail}</div>
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium ${cfg.cls}`}>
          {cfg.icon} {cfg.label}
        </span>
        {extraAction}
        {status !== "connected" && onConnect && (
          <button
            onClick={onConnect}
            className="px-3 py-1 rounded-lg text-xs font-medium bg-emerald-500 text-white hover:bg-emerald-600 transition-colors"
          >
            {connectLabel || "Connect"}
          </button>
        )}
        {onDisconnect && (
          <button
            onClick={onDisconnect}
            className="px-3 py-1 rounded-lg text-xs font-medium text-slate-500 hover:text-red-500 hover:bg-red-50 transition-colors"
          >
            Disconnect
          </button>
        )}
      </div>
    </div>
  );
}

function formatSpecialty(s: string): string {
  return s.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

function formatPlanName(plan: string): string {
  return plan.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

function formatStatus(status: string): string {
  return status.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}


interface WhatsAppCheck {
  ok: boolean;
  status?: string;
  category?: string;
  message?: string;
  action?: string | null;
  checks?: { name: string; ok: boolean | null; detail: string }[];
  warning_details?: { category: string; message: string; action: string }[];
}

function WhatsAppCheckPanel({ check }: { check: WhatsAppCheck }) {
  return (
    <div
      role="status"
      className={`ml-7 mb-3 rounded-lg border p-3 text-xs ${check.ok ? "border-emerald-200 bg-emerald-50" : "border-red-200 bg-red-50"}`}
    >
      <p className={`font-semibold ${check.ok ? "text-emerald-800" : "text-red-800"}`}>
        {check.ok ? "Meta confirmed your WhatsApp setup" : check.message || "WhatsApp check failed"}
      </p>
      {!check.ok && check.action && <p className="mt-1 text-red-700"><strong>How to fix:</strong> {check.action}</p>}
      {check.checks && check.checks.length > 0 && (
        <ul className="mt-2 space-y-1">
          {check.checks.map((c) => (
            <li key={c.name} className="flex gap-2 text-slate-700">
              <span aria-hidden>{c.ok === true ? "✓" : c.ok === false ? "✗" : "–"}</span>
              <span><span className="font-medium">{c.name.replace(/_/g, " ")}:</span> {c.detail}</span>
            </li>
          ))}
        </ul>
      )}
      {check.warning_details?.map((w) => (
        <p key={w.category} className="mt-2 text-amber-800"><strong>Warning:</strong> {w.message}. {w.action}</p>
      ))}
    </div>
  );
}
