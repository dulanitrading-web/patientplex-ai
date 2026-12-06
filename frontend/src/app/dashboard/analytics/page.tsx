"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import Link from "next/link";
import {
  Loader2,
  TrendingUp,
  Users,
  Calendar,
  CheckCircle2,
  IndianRupee,
  Target,
  BarChart3,
  ArrowRight,
  Megaphone,
  MessageCircle,
  Footprints,
  Globe,
  Info,
  LinkIcon,
  AlertCircle,
} from "lucide-react";
import {
  getConversionFunnel,
  getConversionAttribution,
  getCampaignOverview,
  getAppointmentStats,
  getLeadStats,
  getROIReport,
} from "@/lib/api";

/* Range-scoped data (all re-fetched whenever the selected range changes). */

interface FunnelStage {
  stage: string;
  count: number;
  conversion_rate: number | null;
}

interface ChannelRow {
  channel: string;
  count: number;
  percentage: number;
}

/* Shapes returned by the backend. */

interface FunnelResponse {
  period_days: number;
  funnel: { stage: string; count: number; conversion_rate: number | null }[];
  total_stages_tracked: number;
}

interface AttributionResponse {
  period_days: number;
  by_channel: Record<string, Record<string, number>>;
}

interface LeadStatsResponse {
  period: string;
  total_leads: number;
}

interface CampaignOverview {
  scope?: "lifetime";
  total_campaigns: number;
  active_campaigns: number;
  total_spend: number;
  total_clicks: number;
  total_impressions: number;
  total_conversions: number;
  avg_cpc: number;
  avg_ctr: number;
  cost_per_conversion: number;
}

interface AppointmentStats {
  period_days: number;
  total_booked: number;
  attended: number;
  no_show: number;
  cancelled: number;
  upcoming: number;
  attendance_rate: number | null;
  by_treatment: Record<string, number>;
}

interface ROIChannel {
  channel: string;
  label: string;
  connected: boolean;
  last_sync: string | null;
  spend_inr: number | null;
  leads: number | null;
  bookings: number | null;
  visits: number | null;
  revenue_inr: number | null;
  roi_percent: number | null;
  cost_per_lead_inr: number | null;
  cost_per_booking_inr: number | null;
  source_note: string;
}

interface ROITotals {
  total_spend_inr: number;
  total_leads: number;
  total_bookings: number;
  total_visits: number;
  total_revenue_inr: number;
  overall_roi_percent: number | null;
}

interface ROIReport {
  period: { start: string; end: string; label: string };
  channels: ROIChannel[];
  totals: ROITotals;
  data_source: string;
  last_updated: string;
}

const PERIOD_OPTIONS = [
  { label: "7d", days: 7 },
  { label: "14d", days: 14 },
  { label: "30d", days: 30 },
  { label: "90d", days: 90 },
];

// Funnel stages shown on this page, in order, from ConversionEvent rows.
const FUNNEL_DISPLAY: { key: string; label: string }[] = [
  { key: "AD_CLICK", label: "Ad Clicks" },
  { key: "WHATSAPP_STARTED", label: "Enquiries (WhatsApp)" },
  { key: "BOOKING_CONFIRMED", label: "Booked" },
  { key: "PATIENT_ATTENDED", label: "Attended" },
];

// Attribution counts booked patients per channel.
const ATTRIBUTION_STAGE = "BOOKING_CONFIRMED";

function toFunnelStages(res: FunnelResponse | null): FunnelStage[] | null {
  if (!res || !Array.isArray(res.funnel) || res.total_stages_tracked === 0) return null;
  const byStage = new Map(res.funnel.map((s) => [s.stage, s.count]));
  let prev: number | null = null;
  return FUNNEL_DISPLAY.map(({ key, label }) => {
    const count = byStage.get(key) ?? 0;
    const rate: number | null = prev && prev > 0 ? Math.round((count / prev) * 1000) / 10 : null;
    prev = count;
    return { stage: label, count, conversion_rate: rate };
  });
}

