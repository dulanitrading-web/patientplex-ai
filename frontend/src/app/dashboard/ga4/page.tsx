"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import {
  LineChart,
  BarChart3,
  Users,
  ArrowUpRight,
  Globe,
  RefreshCw,
  TrendingUp,
  MousePointerClick,
  AlertTriangle,
  KeyRound,
  ShieldAlert,
  CloudOff,
  Settings2,
} from "lucide-react";
import { fetchWithAuth } from "@/lib/api";

/**
 * States returned by GET /ga4/report and /ga4/realtime. Metrics are only
 * present when status === "ok"; every other state means "no data available",
 * never "zero".
 */
type GA4FailureStatus =
  | "not_configured"
  | "credential_invalid"
  | "credential_expired"
  | "permission_denied"
  | "provider_error";

interface GA4Failure {
  status: GA4FailureStatus;
  message?: string;
  reason?: string | null;
  missing?: string[];
  action?: string;
}

interface GA4ReportOk {
  status: "ok";
  period: string;
  has_data: boolean;
  currency_code?: string | null;
  metrics: {
    active_users: number;
    sessions: number;
    conversions: number;
    total_revenue: number;
    avg_session_duration: string;
    bounce_rate: string;
  };
  top_sources: Array<{ source: string; users: number; conversions: number }>;
  top_pages: Array<{ page: string; views: number }>;
  conversion_funnel: {
    ad_clicks: number;
    whatsapp_starts: number;
    bookings: number;
    attended: number;
    conversion_rate: string | null;
  };
}

interface RealtimeOk {
  status: "ok";
  active_users: number;
}

type GA4Report = GA4ReportOk | GA4Failure;
type RealtimeData = RealtimeOk | GA4Failure;

const STATE_COPY: Record<GA4FailureStatus, { title: string; icon: typeof AlertTriangle; severe: boolean }> = {
  not_configured: { title: "GA4 reporting is not configured", icon: Settings2, severe: false },
  credential_expired: { title: "GA4 credential has expired", icon: KeyRound, severe: true },
  credential_invalid: { title: "GA4 credential was rejected", icon: KeyRound, severe: true },
  permission_denied: { title: "Google denied access to the GA4 property", icon: ShieldAlert, severe: true },
  provider_error: { title: "Google Analytics is unavailable", icon: CloudOff, severe: false },
};

/** Normalise any response (including HTTP/network errors) into a status payload. */
async function readGA4<T extends { status: string }>(res: PromiseSettledResult<Response>): Promise<T | GA4Failure> {
  if (res.status !== "fulfilled") {
    return {
      status: "provider_error",
      message: "Could not reach the PatientPlex server.",
      action: "Check your connection and press Refresh.",
    };
  }
  const r = res.value;
  let body: unknown = null;
  try {
    body = await r.json();
  } catch {
    body = null;
  }
  if (r.ok && body && typeof body === "object" && "status" in body) {
    return body as T | GA4Failure;
  }
  return {
    status: "provider_error",
    message: `The PatientPlex server returned HTTP ${r.status}.`,
    action: "Press Refresh to try again.",
  };
}

function formatMoney(amount: number, currency?: string | null) {
  try {
    return new Intl.NumberFormat("en-IN", {
      style: "currency",
      currency: currency || "INR",
      maximumFractionDigits: 0,
    }).format(amount);
  } catch {
    return amount.toLocaleString();
  }
}

function StatusBanner({ failure, onRetry }: { failure: GA4Failure; onRetry: () => void }) {
  const copy = STATE_COPY[failure.status] ?? STATE_COPY.provider_error;
  const Icon = copy.icon;
  const severe = copy.severe;
  return (
    <div
      role="alert"
      className={`rounded-xl p-4 flex items-start gap-3 border ${
        severe ? "bg-red-50 border-red-200" : "bg-amber-50 border-amber-200"
      }`}
    >
      <Icon className={`w-5 h-5 shrink-0 mt-0.5 ${severe ? "text-red-600" : "text-amber-600"}`} />
      <div className="space-y-1.5 min-w-0">
        <p className={`text-sm font-semibold ${severe ? "text-red-900" : "text-amber-900"}`}>{copy.title}</p>
        {failure.message && (
          <p className={`text-sm ${severe ? "text-red-800" : "text-amber-800"}`}>{failure.message}</p>
        )}
        {failure.missing && failure.missing.length > 0 && (
          <p className="text-sm text-slate-700">
            Missing setting{failure.missing.length > 1 ? "s" : ""}:{" "}
            {failure.missing.map((name) => (
              <code key={name} className="mx-0.5 px-1.5 py-0.5 rounded bg-white border border-slate-200 text-xs">
                {name}
              </code>
            ))}
          </p>
        )}
        {failure.action && (
          <p className="text-sm text-slate-700">
            <span className="font-medium">How to fix: </span>
            {failure.action}
          </p>
        )}
        <p className="text-xs text-slate-500">
          These settings are managed on the server by your PatientPlex administrator. No figures are shown until
          Google returns real data.
        </p>
        <button
          onClick={onRetry}
          className="mt-1 inline-flex items-center gap-1.5 text-sm font-medium text-slate-700 underline"
        >
          <RefreshCw className="w-3.5 h-3.5" /> Check again
        </button>
      </div>
    </div>
  );
}

