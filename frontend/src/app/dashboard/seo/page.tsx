"use client";

import { useState, useEffect, useCallback } from "react";
import {
  Search,
  FileText,
  Code,
  TrendingUp,
  BarChart3,
  RefreshCw,
  CheckCircle2,
  AlertTriangle,
  XCircle,
  Globe,
  Settings2,
  CloudOff,
  ListChecks,
} from "lucide-react";
import { fetchWithAuth } from "@/lib/api";

/**
 * States returned by POST /seo/audit. A score and check results are only
 * present when status === "ok" — every other state means "not audited",
 * never "audited and scored". Nothing here is estimated or back-filled.
 */
type AuditFailureStatus = "url_required" | "invalid_url" | "not_configured" | "provider_error";

interface AuditCheck {
  name: string;
  status: "pass" | "warning" | "fail";
  detail: string;
  priority: string;
}

interface AuditFailure {
  status: AuditFailureStatus;
  url?: string | null;
  suggested_url?: string | null;
  missing?: string[];
  reason?: string | null;
  message?: string;
  action?: string;
  audit_coverage?: string[];
}

interface AuditOk {
  status: "ok";
  url: string;
  score: number;
  max_score: number;
  checks: AuditCheck[];
  recommendations: string[];
}

type AuditResult = AuditOk | AuditFailure;

interface Keyword {
  keyword: string;
  volume: number;
  competition: string;
  cpc: number;
}

const STATE_COPY: Record<AuditFailureStatus, { title: string; icon: typeof AlertTriangle; severe: boolean }> = {
  url_required: { title: "No website audited yet", icon: Globe, severe: false },
  invalid_url: { title: "That website address could not be read", icon: AlertTriangle, severe: false },
  not_configured: { title: "Live SEO auditing is not configured", icon: Settings2, severe: false },
  provider_error: { title: "The SEO audit engine is unavailable", icon: CloudOff, severe: false },
};

/** Normalise any response (including HTTP/network errors) into a status payload. */
async function readAudit(res: PromiseSettledResult<Response>): Promise<AuditResult> {
  if (res.status !== "fulfilled") {
    return {
      status: "provider_error",
      message: "Could not reach the PatientPlex server.",
      action: "Check your connection and press Run Audit.",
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
    return body as AuditResult;
  }
  return {
    status: "provider_error",
    message: `The PatientPlex server returned HTTP ${r.status}.`,
    action: "Press Run Audit to try again.",
  };
}

function StatusBanner({ failure, onRetry }: { failure: AuditFailure; onRetry: () => void }) {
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
            <span className="font-medium">What to do: </span>
            {failure.action}
          </p>
        )}
        <p className="text-xs text-slate-500">
          No SEO score, check result or page-speed figure is shown until your website has actually been crawled.
        </p>
        {failure.status !== "url_required" && (
          <button
            onClick={onRetry}
            className="mt-1 inline-flex items-center gap-1.5 text-sm font-medium text-slate-700 underline"
          >
            <RefreshCw className="w-3.5 h-3.5" /> Try again
          </button>
        )}
      </div>
    </div>
  );
}

