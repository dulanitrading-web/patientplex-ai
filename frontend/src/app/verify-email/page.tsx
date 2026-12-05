"use client";

import { useState, useEffect } from "react";
import Link from "next/link";
import { CheckCircle2, Loader2, XCircle } from "lucide-react";
import { verifyEmail, ApiError } from "@/lib/api";
import Logo from "@/components/Logo";

export default function VerifyEmailPage() {
  const [status, setStatus] = useState<"loading" | "success" | "error">("loading");
  const [errorMessage, setErrorMessage] = useState("");

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const token = params.get("token");

    if (!token) {
      setStatus("error");
      setErrorMessage("Missing verification token.");
      return;
    }

    verifyEmail(token)
      .then(() => setStatus("success"))
      .catch((err) => {
        setStatus("error");
        if (err instanceof ApiError) {
          setErrorMessage(err.message);
        } else {
          setErrorMessage("Verification failed. The link may have expired.");
        }
      });
  }, []);

  return (
    <div className="min-h-screen bg-[#FAFAF8] flex items-center justify-center px-4 py-12">
      <div className="w-full max-w-md">
        <Link href="/" className="flex items-center justify-center gap-2.5 mb-8">
          <Logo size={40} />
          <span className="text-slate-900 text-xl font-black tracking-tight">PatientPlex</span>
        </Link>

        <div className="bg-white border border-slate-200 rounded-xl p-8 shadow-sm text-center">
          {status === "loading" && (
            <div className="py-8">
              <Loader2 className="w-8 h-8 text-emerald-500 animate-spin mx-auto mb-4" />
              <h1 className="text-xl font-bold text-slate-900 mb-2">Verifying your email...</h1>
              <p className="text-slate-500 text-sm">Please wait a moment.</p>
            </div>
          )}

          {status === "success" && (
            <div className="py-4">
              <div className="w-12 h-12 bg-emerald-500/10 rounded-full flex items-center justify-center mx-auto mb-4">
                <CheckCircle2 className="w-6 h-6 text-emerald-400" />
              </div>
              <h1 className="text-2xl font-bold text-slate-900 mb-2">Email Verified</h1>
              <p className="text-slate-500 text-sm mb-6">
                Your email has been verified successfully. You can now use all features of PatientPlex AI.
              </p>
              <Link
                href="/dashboard"
                className="inline-flex items-center gap-2 bg-emerald-600 hover:bg-emerald-700 text-white font-semibold text-sm px-6 py-3 rounded-lg transition-colors shadow-sm shadow-emerald-500/20"
              >
                Go to Dashboard
              </Link>
            </div>
          )}

          {status === "error" && (
            <div className="py-4">
              <div className="w-12 h-12 bg-red-500/10 rounded-full flex items-center justify-center mx-auto mb-4">
                <XCircle className="w-6 h-6 text-red-400" />
              </div>
              <h1 className="text-2xl font-bold text-slate-900 mb-2">Verification Failed</h1>
              <p className="text-slate-500 text-sm mb-6">
                {errorMessage || "The verification link may have expired or is invalid."}
              </p>
              <Link
                href="/login"
                className="inline-flex items-center gap-2 text-emerald-600 hover:text-emerald-700 font-medium text-sm transition-colors"
              >
                Back to sign in
              </Link>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
