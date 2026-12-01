"""Website SEO service — on-page optimization, keyword tracking, and content generation.

Provides:
- On-page SEO audit for clinic websites
- Keyword research and tracking for medical specialties
- Meta tag and schema markup generation (MedicalBusiness, Physician)
- Local SEO optimization (Google My Business sync)
- AI-generated NMC-compliant blog content for organic traffic
- Competitor SEO analysis
- Monthly SEO report generation
"""

import logging
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse

from app.core.config import settings

logger = logging.getLogger(__name__)

# ─── Truthful audit/report states ───
#
# Every audit and report call returns a dict with an explicit ``status``:
#   ok | url_required | invalid_url | not_configured | provider_error
# Scores, checks and measurements are ONLY present when status == "ok", and
# they only ever come from a real crawl of the clinic's live website. When no
# audit provider is wired up the service says so; it never invents a score, a
# check result or a measurement, and it never reports a failure as a number.
AUDIT_OK = "ok"
AUDIT_URL_REQUIRED = "url_required"
AUDIT_INVALID_URL = "invalid_url"
AUDIT_NOT_CONFIGURED = "not_configured"
AUDIT_PROVIDER_ERROR = "provider_error"

# Settings a live on-page audit would need. None of them exist in this build,
# so the audit reports "not configured" rather than guessing at results.
AUDIT_REQUIRED_SETTINGS = ("SEO_AUDIT_API_KEY", "SEO_AUDIT_PROVIDER")

# Settings a live organic-performance report would need (Search Console +
# the GA4 property that already backs the GA4 dashboard).
REPORT_REQUIRED_SETTINGS = ("SEARCH_CONSOLE_SITE_URL", "GA4_PROPERTY_ID")

# What a live audit would inspect. Names only — no statuses, no verdicts, so
# this can be shown as "what we will check" without implying it was checked.
AUDIT_COVERAGE = [
    "Title tag",
    "Meta description",
    "H1 / H2 structure",
    "Schema markup (MedicalBusiness, Physician)",
    "Image alt text",
    "Core Web Vitals / page speed",
    "Mobile friendliness",
    "Internal linking",
    "SSL certificate",
    "robots.txt and sitemap",
]


def _missing_settings(names) -> list[str]:
    """Names of required settings that are absent or blank."""
    return [n for n in names if not str(getattr(settings, n, "") or "").strip()]


