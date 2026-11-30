"use client";

import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Phone, RefreshCw } from "lucide-react";
import { getWhatsAppDeliveries, type WhatsAppDelivery } from "@/lib/api";

const PURPOSE_LABEL: Record<string, string> = {
  confirmation: "Booking confirmation",
  reminder_24h: "24h reminder",
  reminder_2h: "2h reminder",
  feedback: "Feedback request",
  cancellation: "Cancellation notice",
  ai_reply: "AI receptionist reply",
};

const STATUS_LABEL: Record<string, string> = {
  failed: "Failed (reported by WhatsApp)",
  rejected: "Not accepted by WhatsApp",
  unknown: "Outcome unknown",
};

/** Patient messages WhatsApp did not deliver, so staff can take over. */
export default function DeliveryProblems() {
  const [items, setItems] = useState<WhatsAppDelivery[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await getWhatsAppDeliveries(true);
      setItems(data.deliveries || []);
    } catch (err: unknown) {
      setItems(null);
      setError(err instanceof Error ? err.message : "Could not load delivery status");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  return (
    <section id="delivery-problems" className="bg-white border border-slate-200 rounded-xl p-4 mb-4" aria-live="polite">
      <div className="flex items-center justify-between gap-2 mb-2">
        <h2 className="text-sm font-semibold text-slate-800 flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 text-amber-500" /> WhatsApp delivery problems
        </h2>
        <button
          type="button"
          onClick={() => void load()}
          className="text-xs text-slate-500 hover:text-slate-800 flex items-center gap-1"
          disabled={loading}
        >
          <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin" : ""}`} /> Refresh
        </button>
      </div>
      {loading && items === null && <p className="text-xs text-slate-400">Loading delivery status…</p>}
      {error && <p className="text-xs text-red-600">Delivery status unavailable: {error}</p>}
      {!loading && !error && items && items.length === 0 && (
        <p className="text-xs text-emerald-700 flex items-center gap-1">
          <CheckCircle2 className="w-3 h-3" /> No failed patient messages.
        </p>
      )}
      {items && items.length > 0 && (
        <ul className="divide-y divide-slate-100">
          {items.map((d) => (
            <li key={d.id} className="py-2 flex flex-col sm:flex-row sm:items-center sm:justify-between gap-1">
              <div className="min-w-0">
                <p className="text-sm text-slate-800 truncate">
                  {d.appointment?.patient_name || `Patient …${d.recipient_last4 || "????"}`}
                  <span className="text-slate-400"> · {PURPOSE_LABEL[d.purpose] || d.purpose}</span>
                </p>
                <p className="text-xs text-red-600">
                  {STATUS_LABEL[d.status] || d.status}
                  {d.error_detail ? ` — ${d.error_detail}` : ""}
                </p>
                {d.appointment?.date && (
                  <p className="text-xs text-slate-400">
                    Appointment {d.appointment.date} {d.appointment.time || ""}
                  </p>
                )}
              </div>
              {d.appointment?.patient_phone && (
                <a
                  href={`tel:${d.appointment.patient_phone}`}
                  className="text-xs inline-flex items-center gap-1 text-teal-700 hover:underline shrink-0"
                >
                  <Phone className="w-3 h-3" /> Call {d.appointment.patient_phone}
                </a>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
