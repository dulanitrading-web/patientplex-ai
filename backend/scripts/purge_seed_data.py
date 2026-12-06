#!/usr/bin/env python3
"""Purge seed data from the production database.

Identifies and removes rows created by backend/app/api/v1/seed.py:
  - Patients with names matching "Patient \\d+"
  - Patients with phone numbers matching the seed _random_phone() pattern
  - Patients created in a batch (many within seconds of each other)
  - Appointments linked to seeded patients
  - Conversations linked to seeded patient phone numbers

Usage:
    # Dry run (default) -- report what would be deleted
    python -m scripts.purge_seed_data

    # Actually delete
    python -m scripts.purge_seed_data --execute

Requires DATABASE_URL in environment.
"""

import argparse
import logging
import os
import re
import sys

import psycopg2
import psycopg2.extras

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

# The seed script _random_phone() generates numbers like:
#   +91 + prefix(2 digits from PREFIXES) + 8 random digits
# Prefixes: 98, 99, 97, 96, 95, 94, 93, 91, 90, 88, 87, 86, 85, 84, 78, 77, 76
SEED_PHONE_PREFIXES = ("98", "99", "97", "96", "95", "94", "93", "91", "90",
                       "88", "87", "86", "85", "84", "78", "77", "76")
# Full pattern: +91 + one of those prefixes + exactly 8 digits
SEED_PHONE_RE = re.compile(
    r"^\+91(" + "|".join(SEED_PHONE_PREFIXES) + r")\d{8}$"
)

# Patient names generated when the seed runs out of INDIAN_NAMES
SEED_NAME_RE = re.compile(r"^Patient \d+$")

# Batch detection: if more than this many patients share the same created_at
# truncated to the minute, they were likely seeded.
BATCH_THRESHOLD = 5


def _get_sync_url() -> str:
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        logger.error("DATABASE_URL environment variable is required")
        sys.exit(1)
    return (
        db_url.replace("postgresql+asyncpg://", "postgresql://")
        .replace("asyncpg://", "postgresql://")
    )


def _find_seeded_patient_ids(cur) -> set:
    """Identify patient IDs that look like seed data."""
    seeded_ids: set = set()

    # 1. Patients with names matching "Patient \\d+"
    cur.execute("SELECT id, name FROM patients WHERE name ~ '^Patient \\d+$'")
    for row in cur.fetchall():
        seeded_ids.add(row["id"])
        logger.info("  [name-pattern] patient %s: %s", row["id"], row["name"])

    # 2. Patients with phone numbers matching the _random_phone() pattern
    #    All Indian mobiles use these prefixes, so also require batch creation.
    #    We identify phones that match the pattern AND were part of a batch.
    cur.execute("SELECT id, phone, name, created_at FROM patients")
    all_patients = cur.fetchall()
    phone_match_ids = set()
    for row in all_patients:
        if SEED_PHONE_RE.match(row["phone"] or ""):
            phone_match_ids.add(row["id"])

    # 3. Batch detection: patients created within the same minute window
    cur.execute("""
        SELECT date_trunc('minute', created_at) AS batch_minute,
               COUNT(*) AS cnt,
               ARRAY_AGG(id) AS ids
        FROM patients
        GROUP BY date_trunc('minute', created_at)
        HAVING COUNT(*) >= %s
    """, (BATCH_THRESHOLD,))
    batch_ids: set = set()
    for row in cur.fetchall():
        for pid in row["ids"]:
            batch_ids.add(pid)
            logger.info("  [batch-created] patient %s in batch at %s (%d patients)",
                        pid, row["batch_minute"], row["cnt"])

    # Patients that match phone pattern AND are part of a batch are almost
    # certainly seeded.
    phone_and_batch = phone_match_ids & batch_ids
    for pid in phone_and_batch:
        if pid not in seeded_ids:
            seeded_ids.add(pid)
            logger.info("  [phone+batch] patient %s", pid)

    # Also add all name-pattern matches (already added above)
    # And all batch-created patients that also have the is_seeded flag
    cur.execute("SELECT id FROM patients WHERE is_seeded = TRUE")
    for row in cur.fetchall():
        if row["id"] not in seeded_ids:
            seeded_ids.add(row["id"])
            logger.info("  [is_seeded flag] patient %s", row["id"])

    return seeded_ids


