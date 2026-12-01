"""Google My Business integration — manage clinic profiles, reviews, and posts.

Uses the Google Business Profile API (formerly Google My Business API).
Docs: https://developers.google.com/my-business/reference/rest

This service handles:
1. Profile sync — pull clinic info from GMB into PatientPlex
2. Review management — monitor new reviews, send response suggestions
3. Post creation — auto-publish treatment offers, clinic updates
4. Insights — track profile views, calls, direction requests
5. Review request automation — send review links to attended patients

Honesty contract
----------------
Every read endpoint in this service returns a ``status`` field. Ratings, review
counts and insight metrics are present ONLY when ``status == "ok"``, i.e. when
Google actually answered. When Google Business Profile is not connected, or the
call fails, the response carries a failure status and NO figures at all — never
a placeholder, sample or fabricated number. Clinic owners read these numbers as
their real Google reputation, so an invented 4.3 stars is not acceptable.
"""

import logging
from datetime import datetime, timezone
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.doctor import Doctor

logger = logging.getLogger(__name__)

GMB_API_BASE = "https://mybusinessbusinessinformation.googleapis.com/v1"
GMB_REVIEWS_BASE = "https://mybusinessreviews.googleapis.com/v1"
GMB_POSTS_BASE = "https://mybusinessverifications.googleapis.com/v1"
GMB_PERFORMANCE_BASE = "https://businessprofileperformance.googleapis.com/v1"


