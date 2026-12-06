"use client";

import { useState, useEffect } from "react";
import {
  Loader2,
  CreditCard,
  BarChart3,
  Zap,
  Crown,
  Building2,
  CheckCircle2,
  ArrowRight,
  Info,
  AlertTriangle,
  XCircle,
  ExternalLink,
  TestTube2,
} from "lucide-react";
import {
  getSubscription,
  getBillingPlans,
  startTrial,
  getPaymentPlans,
  getPaymentSubscription,
  createSubscription,
  cancelSubscription,
  getPaymentStatus,
} from "@/lib/api";

interface SubscriptionData {
  id?: string;
  plan: string;
  status: string;
  price_inr: number;
  trial_ends_at: string | null;
  current_period_end: string | null;
  conversations_used?: number;
  conversations_limit?: number;
  campaigns_used?: number;
  campaigns_limit?: number;
}

interface PaymentSubscription {
  doctor_id: string;
  status: string;
  plan: string | null;
  plan_name?: string;
  price_inr?: number;
  razorpay_subscription_id?: string;
  current_period_start?: string | null;
  current_period_end?: string | null;
  cancel_at_period_end?: boolean;
  cancelled_at?: string | null;
  grace_period_ends_at?: string | null;
  trial_ends_at?: string | null;
  payments_configured: boolean;
  test_mode?: boolean | null;
}

interface PaymentPlan {
  id: string;
  name: string;
  amount_inr: number;
  description: string;
  tier: string;
}

interface BillingPlan {
  id: string;
  name: string;
  price_inr: number;
  max_conversations: number;
  max_campaigns: number;
  platforms: string[];
  features: string[];
}

