"use client";

import { useState, useEffect, useCallback, useRef } from "react";
import Link from "next/link";
import {
  ArrowLeft, Phone, PhoneIncoming, PhoneOutgoing, PhoneMissed,
  Loader2, Filter, MessageCircle, Clock, AlertTriangle,
} from "lucide-react";
import { getCallStats, getCallLogs } from "@/lib/api";

interface CallLog {
  id: string;
  caller_phone: string;
  direction: string;
  status: string;
  duration_seconds: number;
  recording_url: string | null;
  whatsapp_followup_sent: boolean;
  started_at: string;
  created_at: string;
}

interface CallStats {
  period_days: number;
  period_start: string;
  period_end: string;
  timezone: string;
  total_calls: number;
  answered: number;
  missed: number;
  whatsapp_followup_sent: number;
  followup_rate: number | null;
  answer_rate: number | null;
}

// Must match the backend CallStatus enum; an unknown value is rejected (422).
const STATUS_OPTIONS = ["ALL", "ANSWERED", "MISSED", "WHATSAPP_TRIGGERED", "BUSY", "VOICEMAIL", "FAILED"];
const STATUS_LABELS: Record<string, string> = {
  ALL: "All",
  WHATSAPP_TRIGGERED: "Missed · WhatsApp sent",
};
const STATS_DAYS = 30;

function maskPhone(phone: string): string {
  if (!phone || phone.length < 4) return phone;
  return phone.slice(0, -4).replace(/\d/g, "*") + phone.slice(-4);
}

function formatDuration(seconds: number): string {
  if (!seconds || seconds === 0) return "-";
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return m > 0 ? `${m}m ${s}s` : `${s}s`;
}

