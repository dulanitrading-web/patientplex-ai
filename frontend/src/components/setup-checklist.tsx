"use client";

import { useState, useEffect } from "react";
import Link from "next/link";
import { motion } from "framer-motion";
import {
  CheckCircle2, ArrowRight, X, Zap, Users,
  Calendar, MessageCircle, Stethoscope, Loader2,
} from "lucide-react";

interface SetupStatus {
  account_created: boolean;
  profile_completed: boolean;
  whatsapp_connected: boolean;
  calendar_connected: boolean;
  treatments_added: boolean;
  staff_added: boolean;
  completed_steps: number;
  total_steps: number;
}

export default function SetupChecklist() {
  const [status, setStatus] = useState<SetupStatus | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    // Check localStorage for dismissal
    try {
      if (localStorage.getItem("pp_setup_checklist_dismissed") === "true") {
        setDismissed(true);
        setLoading(false);
        return;
      }
    } catch { /* localStorage unavailable */ }

    // Fetch setup status
    import("@/lib/api").then(({ fetchWithAuth }) => {
      fetchWithAuth("/onboarding/setup-status")
        .then((res) => res.json())
        .then((data) => {
          setStatus(data);
          setLoading(false);
        })
        .catch(() => setLoading(false));
    });
  }, []);

  function handleDismiss() {
    setDismissed(true);
    try {
      localStorage.setItem("pp_setup_checklist_dismissed", "true");
    } catch { /* localStorage unavailable */ }
  }

  if (loading || dismissed || !status) return null;
  if (status.completed_steps === status.total_steps) return null;

  const steps: {
    key: string;
    title: string;
    subtitle: string;
    icon: React.ReactNode;
    done: boolean;
    href?: string;
  }[] = [
    {
      key: "account_created",
      title: "Create account",
      subtitle: "You're in!",
      icon: <CheckCircle2 className="w-4 h-4" />,
      done: status.account_created,
    },
    {
      key: "profile_completed",
      title: "Complete clinic profile",
      subtitle: "Add your clinic details and specialty",
      icon: <Stethoscope className="w-4 h-4" />,
      done: status.profile_completed,
      href: "/dashboard/settings",
    },
    {
      key: "whatsapp_connected",
      title: "Connect WhatsApp",
      subtitle: "Enable AI receptionist for patient enquiries",
      icon: <MessageCircle className="w-4 h-4" />,
      done: status.whatsapp_connected,
      href: "/dashboard/settings",
    },
    {
      key: "calendar_connected",
      title: "Set up calendar",
      subtitle: "Sync appointments with Google Calendar",
      icon: <Calendar className="w-4 h-4" />,
      done: status.calendar_connected,
      href: "/dashboard/settings",
    },
    {
      key: "treatments_added",
      title: "Add treatments",
      subtitle: "List the services your clinic offers",
      icon: <Stethoscope className="w-4 h-4" />,
      done: status.treatments_added,
      href: "/dashboard/settings",
    },
    {
      key: "staff_added",
      title: "Add staff members",
      subtitle: "Add practitioners to manage appointments",
      icon: <Users className="w-4 h-4" />,
      done: status.staff_added,
      href: "/dashboard/settings#staff",
    },
  ];

  const pct = Math.round((status.completed_steps / status.total_steps) * 100);

  return (
    <motion.div
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.5, delay: 0.1 }}
      className="relative rounded-2xl border border-blue-200/60 bg-gradient-to-r from-blue-50/80 via-white to-violet-50/40 p-6 overflow-hidden shadow-sm"
    >
      <div className="absolute inset-0 bg-[radial-gradient(ellipse_at_right,rgba(59,130,246,0.06),transparent_60%)]" />
      <div className="relative">
        {/* Close button */}
        <button
          onClick={handleDismiss}
          className="absolute top-0 right-0 p-1 text-slate-400 hover:text-slate-600 transition-colors"
          title="Dismiss checklist"
        >
          <X className="w-4 h-4" />
        </button>

        <div className="flex items-center justify-between mb-4 pr-6">
          <div>
            <h2 className="text-lg font-bold text-slate-900 flex items-center gap-2">
              <Zap className="w-5 h-5 text-blue-600" /> Get started with PatientPlex
            </h2>
            <p className="text-sm text-slate-500 mt-0.5">
              {status.completed_steps} of {status.total_steps} steps complete
            </p>
          </div>
          <div className="relative w-12 h-12">
            <svg className="w-12 h-12 -rotate-90" viewBox="0 0 36 36">
              <path
                d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831"
                fill="none"
                stroke="#e2e8f0"
                strokeWidth="3"
              />
              <path
                d="M18 2.0845 a 15.9155 15.9155 0 0 1 0 31.831 a 15.9155 15.9155 0 0 1 0 -31.831"
                fill="none"
                stroke="#3b82f6"
                strokeWidth="3"
                strokeDasharray={`${pct}, 100`}
                strokeLinecap="round"
              />
            </svg>
            <span className="absolute inset-0 flex items-center justify-center text-xs font-bold text-slate-700">
              {pct}%
            </span>
          </div>
        </div>

        {/* Progress bar */}
        <div className="h-1.5 bg-slate-100 rounded-full mb-4 overflow-hidden">
          <div
            className="h-full bg-blue-500 rounded-full transition-all duration-500"
            style={{ width: `${pct}%` }}
          />
        </div>

        <div className="space-y-2">
          {steps.map((step, i) => (
            <div key={step.key} className="flex items-center gap-3">
              {step.done ? (
                <CheckCircle2 className="w-5 h-5 text-blue-500 flex-shrink-0" />
              ) : (
                <span className="w-5 h-5 rounded-full border-2 border-slate-300 flex items-center justify-center text-[10px] font-bold text-slate-400 flex-shrink-0">
                  {i + 1}
                </span>
              )}
              <div className="flex-1 min-w-0">
                {step.href && !step.done ? (
                  <Link href={step.href} className="group/step">
                    <span className="text-sm text-blue-600 hover:text-blue-700 font-medium flex items-center gap-1">
                      {step.title}{" "}
                      <ArrowRight className="w-3 h-3 opacity-0 group-hover/step:opacity-100 transition-opacity" />
                    </span>
                    <span className="text-xs text-slate-400">
                      {step.subtitle}
                    </span>
                  </Link>
                ) : (
                  <div>
                    <span
                      className={`text-sm ${step.done ? "text-slate-400 line-through" : "text-slate-700"}`}
                    >
                      {step.title}
                    </span>
                    {!step.done && (
                      <span className="block text-xs text-slate-400">
                        {step.subtitle}
                      </span>
                    )}
                  </div>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>
    </motion.div>
  );
}
