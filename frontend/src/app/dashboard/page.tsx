"use client";

import { useState, useEffect, useRef, useCallback } from "react";
import Link from "next/link";
import { motion, useInView } from "framer-motion";
import {
  BarChart3,
  Calendar,
  MessageCircle,
  IndianRupee,
  MousePointerClick,
  Eye,
  Globe,
  ArrowRight,
  ArrowUpRight,
  ArrowDownRight,
  Loader2,
  Zap,
  Activity,
  CheckCircle2,
  Clock,
  XCircle,
  AlertTriangle,
  Circle,
  Users,
  TrendingUp,
  RefreshCw,
  ChevronDown,
  Sparkles,
  Megaphone,
  UserPlus,
  PhoneCall,
  Stethoscope,
  Bell,
} from "lucide-react";
import {
  getMe,
  getTodayAppointments,
  getAppointmentStats,
  getIntegrationStatus,
  launchCampaigns,
  getAIIntelligence,
  getDashboardSummary,
  getLeadStats,
} from "@/lib/api";

/* ================================================================
   Types
   ================================================================ */

interface DoctorProfile {
  full_name: string;
  clinic_name: string;
  specialty: string;
  city: string;
  onboarding_completed: boolean;
}

/** Lifetime ad-platform counters as last synced from Google/Meta (INR). */
interface AdPlatformLifetime {
  scope: "lifetime";
  campaigns: number;
  spend: number;
  impressions: number;
  clicks: number;
  conversions: number;
  ctr: number | null; // fraction, e.g. 0.033
  last_synced_at: string | null;
}

interface DashboardSummary {
  period_days: number;
  ad_platform: AdPlatformLifetime;
}

interface AppointmentStats {
  period_days: number;
  total_booked: number;
  attended: number;
  no_show: number;
  cancelled: number;
  upcoming: number;
  attendance_rate: number | null;
  total_revenue: number;
  revenue_recorded_count: number;
  attended_without_revenue: number;
  revenue_available: boolean;
  by_treatment: Record<string, number>;
}

interface TodayAppointment {
  id: string;
  patient_name: string;
  treatment: string;
  time: string;
  status: string;
}

interface LeadStatsData {
  total_leads: number;
  previous_period_leads: number;
  change_pct: number | null;
  by_source: Record<string, number>;
  daily_trend: { date: string; count: number }[];
}

/** One dashboard data source: never shows a previous period's or failed request's numbers. */
type Source<T> =
  | { status: "loading"; data: null }
  | { status: "ok"; data: T; at: Date }
  | { status: "error"; data: null; error: string };

const LOADING = { status: "loading", data: null } as const;

type Period = "today" | "7d" | "14d" | "30d" | "90d";

const PERIOD_LABELS: Record<Period, string> = {
  today: "Today",
  "7d": "Last 7 days",
  "14d": "Last 14 days",
  "30d": "Last 30 days",
  "90d": "Last 90 days",
};

const PERIOD_DAYS: Record<Period, number> = { today: 1, "7d": 7, "14d": 14, "30d": 30, "90d": 90 };

// Ad counters older than this are flagged as stale.
const AD_STALE_MS = 24 * 60 * 60 * 1000;

/* ================================================================
   Helpers
   ================================================================ */

function getGreeting(): string {
  const h = new Date().getHours();
  if (h < 12) return "Good morning";
  if (h < 17) return "Good afternoon";
  return "Good evening";
}

function getDateString(): string {
  return new Date().toLocaleDateString("en-IN", {
    weekday: "long",
    day: "numeric",
    month: "long",
    year: "numeric",
  });
}

function fmt(n: number): string {
  if (n >= 10000000) return (n / 10000000).toFixed(1) + "Cr";
  if (n >= 100000) return (n / 100000).toFixed(1) + "L";
  if (n >= 1000) return (n / 1000).toFixed(1) + "K";
  return n.toLocaleString("en-IN");
}

function fmtCurrency(n: number): string {
  if (n >= 10000000) return "₹" + (n / 10000000).toFixed(1) + "Cr";
  if (n >= 100000) return "₹" + (n / 100000).toFixed(1) + "L";
  if (n >= 1000) return "₹" + (n / 1000).toFixed(1) + "K";
  return "₹" + Math.round(n).toLocaleString("en-IN");
}

