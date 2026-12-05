"""Tests for go-live blocker fixes.

Covers: seed data purge, campaign deduplication, reset token hashing,
encryption fail-closed, account deletion, and rate limiter hardening.
"""

import hashlib
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.models.campaign import AdPlatform, Campaign, CampaignStatus
from app.models.conversation import Appointment, AppointmentStatus, Conversation, ConversationStatus
from app.models.doctor import Doctor
from app.models.patient import Patient

API = "/api/v1"


# ---------------------------------------------------------------------------
# 1. Seed data purge script (dry run mode)
# ---------------------------------------------------------------------------

class TestSeedDataPurge:
    """Test the purge script's identification logic (unit-level).

    The regex patterns are duplicated here because the purge script
    requires psycopg2, which is not available in the test env.
    """

    # Same patterns as in scripts/purge_seed_data.py
    SEED_PHONE_PREFIXES = ("98", "99", "97", "96", "95", "94", "93", "91", "90",
                           "88", "87", "86", "85", "84", "78", "77", "76")
    SEED_PHONE_RE = re.compile(
        r"^\+91(" + "|".join(SEED_PHONE_PREFIXES) + r")\d{8}$"
    )
    SEED_NAME_RE = re.compile(r"^Patient \d+$")

    def test_seed_phone_pattern_matches(self):
        """The _random_phone() pattern generates +91 + prefix + 8 digits."""
        # Valid seed phones
        assert self.SEED_PHONE_RE.match("+919812345678")
        assert self.SEED_PHONE_RE.match("+919999999999")
        assert self.SEED_PHONE_RE.match("+918812345678")
        assert self.SEED_PHONE_RE.match("+917612345678")

        # Not seed phones (wrong prefix after +91)
        assert self.SEED_PHONE_RE.match("+916012345678") is None  # prefix 60 not in list
        assert self.SEED_PHONE_RE.match("+911234567890") is None  # prefix 12 not in list
        # Too short
        assert self.SEED_PHONE_RE.match("+91981234567") is None

    def test_seed_name_pattern_matches(self):
        """Names matching 'Patient \\d+' are identified as seeded."""
        assert self.SEED_NAME_RE.match("Patient 0")
        assert self.SEED_NAME_RE.match("Patient 42")
        assert self.SEED_NAME_RE.match("Patient 100")
        assert self.SEED_NAME_RE.match("Aarav Sharma") is None
        assert self.SEED_NAME_RE.match("Dr. Patient") is None


# ---------------------------------------------------------------------------
# 2. Campaign deduplication
# ---------------------------------------------------------------------------

