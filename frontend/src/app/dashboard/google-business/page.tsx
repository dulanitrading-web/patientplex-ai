"use client";

import { useState, useEffect, useCallback } from "react";
import {
  MapPin,
  Star,
  MessageSquare,
  Eye,
  Phone,
  Navigation,
  PenSquare,
  Send,
  RefreshCw,
  AlertTriangle,
  CloudOff,
  Link2,
  Settings2,
  Info,
} from "lucide-react";
import { fetchWithAuth } from "@/lib/api";

/**
 * States returned by GET /gmb/profile, /gmb/reviews and /gmb/insights.
 *
 * Ratings, review counts and insight metrics exist ONLY when
 * status === "ok" — i.e. when Google actually answered. Every other state
 * means "no data available" and MUST NOT render a figure: a clinic owner
 * reads these numbers as their real Google reputation, so a placeholder
 * rating is worse than no rating at all.
 */
type GMBFailureStatus = "not_connected" | "no_location" | "provider_error" | "not_implemented";

interface GMBFailure {
  status: GMBFailureStatus;
  message?: string;
  action?: string;
}

interface GMBProfileOk {
  status: "ok";
  name: string;
  address: string;
  phone: string;
  website?: string;
  verified: boolean;
  hours?: Record<string, string>;
}

interface GMBReview {
  id: string;
  reviewer: string;
  rating: number | null;
  text: string;
  time: string;
  replied: boolean;
}

interface GMBReviewsOk {
  status: "ok";
  average_rating: number | null;
  total_reviews: number;
  reviews: GMBReview[];
  unreplied_count: number;
}

interface GMBInsightsOk {
  status: "ok";
  metrics: {
    profile_views: number;
    search_appearances: number;
    direction_requests: number;
    phone_calls: number;
    website_clicks: number;
    photo_views: number;
  };
}

type ProfileData = GMBProfileOk | GMBFailure;
type ReviewsData = GMBReviewsOk | GMBFailure;
type InsightsData = GMBInsightsOk | GMBFailure;

const STATE_COPY: Record<GMBFailureStatus, { title: string; icon: typeof AlertTriangle; severe: boolean }> = {
  not_connected: { title: "Google Business Profile is not connected", icon: Link2, severe: false },
  no_location: { title: "No Google Business Profile location found", icon: MapPin, severe: false },
  provider_error: { title: "Google Business Profile is unavailable", icon: CloudOff, severe: false },
  not_implemented: { title: "Not available in PatientPlex yet", icon: Info, severe: false },
};