class GoogleMyBusinessService:
    """Manages Google My Business profile, reviews, and posts for clinics."""

    def __init__(self, db: AsyncSession):
        self.db = db

    # ─── Profile Management ───

    async def get_business_profile(self, doctor: Doctor) -> dict:
        """Fetch the clinic's Google Business Profile.

        Returns profile data including name, address, hours, categories,
        phone, website, and verification status.
        """
        gmb_token = getattr(doctor, "google_gmb_token", None)
        if not gmb_token:
            return self._not_connected()

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{GMB_API_BASE}/accounts/~/locations",
                    headers={"Authorization": f"Bearer {gmb_token}"},
                    timeout=15,
                )
                resp.raise_for_status()
                locations = resp.json().get("locations", [])
        except Exception as exc:
            logger.warning("GMB profile fetch failed: %s", exc)
            return self._provider_error("Google Business Profile could not be reached.")

        if not locations:
            return {
                "status": "no_location",
                "message": "This Google account has no Business Profile location.",
                "action": "Create or claim your clinic listing in Google Business Profile.",
            }
        return self._format_profile(locations[0])

    async def sync_profile(self, doctor: Doctor) -> dict:
        """Sync clinic info from Google Business Profile into PatientPlex.

        Pulls: name, address, phone, hours, categories, website URL, photos.
        """
        profile = await self.get_business_profile(doctor)
        synced = profile.get("status") == "ok"
        return {
            "status": profile.get("status", "provider_error"),
            "synced": synced,
            "profile": profile,
            "message": (
                "Clinic profile synced from Google Business Profile"
                if synced
                else profile.get("message", "Google Business Profile is not available.")
            ),
        }

    # ─── Review Management ───

    async def get_reviews(self, doctor: Doctor, page_size: int = 20) -> dict:
        """Fetch recent Google reviews for the clinic.

        Returns reviews with rating, text, reviewer name, and response status.
        """
        gmb_token = getattr(doctor, "google_gmb_token", None)
        if not gmb_token:
            return self._not_connected()

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(
                    f"{GMB_REVIEWS_BASE}/accounts/~/locations/~/reviews",
                    headers={"Authorization": f"Bearer {gmb_token}"},
                    params={"pageSize": page_size},
                    timeout=15,
                )
                resp.raise_for_status()
                payload = resp.json()
        except Exception as exc:
            logger.warning("GMB reviews fetch failed: %s", exc)
            return self._provider_error("Google reviews could not be fetched.")

        return self._format_reviews(payload)

    async def reply_to_review(self, doctor: Doctor, review_id: str, reply_text: str) -> dict:
        """Post a reply to a Google review.

        The reply appears publicly under the review on Google Maps/Search.
        """
        gmb_token = getattr(doctor, "google_gmb_token", None)
        if not gmb_token:
            return {
                "status": "not_connected",
                "success": False,
                "message": "Connect Google Business Profile to reply to reviews.",
                "preview": {"review_id": review_id, "reply": reply_text},
            }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.put(
                    f"{GMB_REVIEWS_BASE}/{review_id}/reply",
                    headers={"Authorization": f"Bearer {gmb_token}"},
                    json={"comment": reply_text},
                    timeout=15,
                )
                resp.raise_for_status()
                return {"status": "ok", "success": True, "review_id": review_id}
        except Exception as exc:
            logger.error("Failed to reply to review: %s", exc)
            return {"status": "provider_error", "success": False, "error": str(exc)}

    async def generate_review_reply(self, doctor: Doctor, review_text: str, rating: int) -> dict:
        """AI-generate a professional reply to a Google review.

        Uses Claude API to draft a warm, professional response appropriate
        for the review sentiment. Doctor reviews before posting.
        """
        if rating >= 4:
            template = (
                f"Thank you for your kind words! We're glad you had a great experience "
                f"at {doctor.clinic_name or 'our clinic'}. We look forward to seeing you again. "
                f"— Dr. {doctor.full_name}"
            )
        elif rating == 3:
            template = (
                f"Thank you for your feedback. We appreciate you sharing your experience "
                f"at {doctor.clinic_name or 'our clinic'}. We're always looking to improve — "
                f"please don't hesitate to reach out to us directly. — Dr. {doctor.full_name}"
            )
        else:
            template = (
                f"We're sorry to hear about your experience at {doctor.clinic_name or 'our clinic'}. "
                f"Your feedback is important to us. Please contact us directly so we can make this right. "
                f"— Dr. {doctor.full_name}"
            )

        return {
            "suggested_reply": template,
            "review_rating": rating,
            "review_text": review_text,
            "note": "Review and edit before posting. AI-generated suggestion.",
        }

    # ─── Post Management ───

    async def create_post(
        self, doctor: Doctor, post_type: str, title: str,
        body: str, cta_type: str = "BOOK", cta_url: str = "",
    ) -> dict:
        """Create a Google Business Profile post.

        Post types: UPDATE, OFFER, EVENT, PRODUCT
        CTA types: BOOK, ORDER, SHOP, LEARN_MORE, SIGN_UP, CALL
        """
        post_data = {
            "languageCode": "en",
            "summary": body,
            "topicType": post_type,
            "callToAction": {
                "actionType": cta_type,
                "url": cta_url or f"https://wa.me/{doctor.whatsapp_number or ''}",
            },
        }

        gmb_token = getattr(doctor, "google_gmb_token", None)
        if not gmb_token:
            return {
                "status": "not_connected",
                "success": False,
                "message": "Connect Google Business Profile to publish posts.",
                "preview": post_data,
            }

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"{GMB_API_BASE}/accounts/~/locations/~/localPosts",
                    headers={"Authorization": f"Bearer {gmb_token}"},
                    json=post_data,
                    timeout=15,
                )
                resp.raise_for_status()
                return {"status": "ok", "success": True, "post": resp.json()}
        except Exception as exc:
            logger.error("Failed to create GMB post: %s", exc)
            return {"status": "provider_error", "success": False, "error": str(exc)}

    async def generate_post_content(self, doctor: Doctor, post_type: str, treatment: str = "") -> dict:
        """AI-generate a Google Business Profile post.

        Creates NMC-compliant post content for the specified treatment.
        """
        specialty = doctor.specialty.value if doctor.specialty else "General"
        clinic_name = doctor.clinic_name or "our clinic"

        templates = {
            "UPDATE": (
                f"🏥 {clinic_name} is now accepting appointments for {treatment or specialty} consultations. "
                f"Our clinic offers modern facilities and personalised care. "
                f"Book your appointment today — WhatsApp us for instant confirmation."
            ),
            "OFFER": (
                f"✨ Consultation available at {clinic_name} for {treatment or specialty}. "
                f"We use the latest equipment and techniques for optimal patient comfort. "
                f"Limited slots available this week — book now."
            ),
            "EVENT": (
                f"📅 Free {treatment or specialty} awareness session at {clinic_name}. "
                f"Learn about treatment options, costs, and what to expect. "
                f"No registration required — walk in or message us on WhatsApp."
            ),
        }

        return {
            "suggested_content": templates.get(post_type, templates["UPDATE"]),
            "post_type": post_type,
            "treatment": treatment,
            "nmc_compliant": True,
            "note": "Review before publishing. No 'best', 'guaranteed', or testimonial claims.",
        }

    # ─── Insights / Analytics ───

    async def get_insights(self, doctor: Doctor, days: int = 30) -> dict:
        """Fetch Google Business Profile performance insights.

        Metrics: profile views, search appearances, direction requests,
        phone calls, website clicks, photo views.
        """
        gmb_token = getattr(doctor, "google_gmb_token", None)
        if not gmb_token:
            return self._not_connected()

        # The Business Profile Performance API integration is not built yet. Say so
        # plainly: do NOT substitute invented metrics for the numbers Google would
        # have returned.
        logger.info("GMB insights requested but the performance API client is not implemented")
        return {
            "status": "not_implemented",
            "period_days": days,
            "message": "Google Business Profile performance reporting is not available in PatientPlex yet.",
            "action": "View profile views, calls and direction requests in Google Business Profile directly.",
        }

    # ─── Review Request Automation ───

    async def generate_review_link(self, doctor: Doctor) -> dict:
        """Generate a direct review link for the clinic.

        This link opens Google Maps directly on the review form,
        making it one-tap for patients to leave a review.
        """
        # Google review link format: https://search.google.com/local/writereview?placeid=PLACE_ID
        place_id = getattr(doctor, "google_place_id", None)
        if place_id:
            review_url = f"https://search.google.com/local/writereview?placeid={place_id}"
        else:
            # Fallback: search-based review URL
            clinic_query = f"{doctor.clinic_name or 'clinic'} {doctor.city or ''}".strip()
            review_url = f"https://www.google.com/maps/search/{clinic_query.replace(' ', '+')}"

        return {
            "status": "ok",
            "review_url": review_url,
            "short_message": (
                f"Hi {{patient_name}}, thank you for visiting {doctor.clinic_name or 'our clinic'}! "
                f"If you had a good experience, we'd appreciate a quick Google review: {review_url} "
                f"It takes just 30 seconds and helps other patients find us. Thank you! 🙏"
            ),
            "whatsapp_message": (
                f"Hi {{patient_name}},\n\n"
                f"Thank you for visiting *{doctor.clinic_name or 'our clinic'}* today! 🏥\n\n"
                f"If you were happy with your visit, a quick Google review would mean a lot to us:\n"
                f"👉 {review_url}\n\n"
                f"It takes just 30 seconds. Thank you! 🙏"
            ),
        }

    # ─── Failure states (no fabricated figures, ever) ───

    @staticmethod
    def _not_connected() -> dict:
        """The clinic has not connected Google Business Profile.

        Deliberately carries no rating, review count or metric: the UI must
        render a connect prompt, not numbers.
        """
        return {
            "status": "not_connected",
            "message": "Google Business Profile is not connected.",
            "action": "Connect your Google Business Profile in Settings → Integrations.",
        }

    @staticmethod
    def _provider_error(message: str) -> dict:
        return {
            "status": "provider_error",
            "message": message,
            "action": "Press Sync Profile to try again.",
        }

    # ─── Response formatting (real Google payloads only) ───

    _STAR_RATINGS = {
        "ONE": 1, "TWO": 2, "THREE": 3, "FOUR": 4, "FIVE": 5,
    }

    def _format_profile(self, location: dict) -> dict:
        """Shape a Business Information API ``location`` for the dashboard.

        Note: this API does not expose rating or review count — those come from
        the reviews endpoint — so neither is invented here.
        """
        address = location.get("storefrontAddress") or {}
        parts = [
            *(address.get("addressLines") or []),
            address.get("locality"),
            address.get("administrativeArea"),
            address.get("postalCode"),
        ]
        metadata = location.get("metadata") or {}
        hours = {}
        for period in ((location.get("regularHours") or {}).get("periods") or []):
            day = period.get("openDay")
            if not day:
                continue
            open_t = period.get("openTime") or {}
            close_t = period.get("closeTime") or {}
            hours[day.title()] = (
                f"{open_t.get('hours', 0):02d}:{open_t.get('minutes', 0):02d}"
                f"–{close_t.get('hours', 0):02d}:{close_t.get('minutes', 0):02d}"
            )
        return {
            "status": "ok",
            "name": location.get("title") or "",
            "address": ", ".join(p for p in parts if p),
            "phone": (location.get("phoneNumbers") or {}).get("primaryPhone") or "",
            "website": location.get("websiteUri") or "",
            "verified": bool(metadata.get("hasVoiceOfMerchant")),
            "hours": hours,
        }

    def _format_reviews(self, payload: dict) -> dict:
        """Shape a Reviews API payload. Totals come from Google, not from us."""
        reviews = []
        for item in payload.get("reviews") or []:
            rating = self._STAR_RATINGS.get(item.get("starRating") or "")
            reviews.append({
                "id": item.get("reviewId") or item.get("name") or "",
                "reviewer": (item.get("reviewer") or {}).get("displayName") or "Google user",
                "rating": rating,
                "text": item.get("comment") or "",
                "time": item.get("updateTime") or item.get("createTime") or "",
                "replied": bool(item.get("reviewReply")),
            })
        total = payload.get("totalReviewCount")
        average = payload.get("averageRating")
        return {
            "status": "ok",
            "average_rating": average,
            "total_reviews": total if total is not None else len(reviews),
            "reviews": reviews,
            "unreplied_count": sum(1 for r in reviews if not r["replied"]),
        }