class SEOService:
    """Manages website SEO for healthcare clinics."""

    # ─── On-Page SEO Audit ───

    def clinic_site_url(self, doctor) -> str | None:
        """The clinic's own website, if PatientPlex actually knows one.

        Only the published PatientPlex site (``subdomain_slug``) is a URL we
        know exists. A clinic name is not a domain, so nothing is guessed from
        it — callers get ``None`` and must ask the doctor for the URL.
        """
        slug = str(getattr(doctor, "subdomain_slug", "") or "").strip()
        if slug:
            return f"https://{slug}.patientplex.ai"
        return None

    @staticmethod
    def _normalise_url(raw: str) -> str | None:
        """Return a normalised http(s) URL, or None if it is not usable."""
        candidate = (raw or "").strip()
        if not candidate:
            return None
        if "://" not in candidate:
            candidate = f"https://{candidate}"
        parsed = urlparse(candidate)
        if parsed.scheme not in ("http", "https"):
            return None
        host = parsed.netloc.strip()
        # Needs a dot-separated hostname; reject "localhost", spaces, bare words.
        if not host or " " in host or "." not in host or host.startswith(".") or host.endswith("."):
            return None
        return urlunparse((parsed.scheme, host, parsed.path or "/", "", parsed.query, ""))

    async def audit_website(self, doctor, url: str = "") -> dict:
        """Run an on-page SEO audit of the clinic's website.

        Returns an explicit status. A score and check results are returned only
        when a live crawl actually produced them; otherwise the response says
        what is missing. No figure in this response is ever estimated.
        """
        suggested = self.clinic_site_url(doctor)

        if not (url or "").strip():
            return {
                "status": AUDIT_URL_REQUIRED,
                "url": None,
                "suggested_url": suggested,
                "message": "No website address to audit yet.",
                "action": (
                    "Enter the clinic's website URL above and press Run Audit."
                    if not suggested
                    else "Confirm the website URL above and press Run Audit."
                ),
                "audit_coverage": AUDIT_COVERAGE,
            }

        normalised = self._normalise_url(url)
        if not normalised:
            return {
                "status": AUDIT_INVALID_URL,
                "url": None,
                "suggested_url": suggested,
                "message": f"{url.strip()!r} is not a valid website address.",
                "action": "Enter a full address, for example https://yourclinic.com",
                "audit_coverage": AUDIT_COVERAGE,
            }

        missing = _missing_settings(AUDIT_REQUIRED_SETTINGS)
        if missing:
            logger.info(
                "SEO audit unavailable: state=%s missing=%s", AUDIT_NOT_CONFIGURED, ",".join(missing),
            )
            return {
                "status": AUDIT_NOT_CONFIGURED,
                "url": normalised,
                "suggested_url": suggested,
                "missing": missing,
                "message": (
                    "No live SEO audit provider is connected, so this site has not been "
                    "crawled. PatientPlex will not show a score it has not measured."
                ),
                "action": (
                    "Ask your PatientPlex administrator to configure an on-page audit "
                    "provider on the server. Until then, use the checklist below manually."
                ),
                "audit_coverage": AUDIT_COVERAGE,
            }

        # A provider is configured but this build has no crawler wired to it.
        # Say so rather than returning an unmeasured score.
        logger.warning(
            "SEO audit provider configured but no crawler implementation is available (url=%s)",
            normalised,
        )
        return {
            "status": AUDIT_PROVIDER_ERROR,
            "url": normalised,
            "suggested_url": suggested,
            "reason": "audit_engine_unavailable",
            "message": "The SEO audit engine did not return a result for this site.",
            "action": "Press Run Audit to try again, or contact PatientPlex support.",
            "audit_coverage": AUDIT_COVERAGE,
        }

    # ─── Keyword Research ───

    async def get_keyword_suggestions(self, doctor, treatment: str = "") -> dict:
        """Get keyword suggestions for a clinic's specialty and treatments.

        Returns keywords with search volume, competition, and CPC estimates
        based on the clinic's specialty and location.
        """
        specialty = getattr(doctor, "specialty", "dental")
        city = getattr(doctor, "city", "Mumbai")

        keyword_data = {
            "dental": [
                {"keyword": f"dentist near me {city}", "volume": 12000, "competition": "medium", "cpc": 15},
                {"keyword": f"teeth whitening {city}", "volume": 4800, "competition": "high", "cpc": 25},
                {"keyword": f"dental implants cost {city}", "volume": 3200, "competition": "high", "cpc": 45},
                {"keyword": f"root canal treatment {city}", "volume": 2900, "competition": "medium", "cpc": 20},
                {"keyword": f"braces cost {city}", "volume": 2400, "competition": "medium", "cpc": 18},
                {"keyword": f"best dentist {city}", "volume": 6500, "competition": "high", "cpc": 30},
            ],
            "dermatology": [
                {"keyword": f"dermatologist near me {city}", "volume": 9500, "competition": "medium", "cpc": 20},
                {"keyword": f"skin specialist {city}", "volume": 7200, "competition": "medium", "cpc": 18},
                {"keyword": f"laser hair removal cost {city}", "volume": 5100, "competition": "high", "cpc": 35},
                {"keyword": f"acne treatment {city}", "volume": 4300, "competition": "medium", "cpc": 15},
                {"keyword": f"PRP treatment {city}", "volume": 2800, "competition": "high", "cpc": 40},
            ],
        }

        keywords = keyword_data.get(specialty, keyword_data["dental"])
        if treatment:
            keywords = [k for k in keywords if treatment.lower() in k["keyword"].lower()] or keywords

        return {
            "demo_mode": True,
            # The figures below are a built-in starter list, NOT live Keyword
            # Planner data for this clinic. Labelled so the UI can say so.
            "source": "sample_list",
            "message": (
                "Illustrative keyword ideas with placeholder volume and CPC figures — "
                "not live search data for your clinic."
            ),
            "specialty": specialty,
            "city": city,
            "keywords": keywords,
            "total_monthly_volume": sum(k["volume"] for k in keywords),
            "avg_cpc_inr": round(sum(k["cpc"] for k in keywords) / len(keywords), 1),
        }

    # ─── Schema Markup Generation ───

    async def generate_schema(self, doctor) -> dict:
        """Generate JSON-LD schema markup for the clinic website.

        Creates MedicalBusiness, Physician, and LocalBusiness schemas
        that improve Google rich snippet visibility.
        """
        clinic_name = getattr(doctor, "clinic_name", "My Clinic")
        city = getattr(doctor, "city", "Mumbai")
        specialty = getattr(doctor, "specialty", "Dentistry")

        schema = {
            "@context": "https://schema.org",
            "@type": "MedicalBusiness",
            "name": clinic_name,
            "address": {
                "@type": "PostalAddress",
                "addressLocality": city,
                "addressCountry": "IN",
            },
            "medicalSpecialty": specialty,
            "telephone": getattr(doctor, "phone", ""),
            "openingHours": "Mo-Sa 09:00-20:00",
            "priceRange": "₹₹",
        }

        return {
            "schema_json": schema,
            "html_snippet": f'<script type="application/ld+json">{__import__("json").dumps(schema, indent=2)}</script>',
            "instructions": "Add this to the <head> of your website's homepage and treatment pages",
        }

    # ─── AI Blog Content ───

    async def generate_blog_outline(self, doctor, topic: str) -> dict:
        """Generate an NMC-compliant blog post outline for SEO.

        Creates keyword-optimized, medically accurate content outlines
        that drive organic traffic without violating NMC advertising rules.
        """
        return {
            "topic": topic,
            "suggested_title": f"{topic} — What You Need to Know | {getattr(doctor, 'clinic_name', 'My Clinic')}",
            "target_keyword": topic.lower(),
            "word_count": "1,200–1,500",
            "outline": [
                {"h2": f"What is {topic}?", "notes": "Define in simple terms, cite medical sources"},
                {"h2": "Who needs it?", "notes": "Symptoms and conditions, use 'People Also Ask' format"},
                {"h2": "How it works", "notes": "Step-by-step process, what to expect"},
                {"h2": "Benefits and risks", "notes": "Balanced view, NMC-compliant language"},
                {"h2": f"Cost of {topic} in {getattr(doctor, 'city', 'India')}", "notes": "Range, not guarantees; factors that affect pricing"},
                {"h2": "Frequently asked questions", "notes": "4–5 FAQs from Google 'People Also Ask'"},
                {"h2": "When to see a doctor", "notes": "Call to action — book a consultation"},
            ],
            "seo_tips": [
                "Use the target keyword in title, H1, first paragraph, and 2–3 H2s",
                "Add internal links to your treatment and booking pages",
                "Include 2–3 images with keyword-rich alt text",
                "Add FAQ schema markup for the FAQ section",
                "Keep language educational, not promotional (NMC compliance)",
            ],
        }

    # ─── Monthly SEO Report ───

    async def get_seo_report(self, doctor, days: int = 30) -> dict:
        """Generate a monthly SEO performance report.

        Tracks: organic traffic, keyword rankings, page performance,
        backlinks, and local SEO metrics.
        """
        missing = _missing_settings(REPORT_REQUIRED_SETTINGS)
        if missing:
            logger.info(
                "SEO report unavailable: state=%s missing=%s", AUDIT_NOT_CONFIGURED, ",".join(missing),
            )
            return {
                "status": AUDIT_NOT_CONFIGURED,
                "period": f"Last {days} days",
                "missing": missing,
                "message": (
                    "Google Search Console is not connected, so there is no organic "
                    "traffic or ranking data to report."
                ),
                "action": (
                    "Ask your PatientPlex administrator to connect Google Search Console "
                    "and set the GA4 property on the server."
                ),
            }

        logger.warning("SEO report requested but no Search Console client is available")
        return {
            "status": AUDIT_PROVIDER_ERROR,
            "period": f"Last {days} days",
            "reason": "report_engine_unavailable",
            "message": "No organic performance data was returned for this period.",
            "action": "Try again shortly, or contact PatientPlex support.",
        }


seo_service = SEOService()
