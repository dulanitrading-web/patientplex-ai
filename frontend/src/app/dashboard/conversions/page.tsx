"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import Link from "next/link";
import {
  ArrowLeft, TrendingUp, Loader2, BarChart3, MousePointerClick,
  Globe, Phone, MessageCircle, UserCheck, Calendar, CheckCircle2, Users, AlertTriangle,
} from "lucide-react";
import { getConversionFunnel, getConversionAttribution } from "@/lib/api";

interface FunnelStage {
  stage: string;
  count: number;
  conversion_rate: number | null;
}

interface AttributionChannel {
  channel: string;
  ad_clicks: number;
  enquiries: number;
  bookings: number;
  attended: number;
  events: number;
}

const STAGE_LABELS: Record<string, string> = {
  AD_IMPRESSION: "Ad Impressions",
  AD_CLICK: "Ad Click",
  LANDING_PAGE_VIEW: "Landing Page Visit",
  LANDING_PAGE: "Landing Page",
  CALL_ATTEMPTED: "Call Attempted",
  CALL_CONNECTED: "Call Connected",
  CALL_MISSED: "Call Missed",
  WHATSAPP_STARTED: "WhatsApp Started",
  WHATSAPP_ENGAGED: "WhatsApp Engaged",
  SLOT_CHECKED: "Slot Checked",
  SLOT_OFFERED: "Slot Offered",
  BOOKING_CONFIRMED: "Booking Confirmed",
  CONFIRMATION_SENT: "Confirmation Sent",
  REMINDER_24H: "24h Reminder",
  REMINDER_2H: "2h Reminder",
  PATIENT_ATTENDED: "Patient Attended",
  PATIENT_NO_SHOW: "Patient No-Show",
  TREATMENT_ACCEPTED: "Treatment Accepted",
  LEAD_QUALIFIED: "Lead Qualified",
  APPOINTMENT_BOOKED: "Appointment Booked",
  CONFIRMED: "Confirmed",
  ATTENDED: "Attended",
};

const STAGE_ICONS: Record<string, React.ReactNode> = {
  AD_IMPRESSION: <Globe className="w-4 h-4" />,
  AD_CLICK: <MousePointerClick className="w-4 h-4" />,
  LANDING_PAGE_VIEW: <Globe className="w-4 h-4" />,
  LANDING_PAGE: <Globe className="w-4 h-4" />,
  CALL_ATTEMPTED: <Phone className="w-4 h-4" />,
  CALL_CONNECTED: <Phone className="w-4 h-4" />,
  CALL_MISSED: <Phone className="w-4 h-4" />,
  WHATSAPP_STARTED: <MessageCircle className="w-4 h-4" />,
  WHATSAPP_ENGAGED: <MessageCircle className="w-4 h-4" />,
  SLOT_CHECKED: <Calendar className="w-4 h-4" />,
  SLOT_OFFERED: <Calendar className="w-4 h-4" />,
  BOOKING_CONFIRMED: <Calendar className="w-4 h-4" />,
  CONFIRMATION_SENT: <CheckCircle2 className="w-4 h-4" />,
  REMINDER_24H: <CheckCircle2 className="w-4 h-4" />,
  REMINDER_2H: <CheckCircle2 className="w-4 h-4" />,
  PATIENT_ATTENDED: <Users className="w-4 h-4" />,
  PATIENT_NO_SHOW: <Users className="w-4 h-4" />,
  TREATMENT_ACCEPTED: <CheckCircle2 className="w-4 h-4" />,
  LEAD_QUALIFIED: <UserCheck className="w-4 h-4" />,
  APPOINTMENT_BOOKED: <Calendar className="w-4 h-4" />,
  CONFIRMED: <CheckCircle2 className="w-4 h-4" />,
  ATTENDED: <Users className="w-4 h-4" />,
};

const STAGE_COLORS = [
  "bg-cyan-500",
  "bg-cyan-400",
  "bg-violet-500",
  "bg-violet-400",
  "bg-emerald-500",
  "bg-emerald-400",
  "bg-green-500",
  "bg-green-400",
];

const PERIOD_OPTIONS = [
  { label: "7 days", value: 7 },
  { label: "30 days", value: 30 },
  { label: "90 days", value: 90 },
];