function formatTime(iso: string): string {
  const d = new Date(iso);
  return d.toLocaleString("en-IN", {
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export default function CallsPage() {
  const [logs, setLogs] = useState<CallLog[]>([]);
  const [stats, setStats] = useState<CallStats | null>(null);
  const [loading, setLoading] = useState(true);
  const [filter, setFilter] = useState("ALL");
  const [logsError, setLogsError] = useState(false);
  const [statsError, setStatsError] = useState(false);
  const seq = useRef(0);

  const load = useCallback(async (status: string) => {
    const mine = ++seq.current;
    setLoading(true);
    const [logsData, statsData] = await Promise.allSettled([
      getCallLogs(status),
      getCallStats(STATS_DAYS),
    ]);
    if (mine !== seq.current) return;
    // A failed request clears its section instead of leaving old numbers.
    setLogs(logsData.status === "fulfilled" ? logsData.value.call_logs || [] : []);
    setLogsError(logsData.status === "rejected");
    setStats(statsData.status === "fulfilled" ? statsData.value : null);
    setStatsError(statsData.status === "rejected");
    setLoading(false);
  }, []);

  useEffect(() => { load(filter); }, [filter, load]);

  const statusBadge = (s: string) => {
    const m: Record<string, string> = {
      ANSWERED: "bg-emerald-50 text-emerald-600",
      MISSED: "bg-red-50 text-red-600",
      NO_ANSWER: "bg-amber-50 text-amber-600",
      BUSY: "bg-orange-500/10 text-orange-400",
      COMPLETED: "bg-emerald-50 text-emerald-600",
      FAILED: "bg-red-50 text-red-600",
    };
    return m[s] || "bg-slate-50 text-slate-500";
  };

  const DirectionIcon = ({ direction }: { direction: string }) => {
    if (direction === "OUTBOUND") return <PhoneOutgoing className="w-4 h-4 text-cyan-600" />;
    return <PhoneIncoming className="w-4 h-4 text-emerald-600" />;
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-3">
        <h1 className="text-lg font-bold text-slate-900">Call Log</h1>
      </div>

      {/* Stats Row */}
      {(statsError || logsError) && (
        <div role="alert" className="flex items-center gap-3 p-3 rounded-xl border border-red-200 bg-red-50 text-sm text-red-800">
          <AlertTriangle className="w-4 h-4 text-red-600 flex-shrink-0" />
          <span className="flex-1">
            Could not load {statsError && logsError ? "call stats or the call log" : statsError ? "call stats" : "the call log"}.
          </span>
          <button onClick={() => load(filter)} className="text-xs font-medium underline">Retry</button>
        </div>
      )}
      <div>
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          <StatCard label="Total Calls" value={stats?.total_calls} unavailable={statsError} icon={<Phone className="w-4 h-4 text-slate-900" />} />
          <StatCard label="Answered" value={stats?.answered} unavailable={statsError} color="text-emerald-600" icon={<PhoneIncoming className="w-4 h-4 text-emerald-600" />} />
          <StatCard label="Missed" value={stats?.missed} unavailable={statsError} color="text-red-600" icon={<PhoneMissed className="w-4 h-4 text-red-600" />} />
          <StatCard label="WhatsApp follow-up sent" value={stats?.whatsapp_followup_sent} unavailable={statsError} color="text-cyan-600" icon={<MessageCircle className="w-4 h-4 text-cyan-600" />} />
        </div>
        <p className="text-[11px] text-slate-400 mt-1.5">
          {stats
            ? `Last ${stats.period_days} days (${stats.period_start} → ${stats.period_end}, ${stats.timezone}). Follow-up sent to missed callers; not a confirmed booking.`
            : `Last ${STATS_DAYS} days`}
        </p>
      </div>

      {/* Filter */}
      <div className="flex items-center gap-2 flex-wrap">
        <Filter className="w-4 h-4 text-slate-600" />
        {STATUS_OPTIONS.map((s) => (
          <button key={s} onClick={() => setFilter(s)}
            className={`px-3 py-1 rounded-full text-xs font-medium transition-colors ${
              filter === s ? "bg-emerald-600 text-white" : "bg-slate-50 text-slate-500 border border-slate-200 hover:border-slate-300"
            }`}>
            {STATUS_LABELS[s] || s.replace(/_/g, " ")}
          </button>
        ))}
      </div>

      {/* Call Log List */}
      {loading ? (
        <div className="flex justify-center py-12">
          <Loader2 className="w-6 h-6 animate-spin text-emerald-600" />
        </div>
      ) : logsError ? null : logs.length === 0 ? (
        <div className="bg-white rounded-xl p-8 text-center border border-slate-200">
          <Phone className="w-10 h-10 text-slate-600 mx-auto mb-2" />
          <p className="text-slate-500">No calls found.</p>
        </div>
      ) : (
        <div className="space-y-3">
          {logs.map((cl) => (
            <div key={cl.id} className="bg-white rounded-xl border border-slate-200 p-4 hover:border-slate-200 transition-colors">
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="flex items-start gap-3">
                  <div className="p-2 bg-slate-50 rounded-lg">
                    <DirectionIcon direction={cl.direction} />
                  </div>
                  <div>
                    <div className="font-medium text-slate-900">{maskPhone(cl.caller_phone)}</div>
                    <div className="text-xs text-slate-600 mt-0.5 flex items-center gap-2 flex-wrap">
                      <span className="capitalize">{cl.direction.toLowerCase()}</span>
                      <span>·</span>
                      <span className="flex items-center gap-1">
                        <Clock className="w-3 h-3" /> {formatDuration(cl.duration_seconds)}
                      </span>
                      <span>·</span>
                      <span>{formatTime(cl.started_at)}</span>
                    </div>
                    <div className="flex items-center gap-2 mt-1.5">
                      <span className={`inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium ${statusBadge(cl.status)}`}>
                        {cl.status.replace("_", " ")}
                      </span>
                      {cl.whatsapp_followup_sent && (
                        <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-xs font-medium bg-cyan-50 text-cyan-600">
                          <MessageCircle className="w-3 h-3" /> WhatsApp sent
                        </span>
                      )}
                    </div>
                  </div>
                </div>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function StatCard({ label, value, color, icon, unavailable }: {
  label: string; value: number | undefined; color?: string; icon?: React.ReactNode; unavailable?: boolean;
}) {
  // "0" is a real zero; "—" means the figure failed to load; "…" while loading.
  const shown = unavailable ? "—" : value === undefined ? "…" : value;
  return (
    <div className={`bg-white rounded-xl p-3 border text-center ${unavailable ? "border-dashed border-slate-300" : "border-slate-200"}`}>
      {icon && <div className="flex justify-center mb-1">{icon}</div>}
      <div className="text-xs text-slate-600">{label}</div>
      <div className={`text-xl font-bold ${unavailable ? "text-slate-400" : color || "text-slate-900"}`}>{shown}</div>
    </div>
  );
}