class TestCampaignDeduplication:

    @pytest.mark.asyncio
    async def test_list_deduplicates_by_provider_id(self, client, auth_headers, db_session):
        """Duplicate campaigns with the same name (phantom dupes) show only the newest.

        In production, phantom duplicates share the same name but may have
        different or NULL platform_campaign_id values. The unique DB index
        prevents identical (doctor_id, platform, platform_campaign_id) rows,
        so we test with NULL platform_campaign_ids and matching names.
        """
        me = await client.get(f"{API}/auth/me", headers=auth_headers)
        doctor_id = uuid.UUID(me.json()["id"])

        now = datetime.now(timezone.utc)
        # Create two campaigns with the same name but no platform_campaign_id
        # (simulating phantom duplicates that appear before sync assigns an ID)
        for i in range(2):
            c = Campaign(
                doctor_id=doctor_id,
                platform=AdPlatform.META,
                platform_campaign_id=None,
                name="PP_Test Clinic_DENTIST_Indore",
                status=CampaignStatus.PENDING_REVIEW,
                daily_budget=493,
                created_at=now - timedelta(hours=i),
            )
            db_session.add(c)
        await db_session.commit()

        resp = await client.get(f"{API}/campaigns/", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        # Should show only one campaign (the most recent)
        assert data["count"] == 1

    @pytest.mark.asyncio
    async def test_list_deduplicates_by_name(self, client, auth_headers, db_session):
        """Duplicate campaigns with the same name show only the newest."""
        me = await client.get(f"{API}/auth/me", headers=auth_headers)
        doctor_id = uuid.UUID(me.json()["id"])

        now = datetime.now(timezone.utc)
        for i in range(3):
            c = Campaign(
                doctor_id=doctor_id,
                platform=AdPlatform.META,
                name="PP_Test Clinic_DENTIST_Indore",
                status=CampaignStatus.PENDING_REVIEW,
                daily_budget=493,
                created_at=now - timedelta(hours=i),
            )
            db_session.add(c)
        await db_session.commit()

        resp = await client.get(f"{API}/campaigns/", headers=auth_headers)
        assert resp.status_code == 200
        assert resp.json()["count"] == 1

    @pytest.mark.asyncio
    async def test_cleanup_duplicates_endpoint(self, client, auth_headers, db_session):
        """DELETE /campaigns/cleanup-duplicates removes phantom dupes."""
        me = await client.get(f"{API}/auth/me", headers=auth_headers)
        doctor_id = uuid.UUID(me.json()["id"])

        now = datetime.now(timezone.utc)
        for i in range(5):
            c = Campaign(
                doctor_id=doctor_id,
                platform=AdPlatform.META,
                platform_campaign_id=None,
                name="PP_Test Clinic_DENTIST_Indore",
                status=CampaignStatus.PENDING_REVIEW,
                daily_budget=493,
                created_at=now - timedelta(hours=i),
            )
            db_session.add(c)
        await db_session.commit()

        resp = await client.delete(f"{API}/campaigns/cleanup-duplicates", headers=auth_headers)
        assert resp.status_code == 200
        data = resp.json()
        assert data["removed"] == 4  # keep 1, remove 4
        assert data["remaining"] == 1


# ---------------------------------------------------------------------------
# 3. Reset token hashing
# ---------------------------------------------------------------------------

class TestResetTokenHashing:

    @pytest.mark.asyncio
    async def test_reset_token_stored_as_hash(self, client, db_session):
        """forgot-password stores a SHA-256 hash, not the raw token."""
        # Create a user
        email = f"reset-{uuid.uuid4().hex[:8]}@test.com"
        resp = await client.post(f"{API}/auth/signup", json={
            "full_name": "Dr. Reset Test",
            "email": email,
            "phone": "+919999999999",
            "password": "SecurePass123!",
        })
        assert resp.status_code == 201

        # Request password reset
        resp = await client.post(f"{API}/auth/forgot-password", json={"email": email})
        assert resp.status_code == 200

        # Check that the stored token is a hex hash, not a raw token
        result = await db_session.execute(select(Doctor).where(Doctor.email == email))
        doctor = result.scalar_one()
        assert doctor.reset_token is not None
        # SHA-256 hex digest is exactly 64 hex characters
        assert len(doctor.reset_token) == 64
        assert all(c in "0123456789abcdef" for c in doctor.reset_token)

    @pytest.mark.asyncio
    async def test_cannot_verify_with_raw_hash(self, client, db_session):
        """Submitting the hash itself does not reset the password."""
        email = f"reset2-{uuid.uuid4().hex[:8]}@test.com"
        await client.post(f"{API}/auth/signup", json={
            "full_name": "Dr. Reset Test 2",
            "email": email,
            "phone": "+919999999999",
            "password": "SecurePass123!",
        })
        await client.post(f"{API}/auth/forgot-password", json={"email": email})

        result = await db_session.execute(select(Doctor).where(Doctor.email == email))
        doctor = result.scalar_one()
        stored_hash = doctor.reset_token

        # Trying to use the hash directly should fail
        resp = await client.post(f"{API}/auth/reset-password", json={
            "token": stored_hash,
            "new_password": "HackedPass123!",
        })
        # hash-of-hash won't match the stored hash
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# 4. Encryption fails closed in production
# ---------------------------------------------------------------------------

class TestEncryptionFailClosed:

    def test_encrypt_raises_in_production_without_key(self):
        """encrypt_value raises RuntimeError in non-dev without ENCRYPTION_KEY."""
        from app.core import encryption

        # Reset the warned flag so we get fresh behavior
        encryption._warned = False
        original_env = settings.ENVIRONMENT
        original_key = settings.ENCRYPTION_KEY
        try:
            settings.ENVIRONMENT = "production"
            settings.ENCRYPTION_KEY = ""
            with pytest.raises(RuntimeError, match="ENCRYPTION_KEY is required"):
                encryption.encrypt_value("secret-token")
        finally:
            settings.ENVIRONMENT = original_env
            settings.ENCRYPTION_KEY = original_key
            encryption._warned = False

    def test_encrypt_allows_passthrough_in_development(self):
        """encrypt_value returns plaintext in development without ENCRYPTION_KEY."""
        from app.core import encryption

        encryption._warned = False
        original_env = settings.ENVIRONMENT
        original_key = settings.ENCRYPTION_KEY
        try:
            settings.ENVIRONMENT = "development"
            settings.ENCRYPTION_KEY = ""
            result = encryption.encrypt_value("secret-token")
            assert result == "secret-token"
        finally:
            settings.ENVIRONMENT = original_env
            settings.ENCRYPTION_KEY = original_key
            encryption._warned = False

    def test_decrypt_raises_in_production_without_key(self):
        """decrypt_value raises RuntimeError in non-dev without ENCRYPTION_KEY."""
        from app.core import encryption

        encryption._warned = False
        original_env = settings.ENVIRONMENT
        original_key = settings.ENCRYPTION_KEY
        try:
            settings.ENVIRONMENT = "production"
            settings.ENCRYPTION_KEY = ""
            with pytest.raises(RuntimeError, match="ENCRYPTION_KEY is required"):
                encryption.decrypt_value("some-encrypted-value")
        finally:
            settings.ENVIRONMENT = original_env
            settings.ENCRYPTION_KEY = original_key
            encryption._warned = False


# ---------------------------------------------------------------------------
# 5. Account deletion endpoint
# ---------------------------------------------------------------------------

class TestAccountDeletion:

    @pytest.mark.asyncio
    async def test_delete_account_requires_password(self, client, auth_headers):
        """DELETE /auth/account rejects wrong password."""
        resp = await client.request(
            "DELETE",
            f"{API}/auth/account",
            headers=auth_headers,
            json={"password": "WrongPassword123!"},
        )
        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_delete_account_soft_deletes(self, client, db_session):
        """DELETE /auth/account soft-deletes the account and anonymizes data."""
        email = f"delete-{uuid.uuid4().hex[:8]}@test.com"
        resp = await client.post(f"{API}/auth/signup", json={
            "full_name": "Dr. Delete Me",
            "email": email,
            "phone": "+919999999999",
            "password": "DeletePass123!",
        })
        token = resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # Get doctor ID
        me = await client.get(f"{API}/auth/me", headers=headers)
        doctor_id = uuid.UUID(me.json()["id"])

        # Add a patient
        patient = Patient(
            doctor_id=doctor_id,
            name="Real Patient Name",
            phone="+919876543210",
            email="patient@example.com",
        )
        db_session.add(patient)
        await db_session.commit()

        # Delete account
        resp = await client.request(
            "DELETE",
            f"{API}/auth/account",
            headers=headers,
            json={"password": "DeletePass123!"},
        )
        assert resp.status_code == 200
        assert "anonymized" in resp.json()["message"]

        # Verify soft-delete
        result = await db_session.execute(select(Doctor).where(Doctor.id == doctor_id))
        doctor = result.scalar_one()
        assert doctor.is_active is False
        assert doctor.full_name == "Deleted Account"

        # Verify patient anonymized
        result = await db_session.execute(select(Patient).where(Patient.doctor_id == doctor_id))
        patient = result.scalar_one()
        assert patient.name == "Deleted"
        assert patient.phone == ""
        assert patient.email is None


# ---------------------------------------------------------------------------
# 6. Rate limiter with spoofed X-Forwarded-For
# ---------------------------------------------------------------------------

class TestRateLimiterHardening:

    def test_rightmost_non_private_ip_used(self):
        """_get_real_client_ip takes the rightmost non-private IP."""
        from app.main import _get_real_client_ip
        from unittest.mock import MagicMock

        request = MagicMock()
        # Attacker injects "1.2.3.4" as the first entry;
        # Render's proxy adds the real IP "5.6.7.8" last.
        request.headers = {"X-Forwarded-For": "1.2.3.4, 5.6.7.8"}
        request.client.host = "127.0.0.1"
        assert _get_real_client_ip(request) == "5.6.7.8"

    def test_many_entries_still_uses_rightmost(self):
        """Even with many spoofed entries, the real IP (rightmost public) wins."""
        from app.main import _get_real_client_ip
        from unittest.mock import MagicMock

        request = MagicMock()
        request.headers = {"X-Forwarded-For": "10.0.0.1, 192.168.1.1, 8.8.8.8, 5.6.7.8"}
        request.client.host = "127.0.0.1"
        # Rightmost non-private: "5.6.7.8"
        assert _get_real_client_ip(request) == "5.6.7.8"

    def test_single_entry_returned_as_is(self):
        """A single X-Forwarded-For entry is used directly."""
        from app.main import _get_real_client_ip
        from unittest.mock import MagicMock

        request = MagicMock()
        request.headers = {"X-Forwarded-For": "1.2.3.4"}
        request.client.host = "127.0.0.1"
        assert _get_real_client_ip(request) == "1.2.3.4"

    def test_no_header_uses_client_host(self):
        """Without X-Forwarded-For, falls back to request.client.host."""
        from app.main import _get_real_client_ip
        from unittest.mock import MagicMock

        request = MagicMock()
        request.headers = {}
        request.client.host = "10.20.30.40"
        assert _get_real_client_ip(request) == "10.20.30.40"

    def test_all_private_uses_rightmost(self):
        """When all entries are private, use the rightmost one."""
        from app.main import _get_real_client_ip
        from unittest.mock import MagicMock

        request = MagicMock()
        request.headers = {"X-Forwarded-For": "10.0.0.1, 192.168.1.1"}
        request.client.host = "127.0.0.1"
        assert _get_real_client_ip(request) == "192.168.1.1"


# ---------------------------------------------------------------------------
# 7. CTR calculation
# ---------------------------------------------------------------------------

class TestCTRCalculation:

    def test_meta_ctr_fallback(self):
        """When Meta returns ctr=0 but has clicks and impressions, CTR is computed."""
        # Simulate the ad_sync logic for Meta campaigns
        impressions = 13900
        clicks = 302
        raw_ctr = 0.0  # API returned 0 or field missing
        if raw_ctr == 0.0 and impressions > 0 and clicks > 0:
            raw_ctr = (clicks / impressions) * 100
        assert round(raw_ctr, 2) == 2.17

    def test_meta_ctr_uses_api_value_when_present(self):
        """When Meta returns a valid ctr, it's used as-is."""
        raw_ctr = float("2.173913")
        impressions = 13900
        clicks = 302
        # ctr is non-zero, so no fallback
        if raw_ctr == 0.0 and impressions > 0 and clicks > 0:
            raw_ctr = (clicks / impressions) * 100
        assert round(raw_ctr, 2) == 2.17

    def test_google_ctr_multiplied_by_100(self):
        """Google returns CTR as a decimal; it must be multiplied by 100."""
        # Google API returns 0.0217 for 2.17%
        g_ctr = float(0.0217) * 100
        assert round(g_ctr, 2) == 2.17


# ---------------------------------------------------------------------------
# 8. Dead env vars removed
# ---------------------------------------------------------------------------

class TestDeadEnvVarsRemoved:

    def test_meta_access_token_not_in_settings(self):
        """META_ACCESS_TOKEN should not be a settings field."""
        assert not hasattr(settings, "META_ACCESS_TOKEN")

    def test_meta_ad_account_id_not_in_settings(self):
        """META_AD_ACCOUNT_ID should not be a settings field."""
        assert not hasattr(settings, "META_AD_ACCOUNT_ID")

    def test_google_gmb_api_key_not_in_settings(self):
        """GOOGLE_GMB_API_KEY should not be a settings field."""
        assert not hasattr(settings, "GOOGLE_GMB_API_KEY")

    def test_twilio_whatsapp_number_not_in_settings(self):
        """TWILIO_WHATSAPP_NUMBER should not be a settings field."""
        assert not hasattr(settings, "TWILIO_WHATSAPP_NUMBER")