const ENQUIRY_STAGES = ["WHATSAPP_STARTED", "CALL_ATTEMPTED"];

function channelLabel(ch: string): string {
  const known: Record<string, string> = {
    google_ads: "Google Ads",
    meta_ads: "Meta Ads",
    whatsapp: "WhatsApp",
    organic: "Organic",
    direct: "Direct",
    call: "Phone call",
  };
  return known[ch] || ch.replace(/_/g, " ");
}

/** Pivot the backend's {channel: {stage: count}} into table rows. */
function toAttributionRows(byChannel: Record<string, Record<string, number>>): AttributionChannel[] {
  return Object.entries(byChannel)
    .map(([channel, stages]) => ({
      channel,
      ad_clicks: stages.AD_CLICK || 0,
      enquiries: ENQUIRY_STAGES.reduce((n, s) => n + (stages[s] || 0), 0),
      bookings: stages.BOOKING_CONFIRMED || 0,
      attended: stages.PATIENT_ATTENDED || 0,
      events: Object.values(stages).reduce((n, c) => n + c, 0),
    }))
    .sort((a, b) => b.events - a.events);
}

type LoadState = "loading" | "ok" | "error";

export default function ConversionsPage() {
  const [funnel, setFunnel] = useState<FunnelStage[]>([]);
  const [attribution, setAttribution] = useState<AttributionChannel[]>([]);
  const [funnelState, setFunnelState] = useState<LoadState>("loading");
  const [attrState, setAttrState] = useState<LoadState>("loading");
  const [period, setPeriod] = useState<{ start: string; end: string; tz: string } | null>(null);
  const [days, setDays] = useState(30);
  const seq = useRef(0);

  const load = useCallback(async (d: number) => {
    const mine = ++seq.current;
    // Never show the previous range's numbers while (or after failing) loading this one.
    setFunnelState("loading");
    setAttrState("loading");
    setFunnel([]);
    setAttribution([]);
    const [funnelData, attrData] = await Promise.allSettled([
      getConversionFunnel(d),
      getConversionAttribution(d),
    ]);
    if (mine !== seq.current) return;
    if (funnelData.status === "fulfilled" && Array.isArray(funnelData.value.funnel)) {
      setFunnel(funnelData.value.funnel);
      setFunnelState("ok");
      setPeriod({
        start: funnelData.value.period_start,
        end: funnelData.value.period_end,
        tz: funnelData.value.timezone,
      });
    } else {
      setFunnelState("error");
    }
    if (attrData.status === "fulfilled" && attrData.value.by_channel) {
      setAttribution(toAttributionRows(attrData.value.by_channel));
      setAttrState("ok");
    } else {
      setAttrState("error");
    }
  }, []);

  useEffect(() => {
    load(days);
  }, [days, load]);

  const tracked = funnel.filter((s) => s.count > 0);
  const maxCount = tracked.length > 0 ? Math.max(...tracked.map((s) => s.count), 1) : 1;

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center gap-3">
        <Link href="/dashboard" className="text-slate-600 hover:text-slate-900 transition-colors">
          <ArrowLeft className="w-5 h-5" />
        </Link>
        <div>
          <h1 className="text-xl font-bold text-slate-900">Tracked Patient Journey</h1>
          <p className="text-xs text-slate-500 mt-0.5">
            Events recorded by PatientPlex (website, WhatsApp, calls, bookings) — not the conversions
            Google/Meta report, which are on the Campaigns page.
          </p>
        </div>
      </div>

      {/* Period Filter */}
      <div className="flex items-center gap-2 flex-wrap">
        <BarChart3 className="w-4 h-4 text-slate-600" />
        {PERIOD_OPTIONS.map((p) => (
          <button key={p.value} onClick={() => setDays(p.value)}
            className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${
              days === p.value
                ? "bg-emerald-600 text-white"
                : "bg-slate-50 text-slate-500 border border-slate-200 hover:bg-slate-100 hover:text-slate-900"
            }`}>
            {p.label}
          </button>
        ))}
        {period && funnelState === "ok" && (
          <span className="text-xs text-slate-400">
            {period.start} → {period.end} ({period.tz})
          </span>
        )}
      </div>

      {(funnelState === "error" || attrState === "error") && (
        <div role="alert" className="flex items-center gap-3 p-3 rounded-xl border border-red-200 bg-red-50 text-sm text-red-800">
          <AlertTriangle className="w-4 h-4 text-red-600 flex-shrink-0" />
          <span className="flex-1">
            Could not load {funnelState === "error" && attrState === "error" ? "the funnel or attribution" : funnelState === "error" ? "the funnel" : "source attribution"}. No figures are shown for that section.
          </span>
          <button onClick={() => load(days)} className="text-xs font-medium underline">Retry</button>
        </div>
      )}

      {funnelState === "loading" ? (
        <div className="flex justify-center py-12">
          <Loader2 className="w-6 h-6 animate-spin text-emerald-500" />
        </div>
      ) : funnelState === "error" ? null : tracked.length === 0 ? (
        <div className="bg-white rounded-xl p-8 text-center border border-slate-200">
          <TrendingUp className="w-10 h-10 text-slate-700 mx-auto mb-2" />
          <p className="text-slate-700 font-medium">0 tracked events in this period</p>
          <p className="text-slate-600 text-xs mt-1">Events appear once patients click, message, call or book.</p>
        </div>
      ) : (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <h2 className="text-sm font-semibold text-slate-900 mb-4">Patient Journey Funnel</h2>
          <div className="space-y-3">
            {tracked.map((stage, i) => {
              const widthPct = Math.max((stage.count / maxCount) * 100, 8);
              return (
                <div key={stage.stage} className="flex items-center gap-3">
                  <div className="w-36 shrink-0 flex items-center gap-2 text-sm text-slate-500">
                    <span className="text-slate-600">{STAGE_ICONS[stage.stage]}</span>
                    <span className="truncate">{STAGE_LABELS[stage.stage] || stage.stage}</span>
                  </div>
                  <div className="flex-1 relative">
                    <div className="h-8 bg-slate-50 rounded-lg w-full absolute" />
                    <div
                      className={`h-8 rounded-lg ${STAGE_COLORS[i % STAGE_COLORS.length]} flex items-center px-3 transition-all duration-500 relative`}
                      style={{ width: `${widthPct}%` }}
                    >
                      <span className="text-slate-900 text-sm font-semibold whitespace-nowrap">
                        {stage.count}
                      </span>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
          <div className="mt-3 text-xs text-slate-600 text-right">
            Event counts per stage; stages with no events are hidden.
          </div>
        </div>
      )}

      {/* Attribution Breakdown — from the source recorded on each event */}
      {attrState === "ok" && attribution.length > 0 && (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <h2 className="text-sm font-semibold text-slate-900 mb-1">Source Attribution</h2>
          <p className="text-xs text-slate-500 mb-4">
            Channel as recorded on each tracked event. Enquiries = WhatsApp chats started + calls attempted.
          </p>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-slate-200">
                  <th className="text-left py-2 pr-4 text-slate-600 font-medium">Channel</th>
                  <th className="text-right py-2 px-3 text-slate-600 font-medium">Ad clicks</th>
                  <th className="text-right py-2 px-3 text-slate-600 font-medium">Enquiries</th>
                  <th className="text-right py-2 px-3 text-slate-600 font-medium">Bookings</th>
                  <th className="text-right py-2 px-3 text-slate-600 font-medium">Attended</th>
                  <th className="text-right py-2 pl-3 text-slate-600 font-medium">All events</th>
                </tr>
              </thead>
              <tbody>
                {attribution.map((ch) => (
                  <tr key={ch.channel} className="border-b border-slate-100 hover:bg-slate-100">
                    <td className="py-2.5 pr-4 font-medium text-slate-900">{channelLabel(ch.channel)}</td>
                    <td className="py-2.5 px-3 text-right text-slate-700 tabular-nums">{ch.ad_clicks}</td>
                    <td className="py-2.5 px-3 text-right text-slate-700 tabular-nums">{ch.enquiries}</td>
                    <td className="py-2.5 px-3 text-right text-slate-700 tabular-nums">{ch.bookings}</td>
                    <td className="py-2.5 px-3 text-right text-slate-700 tabular-nums">{ch.attended}</td>
                    <td className="py-2.5 pl-3 text-right text-slate-500 tabular-nums">{ch.events}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