def _find_linked_rows(cur, patient_ids: set) -> tuple:
    """Find appointments and conversations linked to seeded patients."""
    if not patient_ids:
        return [], []

    # Get phones of seeded patients
    placeholders = ",".join(["%s"] * len(patient_ids))
    cur.execute(
        f"SELECT DISTINCT phone FROM patients WHERE id IN ({placeholders})",
        list(patient_ids),
    )
    phones = [row["phone"] for row in cur.fetchall()]

    # Appointments linked to seeded patients (by phone)
    appointment_ids = []
    if phones:
        phone_placeholders = ",".join(["%s"] * len(phones))
        cur.execute(
            f"SELECT id, patient_name, patient_phone FROM appointments "
            f"WHERE patient_phone IN ({phone_placeholders})",
            phones,
        )
        for row in cur.fetchall():
            appointment_ids.append(row["id"])
            logger.info("  [appointment] %s for %s (%s)",
                        row["id"], row["patient_name"], row["patient_phone"])

    # Conversations linked to seeded patient phones
    conversation_ids = []
    if phones:
        cur.execute(
            f"SELECT id, patient_name, patient_phone FROM conversations "
            f"WHERE patient_phone IN ({phone_placeholders})",
            phones,
        )
        for row in cur.fetchall():
            conversation_ids.append(row["id"])
            logger.info("  [conversation] %s for %s (%s)",
                        row["id"], row["patient_name"], row["patient_phone"])

    return appointment_ids, conversation_ids


def run(execute: bool = False):
    sync_url = _get_sync_url()
    conn = psycopg2.connect(sync_url, cursor_factory=psycopg2.extras.RealDictCursor)
    conn.autocommit = False

    try:
        cur = conn.cursor()

        # Check if is_seeded column exists (may not exist on older schemas)
        cur.execute("""
            SELECT 1 FROM information_schema.columns
            WHERE table_name = 'patients' AND column_name = 'is_seeded'
        """)
        has_is_seeded = cur.fetchone() is not None
        if not has_is_seeded:
            logger.warning("patients.is_seeded column not found; skipping flag-based detection")

        logger.info("=== Identifying seeded patients ===")
        patient_ids = _find_seeded_patient_ids(cur)

        logger.info("=== Finding linked appointments and conversations ===")
        appointment_ids, conversation_ids = _find_linked_rows(cur, patient_ids)

        # Summary
        logger.info("=" * 60)
        mode = "EXECUTE" if execute else "DRY RUN"
        logger.info("[%s] Would delete: %d patients, %d appointments, %d conversations",
                    mode, len(patient_ids), len(appointment_ids), len(conversation_ids))
        logger.info("=" * 60)

        if not execute:
            logger.info("Run with --execute to actually delete these rows.")
            conn.rollback()
            return

        # Delete in correct FK order
        if conversation_ids:
            placeholders = ",".join(["%s"] * len(conversation_ids))
            # Clear conversation_id on appointments before deleting conversations
            cur.execute(
                f"UPDATE appointments SET conversation_id = NULL "
                f"WHERE conversation_id IN ({placeholders})",
                conversation_ids,
            )
            cur.execute(
                f"DELETE FROM conversations WHERE id IN ({placeholders})",
                conversation_ids,
            )
            logger.info("Deleted %d conversations", len(conversation_ids))

        if appointment_ids:
            placeholders = ",".join(["%s"] * len(appointment_ids))
            cur.execute(
                f"DELETE FROM appointments WHERE id IN ({placeholders})",
                appointment_ids,
            )
            logger.info("Deleted %d appointments", len(appointment_ids))

        if patient_ids:
            placeholders = ",".join(["%s"] * len(patient_ids))
            cur.execute(
                f"DELETE FROM patients WHERE id IN ({placeholders})",
                list(patient_ids),
            )
            logger.info("Deleted %d patients", len(patient_ids))

        conn.commit()
        logger.info("Transaction committed successfully.")

    except Exception:
        conn.rollback()
        logger.exception("Error during purge; transaction rolled back.")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Purge seed data from the database")
    parser.add_argument(
        "--execute",
        action="store_true",
        default=False,
        help="Actually delete rows (default is dry-run mode)",
    )
    args = parser.parse_args()
    run(execute=args.execute)