export default function GA4AnalyticsPage() {
  const [report, setReport] = useState<GA4Report | null>(null);
  const [realtime, setRealtime] = useState<RealtimeData | null>(null);
  const [loading, setLoading] = useState(true);
  const [dateRange, setDateRange] = useState("30daysAgo");
  const requestId = useRef(0);

  const fetchData = useCallback(async (range: string) => {
    const id = ++requestId.current;
    setLoading(true);
    const [reportRes, realtimeRes] = await Promise.allSettled([
      fetchWithAuth(`/ga4/report?date_range=${encodeURIComponent(range)}`),
      fetchWithAuth("/ga4/realtime"),
    ]);
    const [rep, rt] = await Promise.all([
      readGA4<GA4ReportOk>(reportRes),
      readGA4<RealtimeOk>(realtimeRes),
    ]);
    if (id !== requestId.current) return; // a newer range was selected meanwhile
    // Only accept a report computed for the range that was requested.
    if (rep.status === "ok" && rep.period !== range) {
      setReport({
        status: "provider_error",
        message: "Received a report for a different date range.",
        action: "Press Refresh.",
      });
    } else {
      setReport(rep);
    }
    setRealtime(rt);
    setLoading(false);
  }, []);

  useEffect(() => {
    fetchData(dateRange);
  }, [dateRange, fetchData]);

  const refresh = () => fetchData(dateRange);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <RefreshCw className="w-6 h-6 animate-spin text-emerald-500" />
      </div>
    );
  }

  const ok = report && report.status === "ok" ? report : null;
  const failure = report && report.status !== "ok" ? report : null;
  const funnel = ok?.conversion_funnel;
  const funnelMax = funnel
    ? Math.max(funnel.ad_clicks, funnel.whatsapp_starts, funnel.bookings, funnel.attended, 1)
    : 1;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">GA4 Analytics</h1>
          <p className="text-sm text-slate-500 mt-1">Google Analytics 4 — track your full patient acquisition funnel</p>
        </div>
        <div className="flex items-center gap-3">
          <select
            value={dateRange}
            onChange={(e) => setDateRange(e.target.value)}
            className="border border-slate-200 rounded-lg px-3 py-2 text-sm"
            aria-label="Date range"
          >
            <option value="7daysAgo">Last 7 days</option>
            <option value="30daysAgo">Last 30 days</option>
            <option value="90daysAgo">Last 90 days</option>
          </select>
          <button
            onClick={refresh}
            className="flex items-center gap-2 px-4 py-2 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition text-sm font-medium"
          >
            <RefreshCw className="w-4 h-4" /> Refresh
          </button>
        </div>
      </div>

      {failure && <StatusBanner failure={failure} onRetry={refresh} />}

      {ok && !ok.has_data && (
        <div className="bg-slate-50 border border-slate-200 rounded-xl p-4 text-sm text-slate-700">
          GA4 is connected, and Google reported <strong>no visits</strong> for this period. The zeros below are real.
        </div>
      )}

      {/* Realtime badge — only when Google actually answered */}
      {ok && realtime && realtime.status === "ok" && (
        <div className="bg-white rounded-xl border border-slate-200 p-4 flex items-center gap-3">
          <div className="w-2.5 h-2.5 rounded-full bg-green-500 animate-pulse" />
          <span className="text-sm text-slate-600">
            <strong className="text-slate-900">{realtime.active_users}</strong> active users in the last 30 minutes
          </span>
        </div>
      )}

      {/* Key Metrics */}
      {ok && (
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
          {[
            { label: "Active Users", value: ok.metrics.active_users.toLocaleString(), icon: Users },
            { label: "Sessions", value: ok.metrics.sessions.toLocaleString(), icon: Globe },
            { label: "Key Events", value: ok.metrics.conversions.toLocaleString(), icon: TrendingUp },
            { label: "Revenue", value: formatMoney(ok.metrics.total_revenue, ok.currency_code), icon: ArrowUpRight },
            { label: "Avg Duration", value: ok.metrics.avg_session_duration, icon: LineChart },
            { label: "Bounce Rate", value: ok.metrics.bounce_rate, icon: MousePointerClick },
          ].map((stat) => (
            <div key={stat.label} className="bg-white rounded-xl border border-slate-200 p-4">
              <div className="text-xs text-slate-500 mb-1 flex items-center gap-1.5">
                <stat.icon className="w-3.5 h-3.5" /> {stat.label}
              </div>
              <div className="text-xl font-bold text-slate-900">{stat.value}</div>
            </div>
          ))}
        </div>
      )}

      {ok && funnel && (
        <div className="grid md:grid-cols-2 gap-4">
          {/* Conversion Funnel (server-side events sent by PatientPlex) */}
          <div className="bg-white rounded-xl border border-slate-200 p-6">
            <h3 className="font-semibold text-slate-900 mb-4 flex items-center gap-2">
              <TrendingUp className="w-4 h-4 text-emerald-600" />
              Patient Conversion Funnel
            </h3>
            <div className="space-y-3">
              {[
                { stage: "Ad Clicks", value: funnel.ad_clicks, color: "bg-blue-500" },
                { stage: "WhatsApp Starts", value: funnel.whatsapp_starts, color: "bg-emerald-500" },
                { stage: "Bookings", value: funnel.bookings, color: "bg-purple-500" },
                { stage: "Attended", value: funnel.attended, color: "bg-green-500" },
              ].map((step) => {
                const pct = ((step.value / funnelMax) * 100).toFixed(0);
                return (
                  <div key={step.stage}>
                    <div className="flex items-center justify-between text-sm mb-1">
                      <span className="text-slate-600">{step.stage}</span>
                      <span className="font-medium">{step.value.toLocaleString()}</span>
                    </div>
                    <div className="w-full h-2 bg-slate-100 rounded-full overflow-hidden">
                      <div className={`h-full ${step.color} rounded-full transition-all`} style={{ width: `${pct}%` }} />
                    </div>
                  </div>
                );
              })}
              <div className="pt-2 border-t border-slate-100 flex items-center justify-between text-sm">
                <span className="text-slate-600 font-medium">Ad click → attended</span>
                <span className="font-bold text-emerald-600 text-lg">{funnel.conversion_rate ?? "—"}</span>
              </div>
            </div>
          </div>

          {/* Top Sources */}
          <div className="bg-white rounded-xl border border-slate-200 p-6">
            <h3 className="font-semibold text-slate-900 mb-4 flex items-center gap-2">
              <BarChart3 className="w-4 h-4 text-blue-600" />
              Top Traffic Sources
            </h3>
            {ok.top_sources.length === 0 ? (
              <p className="text-sm text-slate-500">No sessions recorded in this period.</p>
            ) : (
              <div className="space-y-2">
                {ok.top_sources.map((src) => (
                  <div key={src.source} className="flex items-center justify-between py-2 border-b border-slate-50 last:border-0">
                    <div>
                      <div className="text-sm font-medium text-slate-900">{src.source}</div>
                      <div className="text-xs text-slate-500">{src.users.toLocaleString()} users</div>
                    </div>
                    <div className="text-right">
                      <div className="text-sm font-medium text-emerald-600">{src.conversions} key events</div>
                      <div className="text-xs text-slate-500">
                        {src.users ? `${((src.conversions / src.users) * 100).toFixed(1)}% rate` : "—"}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Top Pages */}
      {ok && (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <h3 className="font-semibold text-slate-900 mb-4">Top Pages</h3>
          {ok.top_pages.length === 0 ? (
            <p className="text-sm text-slate-500">No page views recorded in this period.</p>
          ) : (
            <div className="space-y-2">
              {ok.top_pages.map((page) => (
                <div key={page.page} className="flex items-center justify-between py-2 border-b border-slate-50 last:border-0 gap-3">
                  <span className="text-sm text-slate-700 font-mono truncate">{page.page}</span>
                  <span className="text-sm font-medium text-slate-900 shrink-0">{page.views.toLocaleString()} views</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