/** Normalise any response (including HTTP/network errors) into a status payload. */
async function readGMB<T extends { status: string }>(res: PromiseSettledResult<Response>): Promise<T | GMBFailure> {
  if (res.status !== "fulfilled") {
    return {
      status: "provider_error",
      message: "Could not reach the PatientPlex server.",
      action: "Check your connection and press Sync Profile.",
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
    return body as T | GMBFailure;
  }
  return {
    status: "provider_error",
    message: `The PatientPlex server returned HTTP ${r.status}.`,
    action: "Press Sync Profile to try again.",
  };
}

/** The honest not-connected state: a clear call to action and no figures. */
function NotConnectedCard({ failure, onRetry }: { failure: GMBFailure; onRetry: () => void }) {
  const copy = STATE_COPY[failure.status] ?? STATE_COPY.provider_error;
  const Icon = copy.icon;
  return (
    <div role="alert" className="bg-white rounded-xl border border-slate-200 p-8 text-center">
      <div className="w-12 h-12 rounded-full bg-amber-50 border border-amber-200 flex items-center justify-center mx-auto">
        <Icon className="w-6 h-6 text-amber-600" />
      </div>
      <h2 className="mt-4 text-lg font-semibold text-slate-900">{copy.title}</h2>
      <p className="mt-1.5 text-sm text-slate-600 max-w-md mx-auto">
        {failure.message ?? "Google has not returned any data for this clinic."}
      </p>
      <p className="mt-3 text-sm text-slate-500 max-w-md mx-auto">
        {failure.action ??
          "Connect your Google Business Profile to see your real rating, reviews and insights."}
      </p>
      <p className="mt-3 text-xs text-slate-500 max-w-md mx-auto">
        No rating, review count or insight figure is shown until Google returns real data for your clinic.
      </p>
      <div className="mt-5 flex items-center justify-center gap-2">
        <a
          href="/dashboard/settings"
          className="inline-flex items-center gap-2 px-4 py-2 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition text-sm font-medium"
        >
          <Settings2 className="w-4 h-4" /> Connect Google Business Profile
        </a>
        <button
          onClick={onRetry}
          className="inline-flex items-center gap-1.5 px-4 py-2 border border-slate-200 rounded-lg text-sm font-medium text-slate-700 hover:bg-slate-50 transition"
        >
          <RefreshCw className="w-3.5 h-3.5" /> Check again
        </button>
      </div>
    </div>
  );
}

/** Inline, figure-free note for a section whose data Google did not return. */
function SectionUnavailable({ failure }: { failure: GMBFailure }) {
  const copy = STATE_COPY[failure.status] ?? STATE_COPY.provider_error;
  return (
    <div className="bg-slate-50 border border-slate-200 rounded-xl p-4 text-sm text-slate-600">
      <span className="font-medium text-slate-800">{copy.title}.</span>{" "}
      {failure.message}
      {failure.action ? ` ${failure.action}` : ""}
    </div>
  );
}

export default function GoogleBusinessPage() {
  const [profile, setProfile] = useState<ProfileData | null>(null);
  const [reviews, setReviews] = useState<ReviewsData | null>(null);
  const [insights, setInsights] = useState<InsightsData | null>(null);
  const [loading, setLoading] = useState(true);
  const [activeTab, setActiveTab] = useState<"overview" | "reviews" | "posts">("overview");

  const fetchData = useCallback(async () => {
    setLoading(true);
    const [profileRes, reviewsRes, insightsRes] = await Promise.allSettled([
      fetchWithAuth("/gmb/profile"),
      fetchWithAuth("/gmb/reviews"),
      fetchWithAuth("/gmb/insights"),
    ]);
    const [prof, revs, ins] = await Promise.all([
      readGMB<GMBProfileOk>(profileRes),
      readGMB<GMBReviewsOk>(reviewsRes),
      readGMB<GMBInsightsOk>(insightsRes),
    ]);
    setProfile(prof);
    setReviews(revs);
    setInsights(ins);
    setLoading(false);
  }, []);

  useEffect(() => {
    fetchData();
  }, [fetchData]);

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <RefreshCw className="w-6 h-6 animate-spin text-emerald-500" />
      </div>
    );
  }

  const profileOk = profile && profile.status === "ok" ? profile : null;
  const profileFailure = profile && profile.status !== "ok" ? profile : null;
  const reviewsOk = reviews && reviews.status === "ok" ? reviews : null;
  const reviewsFailure = reviews && reviews.status !== "ok" ? reviews : null;
  const insightsOk = insights && insights.status === "ok" ? insights : null;
  const insightsFailure = insights && insights.status !== "ok" ? insights : null;
  const connected = Boolean(profileOk);

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-slate-900">Google Business Profile</h1>
          <p className="text-sm text-slate-500 mt-1">Manage your clinic&apos;s presence on Google Maps &amp; Search</p>
        </div>
        <button
          onClick={fetchData}
          className="flex items-center gap-2 px-4 py-2 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition text-sm font-medium"
        >
          <RefreshCw className="w-4 h-4" /> Sync Profile
        </button>
      </div>

      {/* Not connected / unavailable: a call to action, and nothing that looks like data. */}
      {profileFailure && <NotConnectedCard failure={profileFailure} onRetry={fetchData} />}

      {/* Profile Card — only from real Google data */}
      {profileOk && (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <div className="flex items-start gap-4">
            <div className="w-12 h-12 rounded-lg bg-blue-100 flex items-center justify-center shrink-0">
              <MapPin className="w-6 h-6 text-blue-600" />
            </div>
            <div className="flex-1 min-w-0">
              <div className="flex items-center gap-2">
                <h2 className="text-lg font-semibold text-slate-900">{profileOk.name}</h2>
                {profileOk.verified && (
                  <span className="px-2 py-0.5 bg-blue-100 text-blue-700 text-xs font-medium rounded-full">Verified</span>
                )}
              </div>
              <p className="text-sm text-slate-500 mt-0.5">{profileOk.address}</p>
              <div className="flex items-center gap-4 mt-2">
                {/* Rating comes from the reviews endpoint, and only when Google answered. */}
                {reviewsOk && reviewsOk.average_rating !== null && (
                  <span className="flex items-center gap-1 text-sm">
                    <Star className="w-4 h-4 text-amber-500 fill-amber-500" />
                    <strong>{reviewsOk.average_rating.toFixed(1)}</strong>
                    <span className="text-slate-500">({reviewsOk.total_reviews.toLocaleString()} reviews)</span>
                  </span>
                )}
                {profileOk.phone && <span className="text-sm text-slate-500">{profileOk.phone}</span>}
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Insights — rendered only when Google returned metrics */}
      {insightsOk && (
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
          {[
            { label: "Profile Views", value: insightsOk.metrics.profile_views, icon: Eye },
            { label: "Search Appearances", value: insightsOk.metrics.search_appearances, icon: MapPin },
            { label: "Direction Requests", value: insightsOk.metrics.direction_requests, icon: Navigation },
            { label: "Phone Calls", value: insightsOk.metrics.phone_calls, icon: Phone },
            { label: "Website Clicks", value: insightsOk.metrics.website_clicks, icon: Eye },
            { label: "Photo Views", value: insightsOk.metrics.photo_views, icon: Eye },
          ].map((stat) => (
            <div key={stat.label} className="bg-white rounded-xl border border-slate-200 p-4">
              <div className="text-xs text-slate-500 mb-1 flex items-center gap-1.5">
                <stat.icon className="w-3.5 h-3.5" /> {stat.label}
              </div>
              <div className="text-xl font-bold text-slate-900">{stat.value.toLocaleString()}</div>
            </div>
          ))}
        </div>
      )}

      {/* When connected but insights are unavailable, say so instead of showing numbers. */}
      {connected && insightsFailure && <SectionUnavailable failure={insightsFailure} />}

      {/* Tabs — only meaningful once the profile is connected */}
      {connected && (
        <div className="flex gap-1 bg-slate-100 rounded-lg p-1 w-fit">
          {(["overview", "reviews", "posts"] as const).map((tab) => (
            <button
              key={tab}
              onClick={() => setActiveTab(tab)}
              className={`px-4 py-2 rounded-md text-sm font-medium transition ${
                activeTab === tab ? "bg-white text-slate-900 shadow-sm" : "text-slate-600 hover:text-slate-900"
              }`}
            >
              {tab.charAt(0).toUpperCase() + tab.slice(1)}
            </button>
          ))}
        </div>
      )}

      {/* Reviews Tab */}
      {connected && activeTab === "reviews" && (
        <div className="space-y-3">
          {reviewsFailure && <SectionUnavailable failure={reviewsFailure} />}
          {reviewsOk && reviewsOk.reviews.length === 0 && (
            <div className="bg-white rounded-xl border border-slate-200 p-8 text-center text-slate-500">
              Google returned no reviews for this clinic yet. Share your review link with patients to get started.
            </div>
          )}
          {reviewsOk?.reviews.map((review, i) => (
            <div key={review.id || `${review.reviewer}-${i}`} className="bg-white rounded-xl border border-slate-200 p-4">
              <div className="flex items-center justify-between mb-2">
                <div className="flex items-center gap-2">
                  <span className="font-medium text-slate-900">{review.reviewer}</span>
                  {review.rating !== null && (
                    <div className="flex">
                      {Array.from({ length: 5 }).map((_, star) => (
                        <Star
                          key={star}
                          className={`w-3.5 h-3.5 ${
                            star < (review.rating ?? 0) ? "text-amber-500 fill-amber-500" : "text-slate-300"
                          }`}
                        />
                      ))}
                    </div>
                  )}
                </div>
                <span className="text-xs text-slate-400">{review.time}</span>
              </div>
              <p className="text-sm text-slate-700">{review.text}</p>
              {!review.replied && (
                <button className="mt-2 text-xs text-emerald-600 hover:text-emerald-700 font-medium flex items-center gap-1">
                  <MessageSquare className="w-3 h-3" /> AI Generate Reply
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {/* Posts Tab */}
      {connected && activeTab === "posts" && (
        <div className="bg-white rounded-xl border border-slate-200 p-6">
          <h3 className="font-semibold text-slate-900 mb-4">Create Google Business Post</h3>
          <div className="space-y-3">
            <div>
              <label className="text-sm text-slate-600 block mb-1">Post Type</label>
              <select className="w-full border border-slate-200 rounded-lg px-3 py-2 text-sm">
                <option value="UPDATE">Update</option>
                <option value="OFFER">Offer / Promotion</option>
                <option value="EVENT">Event</option>
              </select>
            </div>
            <div>
              <label className="text-sm text-slate-600 block mb-1">Content</label>
              <textarea
                rows={3}
                placeholder="Write your post or click AI Generate..."
                className="w-full border border-slate-200 rounded-lg px-3 py-2 text-sm resize-none"
              />
            </div>
            <div className="flex gap-2">
              <button className="flex items-center gap-2 px-4 py-2 bg-purple-600 text-white rounded-lg hover:bg-purple-700 transition text-sm font-medium">
                <PenSquare className="w-4 h-4" /> AI Generate
              </button>
              <button className="flex items-center gap-2 px-4 py-2 bg-emerald-600 text-white rounded-lg hover:bg-emerald-700 transition text-sm font-medium">
                <Send className="w-4 h-4" /> Publish
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Overview Tab */}
      {connected && activeTab === "overview" && (
        <div className="grid md:grid-cols-2 gap-4">
          <div className="bg-white rounded-xl border border-slate-200 p-6">
            <h3 className="font-semibold text-slate-900 mb-3">Quick Actions</h3>
            <div className="space-y-2">
              <button className="w-full text-left px-3 py-2.5 rounded-lg hover:bg-slate-50 border border-slate-200 text-sm flex items-center gap-3">
                <MessageSquare className="w-4 h-4 text-emerald-600" />
                Get Review Request Link
              </button>
              <button className="w-full text-left px-3 py-2.5 rounded-lg hover:bg-slate-50 border border-slate-200 text-sm flex items-center gap-3">
                <PenSquare className="w-4 h-4 text-purple-600" />
                Create New Post
              </button>
              <button
                onClick={fetchData}
                className="w-full text-left px-3 py-2.5 rounded-lg hover:bg-slate-50 border border-slate-200 text-sm flex items-center gap-3"
              >
                <RefreshCw className="w-4 h-4 text-blue-600" />
                Sync Profile from Google
              </button>
            </div>
          </div>
          <div className="bg-white rounded-xl border border-slate-200 p-6">
            <h3 className="font-semibold text-slate-900 mb-3">Review Summary</h3>
            {reviewsOk ? (
              <div className="space-y-2">
                <div className="flex items-center justify-between text-sm">
                  <span className="text-slate-600">Total Reviews</span>
                  <span className="font-medium">{reviewsOk.total_reviews.toLocaleString()}</span>
                </div>
                <div className="flex items-center justify-between text-sm">
                  <span className="text-slate-600">Average Rating</span>
                  <span className="font-medium flex items-center gap-1">
                    {reviewsOk.average_rating !== null ? (
                      <>
                        <Star className="w-3.5 h-3.5 text-amber-500 fill-amber-500" />
                        {reviewsOk.average_rating.toFixed(1)}
                      </>
                    ) : (
                      <span className="text-slate-400">Not reported by Google</span>
                    )}
                  </span>
                </div>
                <div className="flex items-center justify-between text-sm">
                  <span className="text-slate-600">Unreplied Reviews</span>
                  <span className="font-medium text-amber-600">{reviewsOk.unreplied_count}</span>
                </div>
              </div>
            ) : (
              reviewsFailure && <SectionUnavailable failure={reviewsFailure} />
            )}
          </div>
        </div>
      )}
    </div>
  );
}