function toChannels(res: AttributionResponse | null): ChannelRow[] {
  if (!res || !res.by_channel) return [];
  const rows = Object.entries(res.by_channel)
    .map(([channel, stages]) => ({ channel, count: stages[ATTRIBUTION_STAGE] ?? 0 }))
    .filter((r) => r.count > 0);
  const total = rows.reduce((sum, r) => sum + r.count, 0);
  return rows
    .map((r) => ({ ...r, percentage: total ? Math.round((r.count / total) * 1000) / 10 : 0 }))
    .sort((a, b) => b.count - a.count);
}

/** Resolve a settled request to its value only when it is a real payload for this range. */
function valueOf<T>(r: PromiseSettledResult<unknown>, isValid: (v: T) => boolean): T | null {
  if (r.status !== "fulfilled" || !r.value || typeof r.value !== "object") return null;
  const v = r.value as T;
  return isValid(v) ? v : null;
}

export default function AnalyticsPage() {
  const [days, setDays] = useState(30);
  const [loading, setLoading] = useState(true);
  const [funnel, setFunnel] = useState<FunnelStage[] | null>(null);
  const [channels, setChannels] = useState<ChannelRow[]>([]);
  const [campaigns, setCampaigns] = useState<CampaignOverview | null>(null);
  const [appointments, setAppointments] = useState<AppointmentStats | null>(null);
  const [leads, setLeads] = useState<LeadStatsResponse | null>(null);
  const [roiReport, setRoiReport] = useState<ROIReport | null>(null);
  const requestId = useRef(0);

  const loadAnalytics = useCallback(async (rangeDays: number) => {
    const id = ++requestId.current;
    setLoading(true);
    const period = `${rangeDays}d`;
    const [funnelRes, attrRes, campRes, apptRes, leadRes, roiRes] = await Promise.allSettled([
      getConversionFunnel(rangeDays),
      getConversionAttribution(rangeDays),
      getCampaignOverview(),
      getAppointmentStats(rangeDays),
      getLeadStats(period),
      getROIReport(period),
    ]);
    // A slower response for a previous range must not overwrite the current one.
    if (id !== requestId.current) return;

    // Every range-scoped value is replaced (or cleared) on each load so a
    // failed request never leaves the previous range's numbers on screen.
    setFunnel(toFunnelStages(valueOf<FunnelResponse>(funnelRes, (v) => v.period_days === rangeDays)));
    setChannels(toChannels(valueOf<AttributionResponse>(attrRes, (v) => v.period_days === rangeDays)));
    setAppointments(valueOf<AppointmentStats>(apptRes, (v) => v.period_days === rangeDays));
    setLeads(valueOf<LeadStatsResponse>(leadRes, (v) => v.period === period));
    setCampaigns(valueOf<CampaignOverview>(campRes, (v) => typeof v.total_campaigns === "number"));
    setRoiReport(valueOf<ROIReport>(roiRes, (v) => !!v.period && Array.isArray(v.channels)));
    setLoading(false);
  }, []);

  useEffect(() => {
    loadAnalytics(days);
  }, [days, loadAnalytics]);

  if (loading) {
    return (
      <div className="flex items-center justify-center py-20">
        <Loader2 className="w-8 h-8 animate-spin text-emerald-500" />
      </div>
    );
  }

  // Range-scoped KPIs (CRM leads + appointments in the selected window).
  const totalEnquiries = leads?.total_leads ?? null;
  const totalBooked = appointments?.total_booked ?? null;
  const totalAttended = appointments?.attended ?? null;

  // Ad-platform totals are cumulative per campaign (no per-day spend is
  // stored), so cost metrics are all-time and never divided by range counts.
  const lifetimeSpend = campaigns?.total_spend ?? 0;
  const lifetimeConversions = campaigns?.total_conversions ?? 0;
  const lifetimeCostPerConversion =
    lifetimeSpend > 0 && lifetimeConversions > 0 ? Math.round(lifetimeSpend / lifetimeConversions) : null;

  const hasData = (totalEnquiries !== null && totalEnquiries > 0) ||
                  (totalBooked !== null && totalBooked > 0) ||
                  (campaigns !== null && campaigns.total_campaigns > 0);

  if (!hasData) {
    return (
      <div className="space-y-6">
        <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
          <div>
            <h1 className="text-xl font-bold text-slate-900">Analytics &amp; ROI</h1>
            <p className="text-sm text-slate-600 mt-0.5">Track your patient acquisition performance</p>
          </div>
        </div>
        <div className="bg-slate-50/80 rounded-2xl border border-slate-200 p-10 text-center max-w-xl mx-auto">
          <BarChart3 className="w-12 h-12 text-slate-300 mx-auto mb-4" />
          <h2 className="text-lg font-semibold text-slate-700 mb-2">Analytics will populate as patients book and visit</h2>
          <p className="text-sm text-slate-500 mb-6">Here is what we will track:</p>
          <div className="grid grid-cols-2 gap-3 text-left max-w-sm mx-auto mb-6">
            <div className="flex items-center gap-2 text-sm text-slate-600">
              <Users className="w-4 h-4 text-violet-500" /> New enquiries
            </div>
            <div className="flex items-center gap-2 text-sm text-slate-600">
              <Calendar className="w-4 h-4 text-emerald-500" /> Appointments booked
            </div>
            <div className="flex items-center gap-2 text-sm text-slate-600">
              <CheckCircle2 className="w-4 h-4 text-green-500" /> Attendance rate
            </div>
            <div className="flex items-center gap-2 text-sm text-slate-600">
              <IndianRupee className="w-4 h-4 text-amber-500" /> Ad spend &amp; ROI
            </div>
          </div>
          <Link
            href="/dashboard/appointments"
            className="inline-flex items-center gap-2 px-5 py-2.5 rounded-xl bg-emerald-500 hover:bg-emerald-600 text-white font-medium text-sm transition-colors shadow-sm"
          >
            <Calendar className="w-4 h-4" /> Log Your First Appointment
          </Link>
        </div>
      </div>
    );
  }

  const funnelStages: FunnelStage[] =
    funnel ||
    [
      { stage: "New leads (CRM)", count: totalEnquiries ?? 0, conversion_rate: null },
      {
        stage: "Booked",
        count: totalBooked ?? 0,
        conversion_rate: totalEnquiries ? Math.round(((totalBooked ?? 0) / totalEnquiries) * 1000) / 10 : null,
      },
      {
        stage: "Attended",
        count: totalAttended ?? 0,
        conversion_rate: totalBooked ? Math.round(((totalAttended ?? 0) / totalBooked) * 1000) / 10 : null,
      },
    ];

  const maxFunnelCount = Math.max(...funnelStages.map((s) => s.count), 1);
  const rangeLabel = `last ${days} days`;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-bold text-slate-900">Analytics &amp; ROI</h1>
          <p className="text-sm text-slate-600 mt-0.5">
            Track your patient acquisition performance ({rangeLabel})
          </p>
        </div>

        {/* Date Range Selector */}
        <div className="flex bg-white border border-slate-200 rounded-lg overflow-hidden">
          {PERIOD_OPTIONS.map((opt) => (
            <button
              key={opt.days}
              onClick={() => setDays(opt.days)}
              aria-pressed={days === opt.days}
              className={`px-4 py-2 text-sm font-medium transition-colors ${
                days === opt.days
                  ? "bg-emerald-600 text-white"
                  : "text-slate-500 hover:bg-slate-100 hover:text-slate-900"
              }`}
            >
              {opt.label}
            </button>
          ))}
        </div>
      </div>

      {/* KPI Row */}
      <div className="grid grid-cols-2 lg:grid-cols-3 xl:grid-cols-5 gap-4">
        <KpiCard
          icon={<Users className="w-5 h-5" />}
          label="New Enquiries"
          value={totalEnquiries !== null ? fmt(totalEnquiries) : "—"}
          sub={totalEnquiries === null ? "Unavailable" : rangeLabel}
          color="violet"
        />
        <KpiCard
          icon={<Calendar className="w-5 h-5" />}
          label="Appointments Booked"
          value={totalBooked !== null ? fmt(totalBooked) : "—"}
          sub={totalBooked === null ? "Unavailable" : rangeLabel}
          color="emerald"
        />
        <KpiCard
          icon={<CheckCircle2 className="w-5 h-5" />}
          label="Attended"
          value={totalAttended !== null ? fmt(totalAttended) : "—"}
          sub={
            appointments?.attendance_rate !== null && appointments?.attendance_rate !== undefined
              ? `${appointments.attendance_rate}% rate`
              : "No completed appointments"
          }
          color="green"
        />
        <KpiCard
          icon={<Target className="w-5 h-5" />}
          label="Cost per Conversion"
          value={lifetimeCostPerConversion !== null ? `₹${fmt(lifetimeCostPerConversion)}` : "—"}
          sub="All time (ad platforms)"
          color="cyan"
        />
        <KpiCard
          icon={<IndianRupee className="w-5 h-5" />}
          label="Ad Spend"
          value={campaigns ? `₹${fmt(lifetimeSpend)}` : "—"}
          sub="All time (ad platforms)"
          color="amber"
        />
      </div>

      {/* ROI Report */}
      <ROISection report={roiReport} rangeLabel={rangeLabel} />

      {/* Funnel + Attribution */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        {/* Conversion Funnel */}
        <div className="bg-white rounded-xl p-5 border border-slate-200">
          <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-5">
            <TrendingUp className="w-5 h-5 text-emerald-600" /> Conversion Funnel
            <span className="text-xs font-normal text-slate-500">{rangeLabel}</span>
          </h3>
          <div className="space-y-4">
            {funnelStages.map((stage, i) => {
              const widthPct = maxFunnelCount > 0 ? Math.max((stage.count / maxFunnelCount) * 100, 4) : 4;
              const colors = ["bg-cyan-500", "bg-violet-500", "bg-emerald-500", "bg-amber-500"];
              return (
                <div key={stage.stage}>
                  <div className="flex justify-between text-sm mb-1.5">
                    <span className="text-slate-700 font-medium">{stage.stage}</span>
                    <span className="text-slate-600">
                      {fmt(stage.count)}
                      {i > 0 && stage.conversion_rate !== null && (
                        <span className="ml-1 text-xs text-slate-600">
                          ({stage.conversion_rate}% conv.)
                        </span>
                      )}
                    </span>
                  </div>
                  <div className="h-8 bg-slate-50 rounded-lg overflow-hidden">
                    <div
                      className={`h-full ${colors[i % colors.length]} rounded-lg flex items-center pl-3 transition-all duration-500`}
                      style={{ width: `${widthPct}%` }}
                    >
                      <span className="text-slate-900 text-xs font-medium whitespace-nowrap">
                        {fmt(stage.count)}
                      </span>
                    </div>
                  </div>
                  {i < funnelStages.length - 1 && (
                    <div className="flex justify-center py-1">
                      <ArrowRight className="w-3 h-3 text-slate-600 rotate-90" />
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>

        {/* Source Attribution */}
        <div className="bg-white rounded-xl p-5 border border-slate-200">
          <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-5">
            <BarChart3 className="w-5 h-5 text-cyan-600" /> Source Attribution
            <span className="text-xs font-normal text-slate-500">bookings, {rangeLabel}</span>
          </h3>
          {channels.length === 0 ? (
            <div className="text-center py-8">
              <BarChart3 className="w-10 h-10 text-slate-700 mx-auto mb-2" />
              <p className="text-slate-600 text-sm">No attributed bookings in this period.</p>
              <p className="text-slate-600 text-xs mt-1">
                Data will appear once campaigns start driving traffic.
              </p>
            </div>
          ) : (
            <div className="space-y-4">
              {channels.map((ch) => {
                const channelColors: Record<string, string> = {
                  google: "bg-cyan-500",
                  meta: "bg-violet-500",
                  whatsapp: "bg-emerald-500",
                  direct: "bg-slate-500",
                  organic: "bg-teal-500",
                  call: "bg-amber-500",
                };
                const color = channelColors[ch.channel.toLowerCase()] || "bg-slate-500";
                return (
                  <div key={ch.channel}>
                    <div className="flex justify-between text-sm mb-1.5">
                      <span className="text-slate-700 font-medium capitalize">{ch.channel}</span>
                      <span className="text-slate-600">
                        {ch.count} <span className="text-xs text-slate-600">({ch.percentage}%)</span>
                      </span>
                    </div>
                    <div className="h-3 bg-slate-50 rounded-full overflow-hidden">
                      <div
                        className={`h-full ${color} rounded-full transition-all duration-500`}
                        style={{ width: `${Math.max(ch.percentage, 2)}%` }}
                      />
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      {/* Campaign Performance */}
      <div className="bg-white rounded-xl p-5 border border-slate-200">
        <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-5">
          <IndianRupee className="w-5 h-5 text-amber-600" /> Campaign Performance Summary
          <span className="text-xs font-normal text-slate-500">all time — not affected by the date range</span>
        </h3>
        {!campaigns || campaigns.total_campaigns === 0 ? (
          <div className="text-center py-8">
            <BarChart3 className="w-10 h-10 text-slate-700 mx-auto mb-2" />
            <p className="text-slate-600 text-sm">No campaigns running yet.</p>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-slate-200">
                  <th className="text-left py-3 px-2 text-slate-600 font-medium">Metric</th>
                  <th className="text-right py-3 px-2 text-slate-600 font-medium">Value</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                <CampaignRow label="Total Spend" value={`₹${fmt(campaigns.total_spend)}`} />
                <CampaignRow label="Impressions" value={fmt(campaigns.total_impressions)} />
                <CampaignRow label="Clicks" value={fmt(campaigns.total_clicks)} />
                <CampaignRow label="CTR" value={`${campaigns.avg_ctr?.toFixed(1) || 0}%`} />
                <CampaignRow label="Avg CPC" value={`₹${campaigns.avg_cpc?.toFixed(1) || 0}`} />
                <CampaignRow label="Conversions" value={fmt(campaigns.total_conversions)} />
                <CampaignRow label="Cost per Conversion" value={`₹${campaigns.cost_per_conversion?.toFixed(0) || 0}`} />
                <CampaignRow label="Active Campaigns" value={`${campaigns.active_campaigns} / ${campaigns.total_campaigns}`} />
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}

/* ---------- ROI Report Section ---------- */

const CHANNEL_ICONS: Record<string, React.ReactNode> = {
  google_ads: <Megaphone className="w-4 h-4" />,
  meta_ads: <Megaphone className="w-4 h-4" />,
  whatsapp: <MessageCircle className="w-4 h-4" />,
  walk_in: <Footprints className="w-4 h-4" />,
  booking_page: <Globe className="w-4 h-4" />,
};

const CHANNEL_COLORS: Record<string, string> = {
  google_ads: "text-cyan-600 bg-cyan-50",
  meta_ads: "text-violet-600 bg-violet-50",
  whatsapp: "text-emerald-600 bg-emerald-50",
  walk_in: "text-slate-600 bg-slate-50",
  booking_page: "text-amber-600 bg-amber-50",
};

function ROISection({ report, rangeLabel }: { report: ROIReport | null; rangeLabel: string }) {
  const [expandedNote, setExpandedNote] = useState<string | null>(null);

  if (!report) {
    return (
      <div className="bg-white rounded-xl p-5 border border-slate-200">
        <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-4">
          <TrendingUp className="w-5 h-5 text-emerald-600" /> ROI by Channel
          <span className="text-xs font-normal text-slate-500">{rangeLabel}</span>
        </h3>
        <div className="text-center py-8">
          <AlertCircle className="w-10 h-10 text-slate-300 mx-auto mb-2" />
          <p className="text-slate-500 text-sm">ROI data could not be loaded.</p>
        </div>
      </div>
    );
  }

  const { channels: roiChannels, totals, period } = report;

  return (
    <div className="bg-white rounded-xl p-5 border border-slate-200">
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-2 mb-5">
        <h3 className="font-semibold text-slate-900 flex items-center gap-2">
          <TrendingUp className="w-5 h-5 text-emerald-600" /> ROI by Channel
        </h3>
        <div className="flex items-center gap-2">
          <span className="text-xs text-slate-500">
            {period.label} ({period.start} to {period.end})
          </span>
          <span className="text-xs text-slate-400">|</span>
          <span className="text-xs text-slate-400">Source: real database rows</span>
        </div>
      </div>

      {/* Desktop table */}
      <div className="hidden md:block overflow-x-auto">
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-slate-200">
              <th className="text-left py-3 px-2 text-slate-600 font-medium">Channel</th>
              <th className="text-right py-3 px-2 text-slate-600 font-medium">Spend</th>
              <th className="text-right py-3 px-2 text-slate-600 font-medium">Leads</th>
              <th className="text-right py-3 px-2 text-slate-600 font-medium">Bookings</th>
              <th className="text-right py-3 px-2 text-slate-600 font-medium">Visits</th>
              <th className="text-right py-3 px-2 text-slate-600 font-medium">Revenue</th>
              <th className="text-right py-3 px-2 text-slate-600 font-medium">ROI</th>
              <th className="text-center py-3 px-2 text-slate-600 font-medium w-10"></th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-100">
            {roiChannels.map((ch) => (
              <tr key={ch.channel} className={`hover:bg-slate-50 ${!ch.connected ? "opacity-60" : ""}`}>
                <td className="py-3 px-2">
                  <div className="flex items-center gap-2">
                    <div className={`p-1 rounded ${CHANNEL_COLORS[ch.channel] || "text-slate-600 bg-slate-50"}`}>
                      {CHANNEL_ICONS[ch.channel] || <LinkIcon className="w-4 h-4" />}
                    </div>
                    <span className="font-medium text-slate-900">{ch.label}</span>
                    {!ch.connected && (
                      <span className="text-xs bg-amber-50 text-amber-700 px-1.5 py-0.5 rounded">
                        Not connected
                      </span>
                    )}
                  </div>
                </td>
                <td className="py-3 px-2 text-right tabular-nums text-slate-700">
                  {ch.spend_inr !== null ? `₹${fmtInr(ch.spend_inr)}` : "—"}
                </td>
                <td className="py-3 px-2 text-right tabular-nums text-slate-700">
                  {ch.leads !== null ? fmtInr(ch.leads) : "—"}
                </td>
                <td className="py-3 px-2 text-right tabular-nums text-slate-700">
                  {ch.bookings !== null ? fmtInr(ch.bookings) : "—"}
                </td>
                <td className="py-3 px-2 text-right tabular-nums text-slate-700">
                  {ch.visits !== null ? fmtInr(ch.visits) : "—"}
                </td>
                <td className="py-3 px-2 text-right tabular-nums text-slate-700">
                  {ch.revenue_inr !== null ? `₹${fmtInr(ch.revenue_inr)}` : "—"}
                </td>
                <td className="py-3 px-2 text-right tabular-nums font-semibold">
                  <ROIBadge value={ch.roi_percent} />
                </td>
                <td className="py-3 px-2 text-center">
                  <button
                    onClick={() => setExpandedNote(expandedNote === ch.channel ? null : ch.channel)}
                    className="text-slate-400 hover:text-slate-600 transition-colors"
                    title={ch.source_note}
                  >
                    <Info className="w-4 h-4" />
                  </button>
                </td>
              </tr>
            ))}
            {/* Totals row */}
            <tr className="bg-slate-50 font-semibold">
              <td className="py-3 px-2 text-slate-900">Total</td>
              <td className="py-3 px-2 text-right tabular-nums text-slate-900">
                {`₹${fmtInr(totals.total_spend_inr)}`}
              </td>
              <td className="py-3 px-2 text-right tabular-nums text-slate-900">
                {fmtInr(totals.total_leads)}
              </td>
              <td className="py-3 px-2 text-right tabular-nums text-slate-900">
                {fmtInr(totals.total_bookings)}
              </td>
              <td className="py-3 px-2 text-right tabular-nums text-slate-900">
                {fmtInr(totals.total_visits)}
              </td>
              <td className="py-3 px-2 text-right tabular-nums text-slate-900">
                {`₹${fmtInr(totals.total_revenue_inr)}`}
              </td>
              <td className="py-3 px-2 text-right tabular-nums">
                <ROIBadge value={totals.overall_roi_percent} />
              </td>
              <td className="py-3 px-2"></td>
            </tr>
          </tbody>
        </table>

        {/* Expanded source note */}
        {expandedNote && (
          <div className="mt-2 p-3 bg-slate-50 rounded-lg border border-slate-200 text-xs text-slate-600">
            <span className="font-medium text-slate-700">Data source: </span>
            {roiChannels.find((c) => c.channel === expandedNote)?.source_note}
          </div>
        )}
      </div>

      {/* Mobile cards */}
      <div className="md:hidden space-y-3">
        {roiChannels.map((ch) => (
          <ROIChannelCard key={ch.channel} channel={ch} />
        ))}
        {/* Mobile totals card */}
        <div className="bg-slate-50 rounded-lg p-4 border border-slate-200">
          <div className="font-semibold text-slate-900 mb-3">Totals</div>
          <div className="grid grid-cols-2 gap-2 text-sm">
            <div>
              <span className="text-slate-500">Spend</span>
              <div className="font-semibold tabular-nums">{`₹${fmtInr(totals.total_spend_inr)}`}</div>
            </div>
            <div>
              <span className="text-slate-500">Revenue</span>
              <div className="font-semibold tabular-nums">{`₹${fmtInr(totals.total_revenue_inr)}`}</div>
            </div>
            <div>
              <span className="text-slate-500">Bookings</span>
              <div className="font-semibold tabular-nums">{fmtInr(totals.total_bookings)}</div>
            </div>
            <div>
              <span className="text-slate-500">ROI</span>
              <div><ROIBadge value={totals.overall_roi_percent} /></div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function ROIChannelCard({ channel: ch }: { channel: ROIChannel }) {
  const [showNote, setShowNote] = useState(false);

  return (
    <div className={`rounded-lg p-4 border ${ch.connected ? "bg-white border-slate-200" : "bg-slate-50 border-slate-200"}`}>
      <div className="flex items-center justify-between mb-3">
        <div className="flex items-center gap-2">
          <div className={`p-1 rounded ${CHANNEL_COLORS[ch.channel] || "text-slate-600 bg-slate-50"}`}>
            {CHANNEL_ICONS[ch.channel] || <LinkIcon className="w-4 h-4" />}
          </div>
          <span className="font-medium text-slate-900 text-sm">{ch.label}</span>
        </div>
        {!ch.connected ? (
          <span className="text-xs bg-amber-50 text-amber-700 px-1.5 py-0.5 rounded">Not connected</span>
        ) : (
          <ROIBadge value={ch.roi_percent} />
        )}
      </div>

      {ch.connected ? (
        <div className="grid grid-cols-3 gap-2 text-xs">
          <div>
            <span className="text-slate-500">Spend</span>
            <div className="font-semibold tabular-nums">{ch.spend_inr !== null ? `₹${fmtInr(ch.spend_inr)}` : "—"}</div>
          </div>
          <div>
            <span className="text-slate-500">Leads</span>
            <div className="font-semibold tabular-nums">{ch.leads !== null ? fmtInr(ch.leads) : "—"}</div>
          </div>
          <div>
            <span className="text-slate-500">Bookings</span>
            <div className="font-semibold tabular-nums">{ch.bookings !== null ? fmtInr(ch.bookings) : "—"}</div>
          </div>
          <div>
            <span className="text-slate-500">Visits</span>
            <div className="font-semibold tabular-nums">{ch.visits !== null ? fmtInr(ch.visits) : "—"}</div>
          </div>
          <div>
            <span className="text-slate-500">Revenue</span>
            <div className="font-semibold tabular-nums">{ch.revenue_inr !== null ? `₹${fmtInr(ch.revenue_inr)}` : "—"}</div>
          </div>
          <div>
            <span className="text-slate-500">CPL</span>
            <div className="font-semibold tabular-nums">{ch.cost_per_lead_inr !== null ? `₹${fmtInr(ch.cost_per_lead_inr)}` : "—"}</div>
          </div>
        </div>
      ) : (
        <p className="text-xs text-slate-500">{ch.source_note}</p>
      )}

      {ch.connected && (
        <button
          onClick={() => setShowNote(!showNote)}
          className="mt-2 text-xs text-slate-400 hover:text-slate-600 flex items-center gap-1"
        >
          <Info className="w-3 h-3" /> {showNote ? "Hide" : "Show"} data source
        </button>
      )}
      {showNote && (
        <p className="mt-1 text-xs text-slate-500 bg-slate-50 rounded p-2">{ch.source_note}</p>
      )}
    </div>
  );
}

function ROIBadge({ value }: { value: number | null }) {
  if (value === null || value === undefined) {
    return <span className="text-slate-400">{"—"}</span>;
  }
  const isPositive = value >= 0;
  return (
    <span
      className={`inline-flex items-center px-1.5 py-0.5 rounded text-xs font-semibold tabular-nums ${
        isPositive ? "bg-emerald-50 text-emerald-700" : "bg-rose-50 text-rose-700"
      }`}
    >
      {isPositive ? "+" : ""}{value.toFixed(1)}%
    </span>
  );
}

/* ---------- Sub-components ---------- */

function KpiCard({
  icon,
  label,
  value,
  sub,
  color,
}: {
  icon: React.ReactNode;
  label: string;
  value: string;
  sub?: string;
  color: string;
}) {
  const cm: Record<string, string> = {
    cyan: "bg-cyan-50 text-cyan-600",
    green: "bg-green-500/10 text-green-400",
    violet: "bg-violet-50 text-violet-600",
    emerald: "bg-emerald-50 text-emerald-600",
    amber: "bg-amber-50 text-amber-600",
    rose: "bg-rose-50 text-rose-600",
  };
  return (
    <div className="bg-white rounded-xl p-4 border border-slate-200">
      <div className="flex items-center gap-2 mb-2">
        <div className={`p-1.5 rounded-lg ${cm[color] || cm.cyan}`}>{icon}</div>
        <span className="text-xs text-slate-600">{label}</span>
      </div>
      <div className="text-2xl font-bold text-slate-900 tabular-nums">{value}</div>
      {sub && <div className="text-xs text-slate-600 mt-1">{sub}</div>}
    </div>
  );
}

function CampaignRow({ label, value }: { label: string; value: string }) {
  return (
    <tr className="hover:bg-slate-50">
      <td className="py-2.5 px-2 text-slate-500">{label}</td>
      <td className="py-2.5 px-2 text-right font-semibold text-slate-900 tabular-nums">{value}</td>
    </tr>
  );
}

/** Format a number with Indian locale conventions. */
function fmtInr(n: number): string {
  if (n >= 10000000) return (n / 10000000).toFixed(1) + " Cr";
  if (n >= 100000) return (n / 100000).toFixed(1) + " L";
  return n.toLocaleString("en-IN");
}

function fmt(n: number): string {
  if (n >= 100000) return (n / 100000).toFixed(1) + "L";
  if (n >= 1000) return (n / 1000).toFixed(1) + "K";
  return n.toString();
}
