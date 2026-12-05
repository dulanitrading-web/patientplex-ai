"use client";

import { useState, useEffect } from "react";
import Link from "next/link";
import {
  Users,
  Calendar,
  MessageCircle,
  Sparkles,
  ArrowUpRight,
  Loader2,
} from "lucide-react";

interface UsageMetric {
  used: number;
  limit: number | null;
  unlimited: boolean;
}

interface UsageData {
  patients: UsageMetric;
  appointments_this_month: UsageMetric;
  whatsapp_messages_this_month: UsageMetric;
  ai_conversations_this_month: UsageMetric;
  plan: string;
}

export default function UsageMeters() {
  const [data, setData] = useState<UsageData | null>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    import("@/lib/api").then(({ fetchWithAuth }) => {
      fetchWithAuth("/billing/usage")
        .then((res) => res.json())
        .then((d) => {
          setData(d);
          setLoading(false);
        })
        .catch(() => setLoading(false));
    });
  }, []);

  if (loading) {
    return (
      <div className="bg-white rounded-2xl p-4 border border-slate-100 shadow-sm flex items-center justify-center h-32">
        <Loader2 className="w-5 h-5 animate-spin text-slate-300" />
      </div>
    );
  }

  if (!data) return null;

  const meters: {
    key: string;
    label: string;
    icon: React.ReactNode;
    metric: UsageMetric;
    suffix?: string;
  }[] = [
    {
      key: "patients",
      label: "Patients",
      icon: <Users className="w-3.5 h-3.5" />,
      metric: data.patients,
    },
    {
      key: "appointments_this_month",
      label: "Appointments",
      icon: <Calendar className="w-3.5 h-3.5" />,
      metric: data.appointments_this_month,
      suffix: "this month",
    },
    {
      key: "whatsapp_messages_this_month",
      label: "WhatsApp messages",
      icon: <MessageCircle className="w-3.5 h-3.5" />,
      metric: data.whatsapp_messages_this_month,
      suffix: "this month",
    },
    {
      key: "ai_conversations_this_month",
      label: "AI conversations",
      icon: <Sparkles className="w-3.5 h-3.5" />,
      metric: data.ai_conversations_this_month,
      suffix: "this month",
    },
  ];

  return (
    <div className="bg-white rounded-2xl p-5 border border-slate-100 shadow-sm">
      <div className="flex items-center justify-between mb-4">
        <h3 className="font-semibold text-slate-900 text-sm">Plan Usage</h3>
        <span className="text-xs font-medium text-slate-400 uppercase tracking-wider">
          {data.plan.replace(/_/g, " ")}
        </span>
      </div>
      <div className="space-y-3">
        {meters.map(({ key, label, icon, metric, suffix }) => {
          const pct =
            metric.unlimited || !metric.limit
              ? 0
              : Math.round((metric.used / metric.limit) * 100);
          const barColor =
            pct > 95
              ? "bg-red-500"
              : pct > 80
                ? "bg-amber-500"
                : "bg-emerald-500";
          const showUpgrade =
            !metric.unlimited && metric.limit && pct > 80;

          return (
            <div key={key}>
              <div className="flex items-center justify-between mb-1">
                <span className="text-xs text-slate-500 flex items-center gap-1.5">
                  {icon} {label}{" "}
                  {suffix && (
                    <span className="text-slate-400">({suffix})</span>
                  )}
                </span>
                <span className="text-xs font-medium text-slate-700 tabular-nums">
                  {metric.used.toLocaleString("en-IN")}
                  {metric.unlimited
                    ? ""
                    : ` / ${metric.limit?.toLocaleString("en-IN")}`}
                  {metric.unlimited && (
                    <span className="text-slate-400 ml-1">unlimited</span>
                  )}
                </span>
              </div>
              {!metric.unlimited && metric.limit && (
                <div className="h-1.5 bg-slate-100 rounded-full overflow-hidden">
                  <div
                    className={`h-full ${barColor} rounded-full transition-all duration-500`}
                    style={{ width: `${Math.min(pct, 100)}%` }}
                  />
                </div>
              )}
              {showUpgrade && (
                <Link
                  href="/dashboard/settings#billing"
                  className="inline-flex items-center gap-1 text-[11px] text-amber-600 hover:text-amber-700 font-medium mt-0.5"
                >
                  <ArrowUpRight className="w-3 h-3" /> Upgrade plan
                </Link>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