export default function BillingPage() {
  const [subscription, setSubscription] = useState<SubscriptionData | null>(null);
  const [paymentSub, setPaymentSub] = useState<PaymentSubscription | null>(null);
  const [billingPlans, setBillingPlans] = useState<BillingPlan[]>([]);
  const [paymentPlans, setPaymentPlans] = useState<PaymentPlan[]>([]);
  const [loading, setLoading] = useState(true);
  const [startingTrial, setStartingTrial] = useState(false);
  const [subscribing, setSubscribing] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const [trialError, setTrialError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [showCancelConfirm, setShowCancelConfirm] = useState(false);
  const [isTestMode, setIsTestMode] = useState(false);
  const [paymentsConfigured, setPaymentsConfigured] = useState(false);

  useEffect(() => {
    async function load() {
      try {
        const results = await Promise.allSettled([
          getSubscription(),
          getBillingPlans(),
          getPaymentSubscription(),
          getPaymentPlans(),
          getPaymentStatus(),
        ]);

        if (results[0].status === "fulfilled") setSubscription(results[0].value.subscription);
        if (results[1].status === "fulfilled") setBillingPlans(results[1].value.plans || []);
        if (results[2].status === "fulfilled") setPaymentSub(results[2].value);
        if (results[3].status === "fulfilled") setPaymentPlans(results[3].value.plans || []);
        if (results[4].status === "fulfilled") {
          const status = results[4].value;
          setPaymentsConfigured(status.payments_configured ?? false);
          setIsTestMode(status.test_mode ?? false);
        }
      } catch {
        /* use defaults */
      } finally {
        setLoading(false);
      }
    }
    load();
  }, []);

  async function handleStartTrial() {
    setStartingTrial(true);
    setTrialError(null);
    try {
      await startTrial();
      const subRes = await getSubscription();
      setSubscription(subRes.subscription);
      const payRes = await getPaymentSubscription();
      setPaymentSub(payRes);
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Could not start trial";
      setTrialError(message);
    } finally {
      setStartingTrial(false);
    }
  }

  async function handleSubscribe(planId: string) {
    setSubscribing(planId);
    setActionError(null);
    try {
      const result = await createSubscription(planId);
      if (result.short_url) {
        // Redirect to Razorpay hosted checkout
        window.location.href = result.short_url;
      } else {
        setActionError("No checkout URL returned. Please try again.");
      }
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Could not create subscription";
      setActionError(message);
    } finally {
      setSubscribing(null);
    }
  }

  async function handleCancel() {
    setCancelling(true);
    setActionError(null);
    try {
      await cancelSubscription();
      // Refresh subscription data
      const payRes = await getPaymentSubscription();
      setPaymentSub(payRes);
      setShowCancelConfirm(false);
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "Could not cancel subscription";
      setActionError(message);
    } finally {
      setCancelling(false);
    }
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center py-20">
        <Loader2 className="w-8 h-8 animate-spin text-emerald-500" />
      </div>
    );
  }

  const activeStatus = paymentSub?.status || subscription?.status || "inactive";
  const activePlan = paymentSub?.plan || subscription?.plan || null;
  const isActive = activeStatus === "ACTIVE";
  const isPastDue = activeStatus === "PAST_DUE";
  const isCancelled = activeStatus === "CANCELLED";
  const isTrial = activeStatus === "TRIAL" || activeStatus === "inactive";

  const trialDaysRemaining = subscription?.trial_ends_at
    ? Math.max(0, Math.ceil((new Date(subscription.trial_ends_at).getTime() - Date.now()) / (1000 * 60 * 60 * 24)))
    : paymentSub?.trial_ends_at
      ? Math.max(0, Math.ceil((new Date(paymentSub.trial_ends_at).getTime() - Date.now()) / (1000 * 60 * 60 * 24)))
      : null;

  return (
    <div className="space-y-6 max-w-4xl">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">Billing & Subscription</h1>
          <p className="text-slate-600 text-sm mt-1">Manage your plan, usage, and billing.</p>
        </div>
        {isTestMode && (
          <span className="inline-flex items-center gap-1.5 px-3 py-1 rounded-full text-xs font-semibold bg-amber-100 text-amber-800 border border-amber-200">
            <TestTube2 className="w-3.5 h-3.5" />
            Test Mode
          </span>
        )}
      </div>

      {/* Payments not configured warning */}
      {!paymentsConfigured && (
        <div
          role="status"
          data-testid="payments-unavailable"
          className="rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-800 flex items-start gap-3"
        >
          <Info className="w-5 h-5 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold">Payments not yet configured</p>
            <p className="mt-0.5">
              Online payments are not available yet. Razorpay credentials need to be configured
              before subscriptions can be purchased. Contact the administrator to set up payment processing.
            </p>
          </div>
        </div>
      )}

      {/* Past Due Warning */}
      {isPastDue && (
        <div className="rounded-xl border border-amber-200 bg-amber-50 p-4 text-sm text-amber-800 flex items-start gap-3">
          <AlertTriangle className="w-5 h-5 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold">Payment Past Due</p>
            <p className="mt-0.5">
              Your last payment failed. Please update your payment method to avoid service interruption.
              {paymentSub?.grace_period_ends_at && (
                <> Your access will continue until{" "}
                  {new Date(paymentSub.grace_period_ends_at).toLocaleDateString("en-IN", {
                    year: "numeric", month: "short", day: "numeric",
                  })}.</>
              )}
            </p>
          </div>
        </div>
      )}

      {/* Cancelled Notice */}
      {(isCancelled || paymentSub?.cancel_at_period_end) && (
        <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-800 flex items-start gap-3">
          <XCircle className="w-5 h-5 shrink-0 mt-0.5" />
          <div>
            <p className="font-semibold">
              {isCancelled ? "Subscription Cancelled" : "Cancellation Scheduled"}
            </p>
            <p className="mt-0.5">
              {isCancelled
                ? "Your subscription has been cancelled."
                : paymentSub?.current_period_end
                  ? `Your subscription will end on ${new Date(paymentSub.current_period_end).toLocaleDateString("en-IN", { year: "numeric", month: "short", day: "numeric" })}. You retain full access until then.`
                  : "Your subscription will end at the close of the current billing period."}
            </p>
          </div>
        </div>
      )}

      {/* Action Error */}
      {actionError && (
        <div className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-700">
          {actionError}
        </div>
      )}

      {/* No Subscription CTA */}
      {!subscription && activeStatus === "inactive" && (
        <div className="rounded-2xl p-6 border border-emerald-200 bg-emerald-500/[0.06]">
          <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-4">
            <div>
              <h2 className="text-xl font-bold flex items-center gap-2 text-slate-900">
                <Zap className="w-6 h-6 text-emerald-600" /> Start Your Free Trial
              </h2>
              <p className="text-slate-500 mt-1">
                Get 14 days free with access to AI WhatsApp receptionist, Google campaigns, and more.
              </p>
            </div>
            <button
              onClick={handleStartTrial}
              disabled={startingTrial}
              className="inline-flex items-center gap-2 px-5 py-2.5 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-sm transition-colors whitespace-nowrap disabled:opacity-50 shadow-sm shadow-emerald-500/20"
            >
              {startingTrial ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
              Start Free Trial <ArrowRight className="w-5 h-5" />
            </button>
          </div>
          {trialError && <p className="text-red-600 text-sm mt-2">{trialError}</p>}
        </div>
      )}

      {/* Current Plan + Usage */}
      {(subscription || (paymentSub && paymentSub.status !== "inactive")) && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          {/* Current Plan */}
          <div className="bg-white rounded-xl border border-slate-200 p-5">
            <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-4">
              <CreditCard className="w-5 h-5 text-emerald-600" /> Current Plan
            </h3>
            <div className="space-y-3">
              <div className="flex items-center justify-between">
                <span className="text-sm text-slate-600">Plan</span>
                <span className="font-semibold text-slate-900">
                  {paymentSub?.plan_name || formatPlanName(activePlan || "Free Trial")}
                </span>
              </div>
              <div className="flex items-center justify-between">
                <span className="text-sm text-slate-600">Status</span>
                <StatusBadge status={activeStatus} cancelAtPeriodEnd={paymentSub?.cancel_at_period_end} />
              </div>
              <div className="flex items-center justify-between">
                <span className="text-sm text-slate-600">Price</span>
                <span className="font-semibold text-slate-900">
                  {(paymentSub?.price_inr ?? subscription?.price_inr ?? 0) === 0
                    ? "Free"
                    : `₹${(paymentSub?.price_inr ?? subscription?.price_inr ?? 0).toLocaleString("en-IN")}/mo`}
                </span>
              </div>
              {trialDaysRemaining !== null && trialDaysRemaining > 0 && (
                <div className="flex items-center justify-between">
                  <span className="text-sm text-slate-600">Trial Days Left</span>
                  <span className="font-semibold text-amber-600">{trialDaysRemaining} days</span>
                </div>
              )}
              {(paymentSub?.current_period_end || subscription?.current_period_end) && (
                <div className="flex items-center justify-between">
                  <span className="text-sm text-slate-600">
                    {paymentSub?.cancel_at_period_end ? "Access Until" : "Next Billing"}
                  </span>
                  <span className="text-sm text-slate-700">
                    {new Date(
                      paymentSub?.current_period_end || subscription?.current_period_end || ""
                    ).toLocaleDateString("en-IN", {
                      year: "numeric", month: "short", day: "numeric",
                    })}
                  </span>
                </div>
              )}
            </div>

            {/* Cancel button */}
            {isActive && !paymentSub?.cancel_at_period_end && paymentSub?.razorpay_subscription_id && (
              <div className="mt-4 pt-4 border-t border-slate-100">
                {!showCancelConfirm ? (
                  <button
                    onClick={() => setShowCancelConfirm(true)}
                    className="text-sm text-red-600 hover:text-red-700 font-medium"
                  >
                    Cancel Subscription
                  </button>
                ) : (
                  <div className="space-y-2">
                    <p className="text-sm text-slate-600">
                      Are you sure? You will retain access until the end of your billing period.
                    </p>
                    <div className="flex gap-2">
                      <button
                        onClick={handleCancel}
                        disabled={cancelling}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg bg-red-600 hover:bg-red-700 text-white text-sm font-medium disabled:opacity-50"
                      >
                        {cancelling && <Loader2 className="w-3.5 h-3.5 animate-spin" />}
                        Yes, Cancel
                      </button>
                      <button
                        onClick={() => setShowCancelConfirm(false)}
                        className="px-3 py-1.5 rounded-lg border border-slate-200 text-slate-700 text-sm font-medium hover:bg-slate-50"
                      >
                        Keep Subscription
                      </button>
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Usage */}
          {subscription && (
            <div className="bg-white rounded-xl border border-slate-200 p-5">
              <h3 className="font-semibold text-slate-900 flex items-center gap-2 mb-4">
                <BarChart3 className="w-5 h-5 text-cyan-600" /> Usage
              </h3>
              <div className="space-y-4">
                <UsageBar
                  label="Conversations"
                  used={subscription.conversations_used ?? 0}
                  limit={subscription.conversations_limit ?? 0}
                />
                <UsageBar
                  label="Active Campaigns"
                  used={subscription.campaigns_used ?? 0}
                  limit={subscription.campaigns_limit ?? 0}
                />
              </div>
            </div>
          )}
        </div>
      )}

      {/* Subscription Plans */}
      <div>
        <h2 className="text-lg font-bold text-slate-900 mb-4">Subscription Plans</h2>
        {paymentPlans.length > 0 ? (
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            {paymentPlans.map((plan) => {
              const isCurrent = activePlan === plan.tier;
              const isPopular = plan.id === "growth";
              return (
                <SubscriptionPlanCard
                  key={plan.id}
                  plan={plan}
                  isCurrent={isCurrent}
                  isPopular={isPopular}
                  paymentsConfigured={paymentsConfigured}
                  subscribing={subscribing === plan.id}
                  onSubscribe={() => handleSubscribe(plan.id)}
                  billingPlan={billingPlans.find(
                    (bp) => bp.id === plan.tier
                  )}
                />
              );
            })}
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
            {billingPlans.map((plan) => {
              const isCurrent = activePlan === plan.id;
              const isPopular = plan.id === "GROWTH";
              return (
                <LegacyPlanCard
                  key={plan.id}
                  plan={plan}
                  isCurrent={isCurrent}
                  isPopular={isPopular}
                />
              );
            })}
          </div>
        )}
      </div>

      {/* Plan Comparison */}
      {billingPlans.length > 0 && (
        <div className="bg-white rounded-xl border border-slate-200 p-5">
          <h3 className="font-semibold text-slate-900 mb-4">Plan Comparison</h3>
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-slate-200">
                  <th className="text-left py-3 pr-4 font-medium text-slate-600">Feature</th>
                  {billingPlans.map((p) => (
                    <th key={p.id} className="text-center py-3 px-2 font-medium text-slate-600">
                      {p.name}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                <ComparisonRow
                  label="Price"
                  values={billingPlans.map((p) => `₹${p.price_inr.toLocaleString("en-IN")}/mo`)}
                />
                <ComparisonRow
                  label="Conversations"
                  values={billingPlans.map((p) => p.max_conversations === -1 ? "Unlimited" : String(p.max_conversations))}
                />
                <ComparisonRow
                  label="Campaigns"
                  values={billingPlans.map((p) => p.max_campaigns === -1 ? "Unlimited" : String(p.max_campaigns))}
                />
                <ComparisonRow
                  label="Platforms"
                  values={billingPlans.map((p) => p.platforms.join(", "))}
                />
                <ComparisonRow
                  label="WhatsApp AI"
                  values={billingPlans.map(() => "✓")}
                  highlight
                />
                <ComparisonRow
                  label="Call Recovery"
                  values={billingPlans.map((p) => p.features.includes("call_recovery") ? "✓" : "—")}
                />
                <ComparisonRow
                  label="Conversion Tracking"
                  values={billingPlans.map((p) => p.features.includes("conversion_tracking") ? "✓" : "—")}
                />
                <ComparisonRow
                  label="Multi-Location"
                  values={billingPlans.map((p) => p.features.includes("multi_location") ? "✓" : "—")}
                />
                <ComparisonRow
                  label="API Access"
                  values={billingPlans.map((p) => p.features.includes("api_access") ? "✓" : "—")}
                />
                <ComparisonRow
                  label="Priority Support"
                  values={billingPlans.map((p) => p.features.includes("priority_support") ? "✓" : "—")}
                />
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}

/* ---------- Sub-components ---------- */

function SubscriptionPlanCard({
  plan,
  isCurrent,
  isPopular,
  paymentsConfigured,
  subscribing,
  onSubscribe,
  billingPlan,
}: {
  plan: PaymentPlan;
  isCurrent: boolean;
  isPopular: boolean;
  paymentsConfigured: boolean;
  subscribing: boolean;
  onSubscribe: () => void;
  billingPlan?: BillingPlan;
}) {
  const planIcons: Record<string, React.ReactNode> = {
    starter: <Zap className="w-5 h-5" />,
    growth: <Crown className="w-5 h-5" />,
    scale: <Building2 className="w-5 h-5" />,
  };

  const featureHighlights: Record<string, string[]> = {
    starter: [
      "AI WhatsApp Receptionist",
      "Google Ads Management",
      "Smart Appointment Booking",
      "Missed Call Recovery",
      "Up to 1,000 conversations/mo",
    ],
    growth: [
      "Everything in Starter",
      "Multi-platform Ads (Google + Meta)",
      "Analytics Dashboard",
      "Unlimited Conversations",
      "Competitive Intelligence",
      "Daily Summary Reports",
    ],
    scale: [
      "Everything in Growth",
      "Multi-location Support",
      "API Access",
      "Priority Support",
      "Unlimited Campaigns",
      "Dedicated Account Manager",
    ],
  };

  const features = featureHighlights[plan.id] || [];

  return (
    <div
      className={`relative bg-white rounded-xl border-2 p-5 flex flex-col ${
        isCurrent
          ? "border-emerald-500/50"
          : isPopular
            ? "border-emerald-300"
            : "border-slate-200"
      }`}
    >
      {isPopular && !isCurrent && (
        <div className="absolute -top-3 left-1/2 -translate-x-1/2 bg-slate-900 text-white text-xs font-bold px-3 py-0.5 rounded-full">
          Most Popular
        </div>
      )}
      {isCurrent && (
        <div className="absolute -top-3 left-1/2 -translate-x-1/2 bg-cyan-500 text-[#0A0E1A] text-xs font-bold px-3 py-0.5 rounded-full">
          Current Plan
        </div>
      )}

      <div className="flex items-center gap-2 mb-3 text-slate-900">
        {planIcons[plan.id] || <Zap className="w-5 h-5" />}
        <h3 className="text-lg font-bold">{plan.name}</h3>
      </div>

      <div className="mb-4">
        <span className="text-3xl font-bold text-slate-900">
          {"₹"}{plan.amount_inr.toLocaleString("en-IN")}
        </span>
        <span className="text-slate-600 text-sm">/month</span>
      </div>

      <p className="text-sm text-slate-500 mb-3">{plan.description}</p>

      <div className="flex-1 space-y-1.5 mb-4">
        {features.map((f) => (
          <div key={f} className="flex items-center gap-2 text-sm text-slate-500">
            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-500 shrink-0" />
            {f}
          </div>
        ))}
      </div>

      {isCurrent ? (
        <button
          disabled
          className="w-full py-2.5 rounded-lg text-sm font-medium bg-slate-50 text-slate-600 cursor-not-allowed"
        >
          Current Plan
        </button>
      ) : paymentsConfigured ? (
        <button
          onClick={onSubscribe}
          disabled={subscribing}
          className={`w-full py-2.5 rounded-lg text-sm font-medium transition-colors inline-flex items-center justify-center gap-2 ${
            isPopular
              ? "bg-emerald-600 hover:bg-emerald-700 text-white shadow-sm shadow-emerald-500/20"
              : "border border-slate-200 hover:border-slate-300 text-slate-700 hover:text-slate-900"
          } disabled:opacity-50`}
        >
          {subscribing ? (
            <Loader2 className="w-4 h-4 animate-spin" />
          ) : (
            <>
              Subscribe <ExternalLink className="w-3.5 h-3.5" />
            </>
          )}
        </button>
      ) : (
        <a
          href="https://wa.me/918447804080?text=Hi%2C%20I%27d%20like%20to%20join%20the%20PatientPlex%20pilot%20program"
          target="_blank"
          rel="noopener noreferrer"
          className={`block w-full py-2.5 rounded-lg text-sm font-medium text-center transition-colors ${
            isPopular
              ? "bg-emerald-600 hover:bg-emerald-700 text-white shadow-sm shadow-emerald-500/20"
              : "border border-slate-200 hover:border-slate-300 text-slate-700 hover:text-slate-900"
          }`}
        >
          Contact Us
        </a>
      )}
    </div>
  );
}

function LegacyPlanCard({ plan, isCurrent, isPopular }: {
  plan: BillingPlan;
  isCurrent: boolean;
  isPopular: boolean;
}) {
  const planIcons: Record<string, React.ReactNode> = {
    STARTER: <Zap className="w-5 h-5" />,
    GROWTH: <Crown className="w-5 h-5" />,
    ENTERPRISE: <Building2 className="w-5 h-5" />,
    SCALE: <Building2 className="w-5 h-5" />,
  };

  const featureLabels: Record<string, string> = {
    whatsapp_receptionist: "AI WhatsApp Receptionist",
    calendar_booking: "Calendar Booking",
    reminders: "Automated Reminders",
    "1_landing_page": "1 Landing Page",
    treatment_landing_pages: "Treatment Landing Pages",
    call_recovery: "Missed Call Recovery",
    conversion_tracking: "Conversion Tracking",
    competitive_intel: "Competitive Intelligence",
    daily_summary: "Daily Summary Reports",
    doctor_notifications: "Doctor Notifications",
    multi_location: "Multi-Location Support",
    multi_doctor: "Multi-Doctor Support",
    custom_templates: "Custom Templates",
    api_access: "API Access",
    priority_support: "Priority Support",
    revenue_attribution: "Revenue Attribution",
  };

  return (
    <div className={`relative bg-white rounded-xl border-2 p-5 flex flex-col ${
      isCurrent ? "border-emerald-500/50" : isPopular ? "border-emerald-300" : "border-slate-200"
    }`}>
      {isPopular && !isCurrent && (
        <div className="absolute -top-3 left-1/2 -translate-x-1/2 bg-slate-900 text-white text-xs font-bold px-3 py-0.5 rounded-full">
          Most Popular
        </div>
      )}
      {isCurrent && (
        <div className="absolute -top-3 left-1/2 -translate-x-1/2 bg-cyan-500 text-[#0A0E1A] text-xs font-bold px-3 py-0.5 rounded-full">
          Current Plan
        </div>
      )}

      <div className="flex items-center gap-2 mb-3 text-slate-900">
        {planIcons[plan.id] || <Zap className="w-5 h-5" />}
        <h3 className="text-lg font-bold">{plan.name}</h3>
      </div>

      <div className="mb-4">
        <span className="text-3xl font-bold text-slate-900">{"₹"}{plan.price_inr.toLocaleString("en-IN")}</span>
        <span className="text-slate-600 text-sm">/month</span>
      </div>

      <div className="text-sm text-slate-500 mb-3">
        <div>{plan.max_conversations === -1 ? "Unlimited" : plan.max_conversations} conversations</div>
        <div>{plan.max_campaigns === -1 ? "Unlimited" : plan.max_campaigns} campaigns</div>
        <div>{plan.platforms.join(" + ")} Ads</div>
      </div>

      <div className="flex-1 space-y-1.5 mb-4">
        {plan.features.slice(0, 6).map((f) => (
          <div key={f} className="flex items-center gap-2 text-sm text-slate-500">
            <CheckCircle2 className="w-3.5 h-3.5 text-emerald-500 shrink-0" />
            {featureLabels[f] || f.replace(/_/g, " ")}
          </div>
        ))}
        {plan.features.length > 6 && (
          <div className="text-xs text-slate-600 mt-1">+{plan.features.length - 6} more features</div>
        )}
      </div>

      <a
        href="https://wa.me/918447804080?text=Hi%2C%20I%27d%20like%20to%20join%20the%20PatientPlex%20pilot%20program"
        target="_blank"
        rel="noopener noreferrer"
        className={`block w-full py-2.5 rounded-lg text-sm font-medium text-center transition-colors ${
          isPopular
            ? "bg-emerald-600 hover:bg-emerald-700 text-white shadow-sm shadow-emerald-500/20"
            : "border border-slate-200 hover:border-slate-300 text-slate-700 hover:text-slate-900"
        }`}
      >
        {isCurrent ? "Current Plan" : "Contact Us"}
      </a>
    </div>
  );
}

function UsageBar({ label, used, limit }: { label: string; used: number; limit: number }) {
  const isUnlimited = limit === -1 || limit === 0;
  const pct = isUnlimited ? 0 : Math.min(100, Math.round((used / limit) * 100));
  const isHigh = pct >= 80;

  return (
    <div>
      <div className="flex justify-between text-sm mb-1">
        <span className="text-slate-500">{label}</span>
        <span className="font-medium text-slate-900 tabular-nums">
          {used} / {isUnlimited ? "Unlimited" : limit}
        </span>
      </div>
      {!isUnlimited && (
        <div className="h-1.5 bg-slate-50 rounded-full overflow-hidden">
          <div
            className={`h-full rounded-full ${isHigh ? "bg-amber-500" : "bg-emerald-500"}`}
            style={{ width: `${pct}%` }}
          />
        </div>
      )}
      {isUnlimited && (
        <div className="h-1.5 bg-slate-50 rounded-full overflow-hidden">
          <div className="h-full bg-emerald-500/30 rounded-full w-0" />
        </div>
      )}
    </div>
  );
}

function StatusBadge({ status, cancelAtPeriodEnd }: { status: string; cancelAtPeriodEnd?: boolean }) {
  const config: Record<string, { cls: string; label: string }> = {
    TRIAL: { cls: "bg-cyan-50 text-cyan-600", label: "Trial" },
    ACTIVE: { cls: "bg-emerald-50 text-emerald-600", label: cancelAtPeriodEnd ? "Cancelling" : "Active" },
    PAST_DUE: { cls: "bg-amber-50 text-amber-600", label: "Past Due" },
    CANCELLED: { cls: "bg-red-50 text-red-600", label: "Cancelled" },
    EXPIRED: { cls: "bg-slate-50 text-slate-600", label: "Expired" },
    inactive: { cls: "bg-slate-50 text-slate-600", label: "Inactive" },
  };
  const cfg = config[status] || { cls: "bg-slate-50 text-slate-600", label: status };
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded-full text-xs font-medium ${cfg.cls}`}>
      {cfg.label}
    </span>
  );
}

function ComparisonRow({ label, values, highlight }: {
  label: string;
  values: string[];
  highlight?: boolean;
}) {
  return (
    <tr>
      <td className={`py-2.5 pr-4 text-slate-500 ${highlight ? "font-medium text-slate-900" : ""}`}>{label}</td>
      {values.map((v, i) => (
        <td key={i} className={`py-2.5 px-2 text-center ${v === "✓" ? "text-emerald-600 font-bold" : v === "—" ? "text-slate-600" : "text-slate-700"}`}>
          {v}
        </td>
      ))}
    </tr>
  );
}

function formatPlanName(plan: string): string {
  return plan.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}
