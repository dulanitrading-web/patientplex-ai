"use client";

import { Suspense, useState, FormEvent } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { ArrowLeft, CheckCircle2, Loader2, Lock, AlertCircle } from "lucide-react";
import { resetPassword, ApiError } from "@/lib/api";
import Logo from "@/components/Logo";

function ResetPasswordForm() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const token = searchParams.get("token") ?? "";

  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [formError, setFormError] = useState("");
  const [loading, setLoading] = useState(false);
  const [done, setDone] = useState(false);

  function validate(): boolean {
    const errs: Record<string, string> = {};
    if (!password) {
      errs.password = "Password is required";
    } else if (password.length < 8) {
      errs.password = "Password must be at least 8 characters";
    } else if (password.length > 128) {
      errs.password = "Password must be 128 characters or fewer";
    }
    if (confirmPassword !== password) {
      errs.confirmPassword = "Passwords do not match";
    }
    setErrors(errs);
    return Object.keys(errs).length === 0;
  }

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    setFormError("");
    if (!validate()) return;

    setLoading(true);
    try {
      await resetPassword(token, password);
      setDone(true);
      setTimeout(() => router.push("/login"), 2500);
    } catch (err) {
      if (err instanceof ApiError) {
        setFormError(
          err.status === 400
            ? "This reset link is invalid or has expired. Request a new one."
            : (err.message || "Could not reset your password. Please try again."),
        );
      } else {
        setFormError("Could not reset your password. Please try again.");
      }
    } finally {
      setLoading(false);
    }
  }

  // No token in the URL — the link was mistyped or truncated.
  if (!token) {
    return (
      <div className="text-center py-4">
        <div className="w-12 h-12 bg-red-500/10 rounded-full flex items-center justify-center mx-auto mb-4">
          <AlertCircle className="w-6 h-6 text-red-500" />
        </div>
        <h1 className="text-2xl font-bold text-slate-900 mb-2">Reset link is incomplete</h1>
        <p className="text-slate-500 text-sm mb-6">
          This page needs the link from your reset email. Request a new one and open the link
          directly from the email.
        </p>
        <Link
          href="/forgot-password"
          className="inline-flex items-center gap-2 text-emerald-600 hover:text-emerald-700 font-medium text-sm transition-colors"
        >
          Request a new reset link
        </Link>
      </div>
    );
  }

  if (done) {
    return (
      <div className="text-center py-4">
        <div className="w-12 h-12 bg-emerald-500/10 rounded-full flex items-center justify-center mx-auto mb-4">
          <CheckCircle2 className="w-6 h-6 text-emerald-400" />
        </div>
        <h1 className="text-2xl font-bold text-slate-900 mb-2">Password updated</h1>
        <p className="text-slate-500 text-sm mb-6">
          You can now sign in with your new password. Taking you to sign in&hellip;
        </p>
        <Link
          href="/login"
          className="inline-flex items-center gap-2 text-emerald-600 hover:text-emerald-700 font-medium text-sm transition-colors"
        >
          <ArrowLeft className="w-4 h-4" />
          Go to sign in
        </Link>
      </div>
    );
  }

  return (
    <>
      <div className="flex justify-center mb-4">
        <div className="w-12 h-12 bg-emerald-500/10 rounded-full flex items-center justify-center">
          <Lock className="w-6 h-6 text-emerald-400" />
        </div>
      </div>
      <h1 className="text-2xl font-bold text-slate-900 text-center mb-1">Choose a new password</h1>
      <p className="text-slate-500 text-center mb-6 text-sm">
        Must be at least 8 characters
      </p>

      {formError && (
        <div className="mb-4 flex items-start gap-2 rounded-lg border border-red-200 bg-red-50 px-3 py-2.5">
          <AlertCircle className="w-4 h-4 text-red-500 mt-0.5 shrink-0" />
          <p className="text-red-600 text-sm">{formError}</p>
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label htmlFor="new-password" className="block text-sm font-medium text-slate-700 mb-1.5">
            New password
          </label>
          <input
            id="new-password"
            type="password"
            autoComplete="new-password"
            placeholder="••••••••"
            value={password}
            onChange={(e) => {
              setPassword(e.target.value);
              if (errors.password) setErrors((prev) => ({ ...prev, password: "" }));
            }}
            className="w-full px-3 py-2.5 rounded-lg bg-white border border-slate-300 text-slate-900 placeholder:text-slate-400 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500/30 focus:border-emerald-500 transition-colors"
          />
          {errors.password && <p className="text-red-500 text-xs mt-1">{errors.password}</p>}
        </div>

        <div>
          <label htmlFor="confirm-password" className="block text-sm font-medium text-slate-700 mb-1.5">
            Confirm new password
          </label>
          <input
            id="confirm-password"
            type="password"
            autoComplete="new-password"
            placeholder="••••••••"
            value={confirmPassword}
            onChange={(e) => {
              setConfirmPassword(e.target.value);
              if (errors.confirmPassword) setErrors((prev) => ({ ...prev, confirmPassword: "" }));
            }}
            className="w-full px-3 py-2.5 rounded-lg bg-white border border-slate-300 text-slate-900 placeholder:text-slate-400 text-sm focus:outline-none focus:ring-2 focus:ring-emerald-500/30 focus:border-emerald-500 transition-colors"
          />
          {errors.confirmPassword && (
            <p className="text-red-500 text-xs mt-1">{errors.confirmPassword}</p>
          )}
        </div>

        <button
          type="submit"
          disabled={loading}
          className="w-full py-3 rounded-lg bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-sm transition-colors disabled:opacity-50 flex items-center justify-center gap-2 shadow-sm shadow-emerald-500/20"
        >
          {loading ? <Loader2 className="w-4 h-4 animate-spin" /> : null}
          Update password
        </button>
      </form>

      <p className="text-center text-sm text-slate-500 mt-6">
        <Link
          href="/login"
          className="inline-flex items-center gap-1 text-emerald-600 hover:text-emerald-700 font-medium transition-colors"
        >
          <ArrowLeft className="w-4 h-4" />
          Back to sign in
        </Link>
      </p>
    </>
  );
}

export default function ResetPasswordPage() {
  return (
    <div className="min-h-screen bg-[#FAFAF8] flex items-center justify-center px-4 py-12 relative">
      <div className="w-full max-w-md relative">
        <Link href="/" className="flex items-center justify-center gap-2.5 mb-8">
          <Logo size={40} />
          <span className="text-slate-900 text-xl font-black tracking-tight">PatientPlex</span>
        </Link>

        <div className="bg-white border border-slate-200 rounded-xl p-8 shadow-sm">
          <Suspense
            fallback={
              <div className="flex justify-center py-8">
                <Loader2 className="w-6 h-6 animate-spin text-emerald-500" />
              </div>
            }
          >
            <ResetPasswordForm />
          </Suspense>
        </div>
      </div>
    </div>
  );
}