export default function SEOPage() {
  const [audit, setAudit] = useState<AuditResult | null>(null);
  const [keywords, setKeywords] = useState<Keyword[]>([]);
  const [keywordNote, setKeywordNote] = useState<string>("");
  const [loading, setLoading] = useState(true);
  const [auditing, setAuditing] = useState(false);
  const [activeTab, setActiveTab] = useState<"audit" | "keywords" | "schema" | "blog" | "report">("audit");
  const [schemaMarkup, setSchemaMarkup] = useState<string>("");
  const [auditUrl, setAuditUrl] = useState("");
  const [urlError, setUrlError] = useState<string>("");

  /** POST the audit for a specific URL. An empty url only probes for the
   *  clinic's known website so the input can be pre-filled; it never scores. */
  const requestAudit = useCallback(async (url: string) => {
    const res = await Promise.allSettled([
      fetchWithAuth("/seo/audit", { method: "POST", body: JSON.stringify({ url }) }),
    ]);
    const result = await readAudit(res[0]);
    setAudit(result);
    return result;
  }, []);

  const loadAll = useCallback(async () => {
    setLoading(true);
    const [auditResult, keywordRes, schemaRes] = await Promise.all([
      requestAudit(""),
      Promise.allSettled([fetchWithAuth("/seo/keywords")]).then((r) => r[0]),
      Promise.allSettled([fetchWithAuth("/seo/schema")]).then((r) => r[0]),
    ]);
    // Pre-fill the input with the clinic's own site when the server knows one.
    if (auditResult.status !== "ok" && auditResult.suggested_url) {
      setAuditUrl((current) => current || auditResult.suggested_url || "");
    }
    if (keywordRes.status === "fulfilled") {
      try {
        const data = await keywordRes.value.json();
        setKeywords(data.keywords || []);
        setKeywordNote(typeof data.message === "string" ? data.message : "");
      } catch {
        setKeywords([]);
      }
    }
    if (schemaRes.status === "fulfilled") {
      try {
        const data = await schemaRes.value.json();
        setSchemaMarkup(data.html_snippet || "");
      } catch {
        setSchemaMarkup("");
      }
    }
    setLoading(false);
  }, [requestAudit]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  async function runAudit() {
    const url = auditUrl.trim();
    if (!url) {
      setUrlError("Enter your website URL before running an audit.");
      return;
    }
    setUrlError("");
    setAuditing(true);
    await requestAudit(url);
    setAuditing(false);
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <RefreshCw className="w-6 h-6 animate-spin text-emerald-500" />
      </div>
    );
  }

  const statusIcon = (s: string) => {
    if (s === "pass") return <CheckCircle2 className="w-4 h-4 text-emerald-500" />;
    if (s === "warning") return <AlertTriangle className="w-4 h-4 text-amber-500" />;
    return <XCircle className="w-4 h-4 text-red-500" />;
  };

  const ok = audit && audit.status === "ok" ? audit : null;
  const failure = audit && audit.status !== "ok" ? audit : null;

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">Website SEO</h1>
          <p className="text-sm text-slate-500 mt-1">Optimize your clinic&apos;s website for organic search traffic</p>
        </div>
      </div>

      {/* Website URL — the audit never runs without one */}
      <div className="bg-white rounded-xl border border-slate-200 p-5">
        <label htmlFor="audit-url" className="block text-sm font-medium text-slate-900">
          Website URL
        </label>
        <p className="text-xs text-slate-500 mt-1">
          The clinic website to audit. We only report what we can read from this address.
        </p>
        <div className="mt-3 flex flex-col sm:flex-row gap-2">
          <input
            id="audit-url"
            type="url"
            inputMode="url"
            value={auditUrl}
            onChange={(e) => {
              setAuditUrl(e.target.value);
              if (urlError) setUrlError("");
            }}
            onKeyDown={(e) => {
              if (e.key === "Enter") runAudit();
            }}
            placeholder="https://yourclinic.com"
            aria-invalid={Boolean(urlError)}
            aria-describedby={urlError ? "audit-url-error" : undefined}
            className={`flex-1 border rounded-lg px-3 py-2 text-sm ${
              urlError ? "border-red-300 bg-red-50" : "border-slate-200"
            }`}
          />
          <button
            onClick={runAudit}
            disabled={auditing || !auditUrl.trim()}
            className="flex items-center justify-center gap-2 px-4 py-2 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition text-sm font-medium disabled:opacity-50 disabled:cursor-not-allowed"
          >
            <RefreshCw className={`w-4 h-4 ${auditing ? "animate-spin" : ""}`} />
            {auditing ? "Auditing…" : "Run Audit"}
          </button>
        </div>
        {urlError && (
          <p id="audit-url-error" role="alert" className="text-xs text-red-600 mt-2">
            {urlError}
          </p>
        )}
      </div>

      {failure && <StatusBanner failure={failure} onRetry={runAudit} />}

      {/* SEO Score — only from a real crawl */}
      {ok && (
        <div className="bg-white rounded-xl border border-slate-200 p-6 flex items-center gap-6">
          <div className="w-20 h-20 rounded-full border-4 border-emerald-500 flex items-center justify-center shrink-0">
            <span className="text-2xl font-black text-slate-900">{ok.score}</span>
          </div>
          <div className="min-w-0">
            <h3 className="font-semibold text-slate-900">SEO Health Score</h3>
            <p className="text-sm text-slate-500 mt-1">
              {ok.checks.filter((c) => c.status === "pass").length} passed,{" "}
              {ok.checks.filter((c) => c.status === "warning").length} warnings,{" "}
              {ok.checks.filter((c) => c.status === "fail").length} failures
            </p>
            <p className="text-xs text-slate-400 mt-1 truncate">Measured on {ok.url}</p>
          </div>
        </div>
      )}

      {/* Tabs */}
      <div className="flex gap-1 bg-slate-100 rounded-lg p-1 w-fit">
        {([
          { key: "audit", label: "Audit", icon: Search },
          { key: "keywords", label: "Keywords", icon: TrendingUp },
          { key: "schema", label: "Schema", icon: Code },
          { key: "blog", label: "Blog Ideas", icon: FileText },
          { key: "report", label: "Report", icon: BarChart3 },
        ] as const).map((tab) => (
          <button
            key={tab.key}
            onClick={() => setActiveTab(tab.key)}
            className={`flex items-center gap-1.5 px-3 py-2 rounded-md text-sm font-medium transition ${
              activeTab === tab.key ? "bg-white text-slate-900 shadow-sm" : "text-slate-600 hover:text-slate-900"
            }`}
          >
            <tab.icon className="w-3.5 h-3.5" />
            {tab.label}
          </button>
        ))}
      </div>

      {/* Audit Tab — measured results */}
      {activeTab === "audit" && ok && (
        <div className="space-y-4">
          <div className="bg-white rounded-xl border border-slate-200 divide-y divide-slate-100">
            {ok.checks.map((check) => (
              <div key={check.name} className="px-5 py-3.5 flex items-start gap-3">
                {statusIcon(check.status)}
                <div className="flex-1 min-w-0">
                  <div className="flex items-center gap-2">
                    <span className="text-sm font-medium text-slate-900">{check.name}</span>
                    <span className={`text-[10px] font-semibold px-1.5 py-0.5 rounded-full ${
                      check.priority === "high" ? "bg-red-50 text-red-600" :
                      check.priority === "medium" ? "bg-amber-50 text-amber-600" : "bg-slate-100 text-slate-500"
                    }`}>{check.priority}</span>
                  </div>
                  <p className="text-xs text-slate-500 mt-0.5">{check.detail}</p>
                </div>
              </div>
            ))}
          </div>
          {ok.recommendations.length > 0 && (
            <div className="bg-white rounded-xl border border-slate-200 p-5">
              <h3 className="font-semibold text-slate-900 mb-3">Recommendations</h3>
              <ul className="space-y-2">
                {ok.recommendations.map((rec, i) => (
                  <li key={i} className="flex items-start gap-2 text-sm text-slate-700">
                    <span className="text-emerald-500 font-bold mt-0.5">{i + 1}.</span>
                    {rec}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {/* Audit Tab — nothing measured: show only what *would* be checked */}
      {activeTab === "audit" && failure && (
        <div className="bg-white rounded-xl border border-slate-200 p-5">
          <h3 className="font-semibold text-slate-900 mb-1 flex items-center gap-2">
            <ListChecks className="w-4 h-4 text-slate-400" />
            What an audit checks
          </h3>
          <p className="text-sm text-slate-500 mb-3">
            These items have <strong>not</strong> been checked on your site. Nothing below is a result.
          </p>
          <ul className="grid sm:grid-cols-2 gap-x-6 gap-y-1.5">
            {(failure.audit_coverage ?? []).map((item) => (
              <li key={item} className="text-sm text-slate-700 flex items-start gap-2">
                <span className="text-slate-300 mt-1.5 w-1.5 h-1.5 rounded-full bg-slate-300 shrink-0" />
                {item}
              </li>
            ))}
          </ul>
          {(failure.audit_coverage ?? []).length === 0 && (
            <p className="text-sm text-slate-500">No audit checklist was returned by the server.</p>
          )}
        </div>
      )}

      {/* Keywords Tab */}
      {activeTab === "keywords" && (
        <div className="space-y-3">
          {keywordNote && (
            <div className="bg-amber-50 border border-amber-200 rounded-lg p-3 text-sm text-amber-800">
              <strong>Sample figures:</strong> {keywordNote}
            </div>
          )}
          <div className="bg-white rounded-xl border border-slate-200 overflow-hidden">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-slate-200 bg-slate-50">
                  <th className="text-left py-3 px-4 font-semibold text-slate-700">Keyword</th>
                  <th className="text-right py-3 px-4 font-semibold text-slate-700">Volume/mo (est.)</th>
                  <th className="text-center py-3 px-4 font-semibold text-slate-700">Competition</th>
                  <th className="text-right py-3 px-4 font-semibold text-slate-700">CPC (₹, est.)</th>
                </tr>
              </thead>
              <tbody>
                {keywords.map((kw) => (
                  <tr key={kw.keyword} className="border-b border-slate-50 last:border-0">
                    <td className="py-3 px-4 font-medium text-slate-900">{kw.keyword}</td>
                    <td className="py-3 px-4 text-right tabular-nums">{kw.volume.toLocaleString()}</td>
                    <td className="py-3 px-4 text-center">
                      <span className={`px-2 py-0.5 rounded-full text-xs font-medium ${
                        kw.competition === "high" ? "bg-red-50 text-red-600" :
                        kw.competition === "medium" ? "bg-amber-50 text-amber-600" : "bg-green-50 text-green-600"
                      }`}>{kw.competition}</span>
                    </td>
                    <td className="py-3 px-4 text-right tabular-nums">₹{kw.cpc}</td>
                  </tr>
                ))}
                {keywords.length === 0 && (
                  <tr>
                    <td colSpan={4} className="py-6 px-4 text-center text-sm text-slate-500">
                      No keyword suggestions available.
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Schema Tab */}
      {activeTab === "schema" && (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <h3 className="font-semibold text-slate-900 mb-2">JSON-LD Schema Markup</h3>
          <p className="text-sm text-slate-500 mb-4">Add this to your website&apos;s &lt;head&gt; for Google rich snippets</p>
          <pre className="bg-slate-900 text-emerald-400 rounded-lg p-4 text-xs overflow-x-auto">
            {schemaMarkup || "Not available."}
          </pre>
          <button
            onClick={() => navigator.clipboard.writeText(schemaMarkup)}
            disabled={!schemaMarkup}
            className="mt-3 text-sm text-emerald-600 hover:text-emerald-700 font-medium disabled:opacity-50"
          >
            Copy to clipboard
          </button>
        </div>
      )}

      {/* Blog Ideas Tab */}
      {activeTab === "blog" && (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <h3 className="font-semibold text-slate-900 mb-4">AI Blog Content Ideas</h3>
          <p className="text-sm text-slate-500 mb-4">NMC-compliant blog topics that drive organic traffic to your clinic</p>
          <div className="space-y-3">
            {[
              "Cost of Dental Implants — Complete Guide",
              "Teeth Whitening: Professional vs At-Home — What Works",
              "When Should You See a Dentist? 7 Warning Signs",
              "Root Canal vs Extraction — How to Decide",
              "Braces vs Clear Aligners — Cost, Time, Results Compared",
            ].map((topic, i) => (
              <div key={i} className="flex items-center justify-between px-4 py-3 rounded-lg border border-slate-200 hover:bg-slate-50 transition">
                <div className="flex items-center gap-3">
                  <FileText className="w-4 h-4 text-slate-400" />
                  <span className="text-sm font-medium text-slate-900">{topic}</span>
                </div>
                <button className="text-xs text-emerald-600 hover:text-emerald-700 font-medium">Generate Outline</button>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Report Tab */}
      {activeTab === "report" && (
        <div className="bg-white rounded-xl border border-slate-200 p-6 text-center">
          <BarChart3 className="w-12 h-12 text-slate-300 mx-auto mb-3" />
          <h3 className="font-semibold text-slate-900 mb-1">Monthly SEO Report</h3>
          <p className="text-sm text-slate-500 mb-4">Connect Google Search Console to generate your first SEO report with live keyword rankings and organic traffic data.</p>
          <button className="px-4 py-2 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition text-sm font-medium">
            Connect Search Console
          </button>
        </div>
      )}
    </div>
  );
}