function fmtDateTime(iso: string | Date): string {
  return new Date(iso).toLocaleString("en-IN", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function errorMessage(err: unknown): string {
  return err instanceof Error && err.message ? err.message : "Request failed";
}

function settle<T>(p: Promise<T>): Promise<Source<T>> {
  return p.then(
    (data) => ({ status: "ok" as const, data, at: new Date() }),
    (err) => ({ status: "error" as const, data: null, error: errorMessage(err) }),
  );
}

/** "0" is a real zero; "…" is loading; "—" means the number is not available. */
function show<T>(src: Source<T>, pick: (d: T) => number | null | undefined, format: (n: number) => string = fmt): string {
  if (src.status === "loading") return "…";
  if (src.status === "error") return "—";
  const v = pick(src.data);
  return v === null || v === undefined ? "—" : format(v);
}

/* ================================================================
   Main Component
   ================================================================ */

export default function DashboardPage() {
  const [doctor, setDoctor] = useState<DoctorProfile | null>(null);
  const [summary, setSummary] = useState<Source<DashboardSummary>>(LOADING);
  const [appointmentStats, setAppointmentStats] = useState<Source<AppointmentStats>>(LOADING);
  const [todayAppts, setTodayAppts] = useState<Source<{ appointments: TodayAppointment[] }>>(LOADING);
  const [leadStats, setLeadStats] = useState<Source<LeadStatsData>>(LOADING);
  const [integrations, setIntegrations] = useState<Record<string, { status: string }> | null>(null);
  const [aiInsights, setAiInsights] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [launching, setLaunching] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [lastUpdated, setLastUpdated] = useState<Date | null>(null);
  const [period, setPeriod] = useState<Period>("30d");
  const [showPeriodMenu, setShowPeriodMenu] = useState(false);
  const requestSeq = useRef(0);

  // Use state + useEffect to avoid hydration mismatch (React error #418).
  const [greeting, setGreeting] = useState("");
  const [dateStr, setDateStr] = useState("");

  useEffect(() => {
    setGreeting(getGreeting());
    setDateStr(getDateString());
  }, []);

  const loadDashboard = useCallback(async (p: Period) => {
    const seq = ++requestSeq.current;
    const [me, sum, appts, today, integ, ai, leads] = await Promise.all([
      settle(getMe()),
      settle(getDashboardSummary(p) as Promise<DashboardSummary>),
      settle(getAppointmentStats(PERIOD_DAYS[p]) as Promise<AppointmentStats>),
      settle(getTodayAppointments()),
      settle(getIntegrationStatus()),
      settle(getAIIntelligence()),
      settle(getLeadStats(p) as Promise<LeadStatsData>),
    ]);
    // A slower response for an older period must not overwrite a newer one.
    if (seq !== requestSeq.current) return;
    if (me.status === "ok") setDoctor(me.data);
    setSummary(sum);
    setAppointmentStats(appts);
    setTodayAppts(today);
    setLeadStats(leads);
    setIntegrations(integ.status === "ok" ? integ.data : null);
    setAiInsights(ai.status === "ok" ? ai.data : null);
    setLastUpdated(new Date());
    setLoading(false);
    setRefreshing(false);
  }, []);

  useEffect(() => {
    loadDashboard(period);
    const interval = setInterval(() => loadDashboard(period), 90000);
    return () => clearInterval(interval);
  }, [loadDashboard, period]);

  function handlePeriodChange(p: Period) {
    setShowPeriodMenu(false);
    if (p === period) return;
    // Clear period-scoped numbers so the previous range is never shown under the new label.
    setAppointmentStats(LOADING);
    setLeadStats(LOADING);
    setRefreshing(true);
    setPeriod(p);
  }

  function handleRefresh() {
    setRefreshing(true);
    loadDashboard(period);
  }

  async function handleLaunch() {
    setLaunching(true);
    try {
      await launchCampaigns(["GOOGLE", "META"]);
      await loadDashboard(period);
    } finally {
      setLaunching(false);
    }
  }

  /* ── Loading skeleton ── */
  if (loading) {
    return (
      <div className="space-y-6 animate-pulse">
        <div className="flex items-end justify-between">
          <div>
            <div className="h-8 w-64 bg-slate-200 rounded-lg" />
            <div className="h-4 w-44 bg-slate-100 rounded mt-2" />
          </div>
          <div className="h-9 w-28 bg-slate-100 rounded-lg" />
        </div>
        <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
          {Array.from({ length: 6 }).map((_, i) => (
            <div key={i} className="bg-white rounded-2xl p-4 border border-slate-100 h-28" />
          ))}
        </div>
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
          <div className="lg:col-span-2 bg-white rounded-2xl p-5 border border-slate-100 h-56" />
          <div className="bg-white rounded-2xl p-5 border border-slate-100 h-56" />
        </div>
      </div>
    );
  }

  const periodLabel = PERIOD_LABELS[period];
  const ad = summary.status === "ok" ? summary.data.ad_platform : null;
  const hasCampaigns = (ad?.campaigns ?? 0) > 0;
  const adSyncedAt = ad?.last_synced_at ? new Date(ad.last_synced_at) : null;
  // eslint-disable-next-line react-hooks/purity
  const adStale = adSyncedAt !== null && Date.now() - adSyncedAt.getTime() > AD_STALE_MS;
  const adAsOf = ad
    ? adSyncedAt
      ? `All-time · as of ${fmtDateTime(adSyncedAt)}`
      : hasCampaigns ? "All-time · never synced" : "All-time"
    : undefined;

  const appts = appointmentStats.status === "ok" ? appointmentStats.data : null;
  const leads = leadStats.status === "ok" ? leadStats.data : null;

  const failed = [
    summary.status === "error" && "ad-platform totals",
    appointmentStats.status === "error" && "appointments",
    leadStats.status === "error" && "CRM leads",
    todayAppts.status === "error" && "today's appointments",
  ].filter(Boolean) as string[];

  // Revenue: real zero vs not recorded vs partially recorded.
  const revenueValue = appointmentStats.status !== "ok"
    ? show(appointmentStats, () => null)
    : appts && !appts.revenue_available
      ? "—"
      : fmtCurrency(appts?.total_revenue ?? 0);
  const revenueSub = appointmentStats.status === "error"
    ? "Not available"
    : appts && !appts.revenue_available
      ? `Not recorded for ${appts.attended} attended visit${appts.attended !== 1 ? "s" : ""}`
      : appts && appts.attended_without_revenue > 0
        ? `Partial · ${appts.attended_without_revenue} visit${appts.attended_without_revenue !== 1 ? "s" : ""} without amount`
        : "From attended visits";

  return (
    <div className="space-y-5">
      {/* ── Header: Greeting + Period Selector + Refresh ── */}
      <motion.div
        initial={{ opacity: 0, y: 12 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.4 }}
        className="flex flex-col sm:flex-row sm:items-end justify-between gap-3"
      >
        <div>
          <h1 className="text-2xl font-bold text-slate-900 tracking-tight">
            {greeting}, {doctor?.full_name?.split(" ")[0] || "Doctor"} 👋
          </h1>
          <p className="text-sm text-slate-500 mt-0.5">{dateStr}</p>
          {doctor?.clinic_name && (
            <p className="text-xs text-slate-400 mt-0.5 flex items-center gap-1">
              <Stethoscope className="w-3 h-3" /> {doctor.clinic_name}
              {doctor.city ? ` · ${doctor.city}` : ""}
            </p>
          )}
        </div>

        <div className="flex items-center gap-2">
          {/* Period selector */}
          <div className="relative">
            <button
              onClick={() => setShowPeriodMenu(!showPeriodMenu)}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg bg-white border border-slate-200 text-sm font-medium text-slate-700 hover:border-slate-300 transition-colors shadow-sm"
            >
              <Clock className="w-3.5 h-3.5 text-slate-400" />
              {periodLabel}
              <ChevronDown className="w-3.5 h-3.5 text-slate-400" />
            </button>
            {showPeriodMenu && (
              <>
                <div className="fixed inset-0 z-10" onClick={() => setShowPeriodMenu(false)} />
                <div className="absolute right-0 top-full mt-1 z-20 bg-white rounded-xl border border-slate-200 shadow-lg py-1 min-w-[140px]">
                  {(Object.keys(PERIOD_LABELS) as Period[]).map((p) => (
                    <button
                      key={p}
                      onClick={() => handlePeriodChange(p)}
                      className={`w-full text-left px-3 py-2 text-sm transition-colors ${
                        p === period
                          ? "bg-emerald-50 text-emerald-700 font-medium"
                          : "text-slate-600 hover:bg-slate-50"
                      }`}
                    >
                      {PERIOD_LABELS[p]}
                    </button>
                  ))}
                </div>
              </>
            )}
          </div>

          {/* Refresh button */}
          <button
            onClick={handleRefresh}
            disabled={refreshing}
            className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg bg-white border border-slate-200 text-sm text-slate-600 hover:border-slate-300 transition-colors shadow-sm disabled:opacity-50"
            title="Refreshes every 90 seconds"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${refreshing ? "animate-spin" : ""}`} />
          </button>

          {/* Last updated */}
          {lastUpdated && (
            <span className="text-[11px] text-slate-400 hidden sm:inline">
              Updated {lastUpdated.toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" })}
            </span>
          )}
        </div>
      </motion.div>

      {/* ── Failed requests: never shown as zeros ── */}
      {failed.length > 0 && (
        <div role="alert" className="flex items-start gap-3 p-3 rounded-xl border border-red-200 bg-red-50">
          <AlertTriangle className="w-4 h-4 text-red-600 flex-shrink-0 mt-0.5" />
          <div className="flex-1 text-sm text-red-800">
            Could not load {failed.join(", ")}. Those figures show “—” until they load.
          </div>
          <button onClick={handleRefresh} disabled={refreshing}
            className="text-xs font-medium text-red-700 underline disabled:opacity-50">
            Retry
          </button>
        </div>
      )}

      {/* ── Stale ad data ── */}
      {adStale && adSyncedAt && (
        <div className="flex items-center gap-2 px-3 py-2 rounded-lg border border-amber-200 bg-amber-50 text-xs text-amber-800 w-fit">
          <Clock className="w-3.5 h-3.5" />
          Ad-platform figures are as of {fmtDateTime(adSyncedAt)} — the last successful Google/Meta sync.
        </div>
      )}

      {/* ── Welcome Checklist — shows until setup is complete ── */}
      <WelcomeChecklist
        hasCampaigns={hasCampaigns}
        integrations={integrations}
        onLaunch={handleLaunch}
        launching={launching}
      />

      {/* ── KPI Cards ── */}
      <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
        {[
          {
            icon: <UserPlus className="w-4 h-4" />,
            label: "CRM leads",
            value: show(leadStats, (d) => d.total_leads),
            change: leads?.change_pct,
            color: "violet" as const,
            sub: leadStats.status === "error" ? "Not available" : `Enquiries recorded · ${periodLabel.toLowerCase()}`,
            sparkData: leads?.daily_trend?.map((d) => d.count),
            unavailable: leadStats.status === "error",
          },
          {
            icon: <Calendar className="w-4 h-4" />,
            label: "Booked appointments",
            value: show(appointmentStats, (d) => d.total_booked),
            color: "amber" as const,
            sub: appointmentStats.status === "error"
              ? "Not available"
              : appts && appts.upcoming > 0
                ? `${appts.upcoming} upcoming`
                : `Scheduled · ${periodLabel.toLowerCase()}`,
            unavailable: appointmentStats.status === "error",
          },
          {
            icon: <CheckCircle2 className="w-4 h-4" />,
            label: "Attended visits",
            value: show(appointmentStats, (d) => d.attended),
            color: "emerald" as const,
            sub: appointmentStats.status === "error"
              ? "Not available"
              : appts?.attendance_rate !== null && appts?.attendance_rate !== undefined
                ? `${appts.attendance_rate}% of completed visits`
                : "No completed visits yet",
            unavailable: appointmentStats.status === "error",
          },
          {
            icon: <IndianRupee className="w-4 h-4" />,
            label: "Recorded revenue",
            value: revenueValue,
            color: "emerald" as const,
            sub: revenueSub,
            unavailable: appointmentStats.status === "error" || (appts !== null && !appts.revenue_available),
          },
          {
            icon: <Eye className="w-4 h-4" />,
            label: "Ad impressions",
            value: show(summary, (d) => d.ad_platform.impressions),
            color: "sky" as const,
            sub: summary.status === "error" ? "Not available" : adAsOf,
            unavailable: summary.status === "error",
            stale: adStale,
          },
          {
            icon: <MousePointerClick className="w-4 h-4" />,
            label: "Ad clicks",
            value: show(summary, (d) => d.ad_platform.clicks),
            color: "blue" as const,
            sub: summary.status === "error"
              ? "Not available"
              : ad?.ctr !== null && ad?.ctr !== undefined
                ? `${(ad.ctr * 100).toFixed(1)}% CTR · all-time`
                : adAsOf,
            unavailable: summary.status === "error",
            stale: adStale,
          },
        ].map((m, i) => (
          <motion.div
            key={m.label}
            initial={{ opacity: 0, y: 16 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.35, delay: 0.1 + i * 0.05 }}
          >
            <KPICard {...m} />
          </motion.div>
        ))}
      </div>

      {/* ── Row 2: Funnel + Ad spend ── */}
      <div className="grid grid-cols-1 lg:grid-cols-5 gap-4">
        {/* Patient Funnel — PatientPlex-recorded, same period */}
        <motion.div
          initial={{ opacity: 0, y: 16 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.4 }}
          className="lg:col-span-3 bg-white rounded-2xl p-5 border border-slate-100 shadow-sm"
        >
          <div className="flex items-center justify-between mb-5">
            <h3 className="font-semibold text-slate-900 flex items-center gap-2">
              <Activity className="w-4 h-4 text-blue-600" /> Patient Funnel
            </h3>
            <span className="text-xs text-slate-400 font-medium">{periodLabel}</span>
          </div>

          {leadStats.status === "error" || appointmentStats.status === "error" ? (
            <div className="text-center py-6">
              <AlertTriangle className="w-8 h-8 text-red-300 mx-auto mb-2" />
              <p className="text-sm text-slate-500">— Funnel not available: data failed to load</p>
            </div>
          ) : leads === null || appts === null ? (
            <div className="flex justify-center py-8"><Loader2 className="w-5 h-5 animate-spin text-slate-300" /></div>
          ) : (
            <>
              <div className="space-y-3">
                {(() => {
                  const top = Math.max(leads.total_leads, appts.total_booked, appts.attended);
                  return (
                    <>
                      <FunnelRow label="CRM leads (enquiries)" value={leads.total_leads} total={top} color="bg-violet-500" icon={<UserPlus className="w-3.5 h-3.5" />} />
                      <FunnelRow label="Booked appointments" value={appts.total_booked} total={top} color="bg-amber-500" icon={<Calendar className="w-3.5 h-3.5" />} />
                      <FunnelRow label="Attended visits" value={appts.attended} total={top} color="bg-emerald-500" icon={<CheckCircle2 className="w-3.5 h-3.5" />} />
                    </>
                  );
                })()}
              </div>
              {appts.total_booked > 0 && (
                <div className="mt-4 pt-3 border-t border-slate-100 flex flex-wrap gap-3">
                  {appts.attendance_rate !== null && (
                    <span className="text-xs text-slate-500">
                      Showed up: <strong className="text-slate-700">{appts.attendance_rate}%</strong> of completed visits
                    </span>
                  )}
                </div>
              )}
              <p className="mt-3 text-[11px] text-slate-400">
                Recorded in PatientPlex. Booked/attended include walk-ins, so they can exceed leads.
              </p>
            </>
          )}
        </motion.div>

        {/* Ad Spend Card — lifetime ad-platform counters */}
        <motion.div
          initial={{ opacity: 0, y: 16 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.45 }}
          className="lg:col-span-2 bg-white rounded-2xl p-5 border border-slate-100 shadow-sm"
        >
          <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-1">
            <IndianRupee className="w-4 h-4 text-emerald-600" /> Ad Spend (all-time)
          </h3>
          <p className={`text-[11px] mb-4 ${adStale ? "text-amber-600" : "text-slate-400"}`}>
            Reported by Google/Meta{adSyncedAt ? ` · as of ${fmtDateTime(adSyncedAt)}` : ""}. Not filtered by the selected period.
          </p>

          {summary.status === "error" ? (
            <div className="text-center py-6">
              <AlertTriangle className="w-8 h-8 text-red-300 mx-auto mb-2" />
              <p className="text-sm text-slate-500">— Ad-platform totals not available</p>
            </div>
          ) : ad === null ? (
            <div className="flex justify-center py-8"><Loader2 className="w-5 h-5 animate-spin text-slate-300" /></div>
          ) : hasCampaigns ? (
            <div>
              <div className="text-3xl font-bold text-slate-900 tabular-nums">{fmtCurrency(ad.spend)}</div>
              <p className="text-sm text-slate-500 mt-1">spent across {ad.campaigns} campaign{ad.campaigns !== 1 ? "s" : ""}</p>

              <div className="mt-5 space-y-3">
                <div className="flex justify-between items-center">
                  <span className="text-sm text-slate-500">Cost per click</span>
                  <span className="font-medium text-slate-700 tabular-nums">
                    {ad.clicks > 0 ? fmtCurrency(ad.spend / ad.clicks) : "—"}
                  </span>
                </div>
                <div className="flex justify-between items-center">
                  <span className="text-sm text-slate-500">Ad-platform conversions</span>
                  <span className="font-medium text-slate-700 tabular-nums">{fmt(ad.conversions)}</span>
                </div>
                <div className="flex justify-between items-center">
                  <span className="text-sm text-slate-500">Cost per ad conversion</span>
                  <span className="font-medium text-slate-700 tabular-nums">
                    {ad.conversions > 0 ? fmtCurrency(ad.spend / ad.conversions) : "—"}
                  </span>
                </div>
              </div>

              <div className="mt-4">
                <Link href="/dashboard/campaigns"
                  className="group/link inline-flex items-center gap-1.5 text-sm text-emerald-600 hover:text-emerald-700 font-medium transition-colors">
                  View campaigns <ArrowRight className="w-3.5 h-3.5 group-hover/link:translate-x-0.5 transition-transform" />
                </Link>
              </div>
            </div>
          ) : (
            <div className="text-center py-8">
              <TrendingUp className="w-10 h-10 text-slate-200 mx-auto mb-3" />
              <p className="text-sm text-slate-400 mb-1">No ad campaigns yet</p>
              <p className="text-xs text-slate-400">Spend appears here once Google/Meta report it</p>
            </div>
          )}
        </motion.div>
      </div>

      {/* ── Integration Status ── */}
      {integrations && (
        <motion.div
          initial={{ opacity: 0, y: 12 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.5 }}
          className="flex flex-wrap gap-2"
        >
          {[
            { key: "google_ads", label: "Google Ads", icon: <Megaphone className="w-3 h-3" /> },
            { key: "google_calendar", label: "Calendar", icon: <Calendar className="w-3 h-3" /> },
            { key: "whatsapp", label: "WhatsApp", icon: <MessageCircle className="w-3 h-3" /> },
            { key: "exotel", label: "Calls", icon: <PhoneCall className="w-3 h-3" /> },
            { key: "meta_ads", label: "Meta Ads", icon: <Globe className="w-3 h-3" /> },
          ].map((item) => {
            const status = integrations?.[item.key]?.status;
            const isConnected = status === "connected";
            return (
              <Link key={item.key} href="/dashboard/settings"
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 rounded-full text-xs font-medium border transition-all ${
                  isConnected
                    ? "bg-emerald-50 text-emerald-700 border-emerald-200 shadow-sm shadow-emerald-100"
                    : "bg-slate-50 text-slate-500 border-slate-200 hover:border-slate-300"
                }`}
              >
                {item.icon}
                {item.label}
                <span className={`w-1.5 h-1.5 rounded-full ${isConnected ? "bg-emerald-500" : "bg-slate-300"}`} />
              </Link>
            );
          })}
        </motion.div>
      )}

      {/* ── Row 3: Today's Appointments + AI Insights + Quick Actions ── */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        {/* Today's Appointments */}
        <motion.div
          initial={{ opacity: 0, y: 16 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.55 }}
          className="bg-white rounded-2xl p-5 border border-slate-100 shadow-sm"
        >
          <div className="flex items-center justify-between mb-4">
            <h3 className="font-semibold text-slate-900 flex items-center gap-2">
              <Calendar className="w-4 h-4 text-blue-600" /> Today
            </h3>
            {todayAppts.status === "ok" && todayAppts.data.appointments.length > 0 && (
              <span className="text-xs font-medium text-blue-600 bg-blue-50 px-2 py-0.5 rounded-full">
                {todayAppts.data.appointments.length} appt{todayAppts.data.appointments.length !== 1 ? "s" : ""}
              </span>
            )}
          </div>

          {todayAppts.status === "error" ? (
            <div className="text-center py-6">
              <AlertTriangle className="w-8 h-8 text-red-300 mx-auto mb-2" />
              <p className="text-sm text-slate-500">— Could not load today{"'"}s appointments</p>
            </div>
          ) : todayAppts.status === "loading" ? (
            <div className="flex justify-center py-6"><Loader2 className="w-5 h-5 animate-spin text-slate-300" /></div>
          ) : todayAppts.data.appointments.length === 0 ? (
            <div className="text-center py-6">
              <Calendar className="w-8 h-8 text-slate-200 mx-auto mb-2" />
              <p className="text-sm text-slate-400 mb-3">No appointments today</p>
              <Link href="/dashboard/appointments" className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium text-blue-600 bg-blue-50 rounded-lg hover:bg-blue-100 transition">
                <Calendar className="w-3.5 h-3.5" /> Book / Log walk-in
              </Link>
            </div>
          ) : (
            <div className="space-y-1">
              {todayAppts.data.appointments.slice(0, 5).map((a) => (
                <div key={a.id} className="flex items-center justify-between py-2 px-2 rounded-lg hover:bg-slate-50 transition-colors group/row">
                  <div className="flex items-center gap-2.5 min-w-0">
                    <div className={`w-1 h-8 rounded-full flex-shrink-0 ${statusBarColor(a.status)}`} />
                    <div className="min-w-0">
                      <div className="font-medium text-sm text-slate-800 truncate">{a.patient_name}</div>
                      <div className="text-xs text-slate-500">{a.treatment}</div>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 flex-shrink-0">
                    <span className="text-xs text-slate-400 tabular-nums">{a.time}</span>
                    <StatusBadge status={a.status} />
                  </div>
                </div>
              ))}
              {todayAppts.data.appointments.length > 5 && (
                <p className="text-xs text-slate-400 text-center pt-1">+{todayAppts.data.appointments.length - 5} more</p>
              )}
            </div>
          )}
          <div className="mt-3">
            <Link href="/dashboard/appointments"
              className="group/link inline-flex items-center gap-1.5 text-sm text-blue-600 hover:text-blue-700 font-medium transition-colors">
              All appointments <ArrowRight className="w-3.5 h-3.5 group-hover/link:translate-x-0.5 transition-transform" />
            </Link>
          </div>
        </motion.div>

        {/* AI Insights */}
        <motion.div
          initial={{ opacity: 0, y: 16 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.6 }}
          className="bg-white rounded-2xl p-5 border border-slate-100 shadow-sm"
        >
          <div className="flex items-center justify-between mb-4">
            <h3 className="font-semibold text-slate-900 flex items-center gap-2">
              <Sparkles className="w-4 h-4 text-violet-500" /> AI Insights
            </h3>
            {aiInsights?.account_health && (
              <span className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-bold ${
                aiInsights.account_health.grade === "A" ? "bg-emerald-50 text-emerald-700" :
                aiInsights.account_health.grade === "B" ? "bg-blue-50 text-blue-700" :
                aiInsights.account_health.grade === "C" ? "bg-amber-50 text-amber-700" :
                "bg-red-50 text-red-700"
              }`}>
                {aiInsights.account_health.grade} · {aiInsights.account_health.score}/100
              </span>
            )}
          </div>

          {aiInsights?.next_actions?.length > 0 ? (
            <div className="space-y-2">
              {aiInsights.next_actions.slice(0, 3).map((action: any, i: number) => (
                <div key={i} className="flex items-start gap-2 p-2.5 rounded-xl bg-slate-50/80">
                  <span className={`mt-0.5 flex-shrink-0 w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-bold ${
                    action.severity === "CRITICAL" ? "bg-red-100 text-red-700" :
                    action.severity === "HIGH" ? "bg-amber-100 text-amber-700" :
                    "bg-blue-100 text-blue-600"
                  }`}>{i + 1}</span>
                  <p className="text-sm text-slate-600 leading-snug">{action.action}</p>
                </div>
              ))}
            </div>
          ) : (
            <div className="text-center py-6">
              <Sparkles className="w-8 h-8 text-slate-200 mx-auto mb-2" />
              <p className="text-sm text-slate-400">AI insights will appear once campaigns run</p>
            </div>
          )}

          {aiInsights?.account_health?.wins?.length > 0 && (
            <div className="mt-3 flex flex-wrap gap-1.5">
              {aiInsights.account_health.wins.slice(0, 3).map((win: string, i: number) => (
                <span key={i} className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] bg-emerald-50 text-emerald-700">
                  <CheckCircle2 className="w-2.5 h-2.5" /> {win}
                </span>
              ))}
            </div>
          )}

          <div className="mt-4">
            <Link href="/dashboard/campaigns"
              className="group/link inline-flex items-center gap-1.5 text-sm text-violet-600 hover:text-violet-700 font-medium transition-colors">
              Full analysis <ArrowRight className="w-3.5 h-3.5 group-hover/link:translate-x-0.5 transition-transform" />
            </Link>
          </div>
        </motion.div>

        {/* Quick Actions + Treatment Breakdown */}
        <motion.div
          initial={{ opacity: 0, y: 16 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.4, delay: 0.65 }}
          className="bg-white rounded-2xl p-5 border border-slate-100 shadow-sm"
        >
          <h3 className="font-semibold text-slate-900 mb-3">Quick actions</h3>
          <div className="space-y-0.5">
            <QA icon={<BarChart3 className="w-4 h-4" />} label="Manage campaigns" href="/dashboard/campaigns" />
            <QA icon={<MessageCircle className="w-4 h-4" />} label="WhatsApp chats" href="/dashboard/conversations" />
            <QA icon={<Calendar className="w-4 h-4" />} label="Appointments" href="/dashboard/appointments" />
            <QA icon={<Users className="w-4 h-4" />} label="Patient CRM" href="/dashboard/patients" />
            <QA icon={<Globe className="w-4 h-4" />} label="Landing pages" href="/dashboard/landing-pages" />
          </div>

          {/* Treatment breakdown */}
          {appts && Object.keys(appts.by_treatment || {}).length > 0 && (
            <div className="mt-4 pt-3 border-t border-slate-100">
              <h4 className="text-xs font-medium text-slate-400 uppercase tracking-wider mb-2">Booked by treatment · {periodLabel.toLowerCase()}</h4>
              {Object.entries(appts.by_treatment)
                .sort((a, b) => b[1] - a[1])
                .slice(0, 4)
                .map(([t, c]) => (
                  <div key={t} className="flex justify-between text-sm py-1">
                    <span className="text-slate-500 truncate mr-2">{t}</span>
                    <span className="font-medium text-slate-700 tabular-nums">{c}</span>
                  </div>
                ))}
            </div>
          )}

          {/* Lead sources */}
          {leads && Object.keys(leads.by_source || {}).length > 0 && (
            <div className="mt-4 pt-3 border-t border-slate-100">
              <h4 className="text-xs font-medium text-slate-400 uppercase tracking-wider mb-2">CRM lead sources · {periodLabel.toLowerCase()}</h4>
              {Object.entries(leads.by_source)
                .sort((a, b) => b[1] - a[1])
                .slice(0, 4)
                .map(([src, cnt]) => (
                  <div key={src} className="flex justify-between text-sm py-1">
                    <span className="text-slate-500 capitalize truncate mr-2">{src.replace(/_/g, " ")}</span>
                    <span className="font-medium text-slate-700 tabular-nums">{cnt}</span>
                  </div>
                ))}
            </div>
          )}
        </motion.div>
      </div>

      {/* ── Conversion Tracking Warning ── */}
      {ad && hasCampaigns && ad.conversions === 0 && ad.spend > 0 && (
        <motion.div
          initial={{ opacity: 0, y: 12 }}
          animate={{ opacity: 1, y: 0 }}
          className="flex items-center gap-3 p-4 rounded-xl border border-amber-200 bg-amber-50/80"
        >
          <AlertTriangle className="w-5 h-5 text-amber-600 flex-shrink-0" />
          <div>
            <p className="text-sm font-medium text-amber-800">Google/Meta report no conversions yet</p>
            <p className="text-xs text-amber-600 mt-0.5">
              You{"'"}re spending on ads but the ad platforms have not recorded any conversions.{" "}
              <Link href="/dashboard/settings" className="underline font-medium">Set up conversion tracking</Link> so ad performance can be judged.
            </p>
          </div>
        </motion.div>
      )}
    </div>
  );
}

/* ================================================================
   Sub-components
   ================================================================ */

const KPI_COLORS: Record<string, { bg: string; text: string; border: string; glow: string }> = {
  sky: { bg: "bg-sky-50", text: "text-sky-600", border: "from-sky-500 to-sky-400", glow: "shadow-sky-200/50" },
  blue: { bg: "bg-blue-50", text: "text-blue-600", border: "from-blue-500 to-blue-400", glow: "shadow-blue-200/50" },
  violet: { bg: "bg-violet-50", text: "text-violet-600", border: "from-violet-500 to-violet-400", glow: "shadow-violet-200/50" },
  amber: { bg: "bg-amber-50", text: "text-amber-600", border: "from-amber-500 to-amber-400", glow: "shadow-amber-200/50" },
  emerald: { bg: "bg-emerald-50", text: "text-emerald-600", border: "from-emerald-500 to-emerald-400", glow: "shadow-emerald-200/50" },
  rose: { bg: "bg-rose-50", text: "text-rose-600", border: "from-rose-500 to-rose-400", glow: "shadow-rose-200/50" },
};

function KPICard({
  icon, label, value, sub, color, change, sparkData, unavailable, stale,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
  sub?: string;
  color: string;
  change?: number | null;
  sparkData?: number[];
  /** The figure could not be loaded or was never recorded: shown as "—", not 0. */
  unavailable?: boolean;
  /** The figure is an old snapshot (e.g. last ad sync long ago). */
  stale?: boolean;
}) {
  const c = KPI_COLORS[color] || KPI_COLORS.blue;
  const border = unavailable ? "border-dashed border-slate-300" : stale ? "border-amber-200" : "border-slate-100";

  return (
    <div className={`relative bg-white rounded-2xl p-4 border ${border} hover:shadow-md ${c.glow} transition-all duration-300 overflow-hidden group/card`}>
      {/* Gradient accent */}
      <div className={`absolute left-0 top-0 bottom-0 w-[3px] bg-gradient-to-b ${c.border} opacity-30 group-hover/card:opacity-100 transition-opacity duration-300`} />

      <div className="flex items-center gap-1.5 mb-2">
        <div className={`p-1 rounded-lg ${c.bg} ${c.text}`}>{icon}</div>
        <span className="text-[11px] font-medium text-slate-500 leading-tight">{label}</span>
      </div>

      <div className="flex items-baseline gap-2">
        <div className={`text-xl font-bold tabular-nums ${unavailable ? "text-slate-400" : "text-slate-900"}`}>{value}</div>
        {change !== null && change !== undefined && (
          <span className={`inline-flex items-center gap-0.5 text-[11px] font-semibold ${change >= 0 ? "text-emerald-600" : "text-red-500"}`}>
            {change >= 0 ? <ArrowUpRight className="w-3 h-3" /> : <ArrowDownRight className="w-3 h-3" />}
            {Math.abs(change)}%
          </span>
        )}
      </div>

      {/* Mini sparkline */}
      {sparkData && sparkData.length > 2 && (
        <div className="mt-1.5 h-4">
          <MiniSparkline data={sparkData} color={c.text} />
        </div>
      )}

      {sub && (
        <div className={`text-[11px] mt-1 leading-tight ${stale ? "text-amber-600" : "text-slate-400"}`}>{sub}</div>
      )}
    </div>
  );
}

function MiniSparkline({ data, color }: { data: number[]; color: string }) {
  const max = Math.max(...data, 1);
  const min = Math.min(...data, 0);
  const range = max - min || 1;
  const w = 100;
  const h = 16;
  const points = data.map((v, i) => {
    const x = (i / (data.length - 1)) * w;
    const y = h - ((v - min) / range) * h;
    return `${x},${y}`;
  }).join(" ");

  return (
    <svg viewBox={`0 0 ${w} ${h}`} className="w-full h-full" preserveAspectRatio="none">
      <polyline
        points={points}
        fill="none"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
        className={color}
      />
    </svg>
  );
}

function FunnelRow({ label, value, total, color, icon }: {
  label: string; value: number; total: number; color: string; icon?: React.ReactNode;
}) {
  const pct = total > 0 ? Math.round((value / total) * 100) : null;
  const ref = useRef(null);
  const isInView = useInView(ref, { once: true, margin: "-40px" });

  return (
    <div ref={ref}>
      <div className="flex justify-between text-sm mb-1">
        <span className="text-slate-500 flex items-center gap-1.5">
          {icon}
          {label}
        </span>
        <span className="font-medium text-slate-800 tabular-nums">
          {fmt(value)}
        </span>
      </div>
      <div className="h-2 bg-slate-50 rounded-full overflow-hidden">
        <motion.div
          className={`h-full ${color} rounded-full`}
          initial={{ width: 0 }}
          animate={isInView ? { width: `${Math.max(pct ?? 0, value > 0 ? 2 : 0)}%` } : { width: 0 }}
          transition={{ duration: 0.8, ease: "easeOut", delay: 0.1 }}
        />
      </div>
    </div>
  );
}

function QA({ icon, label, href }: { icon: React.ReactNode; label: string; href: string }) {
  return (
    <Link href={href} className="group/qa flex items-center gap-2.5 p-2 rounded-lg hover:bg-slate-50 transition-colors">
      <div className="text-slate-400 group-hover/qa:text-blue-600 transition-colors">{icon}</div>
      <span className="text-sm text-slate-600 group-hover/qa:text-slate-800 transition-colors">{label}</span>
      <ArrowRight className="w-3 h-3 text-slate-300 ml-auto group-hover/qa:text-slate-400 group-hover/qa:translate-x-0.5 transition-all" />
    </Link>
  );
}

function statusBarColor(status: string): string {
  const m: Record<string, string> = {
    CONFIRMED: "bg-blue-400",
    REMINDED: "bg-amber-400",
    ATTENDED: "bg-emerald-400",
    NO_SHOW: "bg-red-400",
    CANCELLED: "bg-slate-400",
  };
  return m[status] || "bg-blue-400";
}

function StatusBadge({ status }: { status: string }) {
  const c: Record<string, { icon: React.ReactNode; cls: string }> = {
    CONFIRMED: { icon: <Clock className="w-2.5 h-2.5" />, cls: "bg-blue-50 text-blue-600" },
    REMINDED: { icon: <Bell className="w-2.5 h-2.5" />, cls: "bg-amber-50 text-amber-600" },
    ATTENDED: { icon: <CheckCircle2 className="w-2.5 h-2.5" />, cls: "bg-emerald-50 text-emerald-600" },
    NO_SHOW: { icon: <XCircle className="w-2.5 h-2.5" />, cls: "bg-red-50 text-red-600" },
    CANCELLED: { icon: <XCircle className="w-2.5 h-2.5" />, cls: "bg-slate-100 text-slate-500" },
  };
  const cfg = c[status] || c.CONFIRMED;
  return (
    <span className={`inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-full text-[10px] font-medium ${cfg.cls}`}>
      {cfg.icon}
    </span>
  );
}

/* ── Welcome Checklist ── */

function WelcomeChecklist({
  hasCampaigns,
  integrations,
  onLaunch,
  launching,
}: {
  hasCampaigns: boolean;
  integrations: Record<string, { status: string }> | null;
  onLaunch: () => void;
  launching: boolean;
}) {
  const googleAdsOk = integrations?.google_ads?.status === "connected";
  const calendarOk = integrations?.google_calendar?.status === "connected";
  const whatsappOk = integrations?.whatsapp?.status === "connected";

  const steps = [
    { label: "Create your account", done: true, href: undefined as string | undefined },
    { label: "Connect Google Ads", done: googleAdsOk, href: "/dashboard/settings" },
    { label: "Connect Google Calendar", done: calendarOk, href: "/dashboard/settings" },
    { label: "Set up WhatsApp", done: whatsappOk, href: "/dashboard/settings" },
    { label: "Launch your first campaign", done: hasCampaigns, href: "/dashboard/campaigns" },
  ];

  const completed = steps.filter((s) => s.done).length;
  const allDone = completed === steps.length;

  if (allDone) return null;

  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.5, delay: 0.1 }}
      className="relative rounded-2xl border border-blue-200/60 bg-gradient-to-r from-blue-50/80 via-white to-violet-50/40 p-6 overflow-hidden shadow-sm"
    >
      <div className="absolute inset-0 bg-[radial-gradient(ellipse_at_right,rgba(59,130,246,0.06),transparent_60%)]" />
      <div className="relative">
        <div className="flex items-center justify-between mb-4">
          <div>
            <h2 className="text-lg font-bold text-slate-900 flex items-center gap-2">
              <Zap className="w-5 h-5 text-blue-600" /> Get started with PatientPlex
            </h2>
            <p className="text-sm text-slate-500 mt-0.5">
              {completed} of {steps.length} steps completed
            </p>
          </div>
          <div className="relative w-12 h-12">
            <svg className="w-12 h-12 -rotate-90" viewBox="0 0 36 36">
              <path d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831"
                fill="none" stroke="#e2e8f0" strokeWidth="3" />
              <path d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831"
                fill="none" stroke="#3b82f6" strokeWidth="3"
                strokeDasharray={`${(completed / steps.length) * 100}, 100`} strokeLinecap="round" />
            </svg>
            <span className="absolute inset-0 flex items-center justify-center text-xs font-bold text-slate-700">
              {Math.round((completed / steps.length) * 100)}%
            </span>
          </div>
        </div>

        <div className="space-y-2">
          {steps.map((step) => (
            <div key={step.label} className="flex items-center gap-3">
              {step.done ? (
                <CheckCircle2 className="w-5 h-5 text-blue-500 flex-shrink-0" />
              ) : (
                <Circle className="w-5 h-5 text-slate-300 flex-shrink-0" />
              )}
              {step.href && !step.done ? (
                <Link href={step.href} className="text-sm text-blue-600 hover:text-blue-700 font-medium">
                  {step.label} <ArrowRight className="w-3 h-3 inline ml-0.5" />
                </Link>
              ) : (
                <span className={`text-sm ${step.done ? "text-slate-400 line-through" : "text-slate-700"}`}>
                  {step.label}
                </span>
              )}
            </div>
          ))}
        </div>

        {!hasCampaigns && googleAdsOk && (
          <div className="mt-4 pt-4 border-t border-blue-200/50">
            <button
              onClick={onLaunch}
              disabled={launching}
              className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-blue-600 hover:bg-blue-700 text-white font-semibold text-sm transition-all whitespace-nowrap disabled:opacity-50 shadow-sm shadow-blue-200"
            >
              {launching ? <Loader2 className="w-4 h-4 animate-spin" /> : <Zap className="w-4 h-4" />}
              Launch Campaigns
            </button>
          </div>
        )}
      </div>
    </motion.div>
  );
}
