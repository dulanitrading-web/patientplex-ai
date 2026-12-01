#!/usr/bin/env python3
"""Purge synthetic data seeded by the now-removed /seed/initialize endpoint.

The seeder created patients with generated phone numbers, batch-inserted
appointments, conversations and conversion events, and local-only campaigns
named PP_<clinic>_<specialty>_<city>.  The rows carry no marker column, so
this script identifies them by the signals the seeder left:

  - Patients whose name matches "Patient N" (literal fallback names).
  - Patients whose phone matches the _random_phone() pattern: +91 followed
    by one of the seeder's 17 two-digit prefixes and then 8 random digits.
  - Patients created in a tight batch window (>= 10 within 10 minutes).
  - Campaigns whose name matches PP_<anything> (the seeder's naming pattern)
    and that have a NULL platform_campaign_id (never reached the ad platform).

FK-dependent rows (conversion_events, call_logs referencing seeded
appointments/conversations, message_deliveries, appointments, conversations)
are removed before their parents.

Usage:
    # Dry run — prints what it would delete, never touches data
    python purge_seeded_data.py

    # Actually delete, for a specific clinic
    python purge_seeded_data.py --confirm "Bhardwaj Dental Clinic"

Requires DATABASE_URL in the environment (the same one Render uses).
"""

import argparse
import os
import re
import sys
from collections import defaultdict
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy import create_engine, text

SEEDER_PHONE_PREFIXES = {
    "98", "99", "97", "96", "95", "94", "93", "91", "90",
    "88", "87", "86", "85", "84", "78", "77", "76",
}

PATIENT_N_RE = re.compile(r"^Patient \d+$")
SEEDER_PHONE_RE = re.compile(r"^\+91(" + "|".join(SEEDER_PHONE_PREFIXES) + r")\d{8}$")
PP_CAMPAIGN_RE = re.compile(r"^PP_", re.IGNORECASE)

BATCH_WINDOW = timedelta(minutes=10)
BATCH_MIN_SIZE = 10


def _get_engine():
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print("ERROR: DATABASE_URL is not set.", file=sys.stderr)
        sys.exit(1)
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return create_engine(url)


def _find_seeded_patients(conn):
    """Return (definite_ids, ambiguous_rows) for seeded patients."""
    rows = conn.execute(text("""
        SELECT id, doctor_id, name, phone, created_at, total_revenue
        FROM patients
        ORDER BY created_at
    """)).fetchall()

    definite = set()
    ambiguous = []
    doctor_batches = defaultdict(list)

    for r in rows:
        pid, doctor_id, name, phone, created_at, revenue = r
        is_patient_n = bool(PATIENT_N_RE.match(name))
        is_seeder_phone = bool(SEEDER_PHONE_RE.match(phone))

        if is_patient_n:
            definite.add(pid)
        elif is_seeder_phone:
            doctor_batches[doctor_id].append((pid, name, phone, created_at, revenue))

    for doctor_id, group in doctor_batches.items():
        group.sort(key=lambda x: x[3])
        i = 0
        while i < len(group):
            batch_start = group[i][3]
            batch = [group[i]]
            j = i + 1
            while j < len(group) and (group[j][3] - batch_start) <= BATCH_WINDOW:
                batch.append(group[j])
                j += 1

            if len(batch) >= BATCH_MIN_SIZE:
                for pid, name, phone, created_at, revenue in batch:
                    definite.add(pid)
            else:
                for pid, name, phone, created_at, revenue in batch:
                    ambiguous.append({
                        "id": pid, "name": name, "phone": phone,
                        "created_at": created_at, "revenue": revenue,
                        "reason": "seeder-pattern phone but not in a batch",
                    })
            i = j

    return definite, ambiguous


def _find_seeded_campaigns(conn):
    """Return (definite_ids, ambiguous_rows) for seeded campaigns."""
    rows = conn.execute(text("""
        SELECT id, doctor_id, name, platform_campaign_id, status, daily_budget, created_at
        FROM campaigns
    """)).fetchall()

    definite = set()
    ambiguous = []

    for r in rows:
        cid, doctor_id, name, platform_id, status, budget, created_at = r
        if PP_CAMPAIGN_RE.match(name or "") and platform_id is None:
            definite.add(cid)
        elif PP_CAMPAIGN_RE.match(name or "") and platform_id is not None:
            ambiguous.append({
                "id": cid, "name": name, "platform_id": platform_id,
                "status": status, "reason": "PP_ name but has a platform ID — may be real",
            })

    return definite, ambiguous


def _get_dashboard_aggregates(conn, clinic_name=None):
    """Return (patient_count, appointment_count, total_revenue) for display."""
    where = ""
    params = {}
    if clinic_name:
        where = "WHERE d.clinic_name = :clinic"
        params["clinic"] = clinic_name

    patient_count = conn.execute(text(f"""
        SELECT COUNT(*) FROM patients p
        JOIN doctors d ON d.id = p.doctor_id {where}
    """), params).scalar()

    appt_count = conn.execute(text(f"""
        SELECT COUNT(*) FROM appointments a
        JOIN doctors d ON d.id = a.doctor_id {where}
    """), params).scalar()

    total_revenue = conn.execute(text(f"""
        SELECT COALESCE(SUM(p.total_revenue), 0) FROM patients p
        JOIN doctors d ON d.id = p.doctor_id {where}
    """), params).scalar()

    return patient_count, appt_count, total_revenue


def run(confirm_clinic=None):
    engine = _get_engine()
    dry_run = confirm_clinic is None

    with engine.begin() as conn:
        patient_ids, patient_ambiguous = _find_seeded_patients(conn)
        campaign_ids, campaign_ambiguous = _find_seeded_campaigns(conn)

        if not patient_ids and not campaign_ids:
            print("No seeded data found.")
            return

        if confirm_clinic:
            clinic_exists = conn.execute(
                text("SELECT COUNT(*) FROM doctors WHERE clinic_name = :name"),
                {"name": confirm_clinic},
            ).scalar()
            if not clinic_exists:
                print(f"ERROR: No clinic named '{confirm_clinic}' found.", file=sys.stderr)
                sys.exit(1)

            clinic_doctor_ids = [
                r[0] for r in conn.execute(
                    text("SELECT id FROM doctors WHERE clinic_name = :name"),
                    {"name": confirm_clinic},
                ).fetchall()
            ]
            patient_ids = {
                pid for pid in patient_ids
                if conn.execute(
                    text("SELECT doctor_id FROM patients WHERE id = :id"),
                    {"id": pid},
                ).scalar() in clinic_doctor_ids
            }
            campaign_ids = {
                cid for cid in campaign_ids
                if conn.execute(
                    text("SELECT doctor_id FROM campaigns WHERE id = :id"),
                    {"id": cid},
                ).scalar() in clinic_doctor_ids
            }

        # Find dependent rows
        appt_ids = set()
        conv_ids = set()
        if patient_ids:
            pid_list = ", ".join(f"'{p}'" for p in patient_ids)

            conv_rows = conn.execute(text(f"""
                SELECT id FROM conversations
                WHERE patient_phone IN (SELECT phone FROM patients WHERE id IN ({pid_list}))
                AND doctor_id IN (SELECT doctor_id FROM patients WHERE id IN ({pid_list}))
            """)).fetchall()
            conv_ids = {r[0] for r in conv_rows}

            appt_rows = conn.execute(text(f"""
                SELECT id FROM appointments
                WHERE patient_phone IN (SELECT phone FROM patients WHERE id IN ({pid_list}))
                AND doctor_id IN (SELECT doctor_id FROM patients WHERE id IN ({pid_list}))
            """)).fetchall()
            appt_ids = {r[0] for r in appt_rows}

        # --- Report ---
        before = _get_dashboard_aggregates(conn, confirm_clinic)
        print("=" * 60)
        print("SEEDED DATA PURGE" + (" — DRY RUN" if dry_run else " — LIVE DELETE"))
        if confirm_clinic:
            print(f"Clinic: {confirm_clinic}")
        print("=" * 60)

        print(f"\nPatients to delete:        {len(patient_ids)}")
        print(f"Conversations to delete:   {len(conv_ids)}")
        print(f"Appointments to delete:    {len(appt_ids)}")
        print(f"Campaigns to delete:       {len(campaign_ids)}")

        if patient_ids:
            samples = conn.execute(text(
                "SELECT name, phone, total_revenue, created_at FROM patients WHERE id IN ("
                + ", ".join(f"'{p}'" for p in list(patient_ids)[:5])
                + ")"
            )).fetchall()
            print("\nSample patients to delete:")
            for s in samples:
                print(f"  {s[0]:25s}  {s[1]}  revenue={s[2]:.0f}  created={s[3]}")

        if campaign_ids:
            samples = conn.execute(text(
                "SELECT name, status, daily_budget, created_at FROM campaigns WHERE id IN ("
                + ", ".join(f"'{c}'" for c in list(campaign_ids)[:5])
                + ")"
            )).fetchall()
            print("\nSample campaigns to delete:")
            for s in samples:
                print(f"  {s[0]:50s}  status={s[1]}  budget={s[2]}  created={s[3]}")

        if patient_ambiguous or campaign_ambiguous:
            print(f"\n⚠ AMBIGUOUS ROWS (not deleted, review manually):")
            for a in patient_ambiguous[:10]:
                print(f"  Patient: {a['name']:25s}  {a['phone']}  reason: {a['reason']}")
            for a in campaign_ambiguous[:10]:
                print(f"  Campaign: {a['name']:50s}  reason: {a['reason']}")
            remaining = len(patient_ambiguous) + len(campaign_ambiguous) - 20
            if remaining > 0:
                print(f"  ... and {remaining} more")

        print(f"\nBefore: {before[0]} patients, {before[1]} appointments, "
              f"₹{before[2]:,.0f} revenue")

        if dry_run:
            print("\n→ This was a DRY RUN. No data was changed.")
            print("  To delete, run with: --confirm \"<clinic name>\"")
            return

        # --- Delete in FK-safe order ---
        deleted = {}

        # 1. ConversionEvents referencing seeded patients/appointments
        if patient_ids:
            pid_list = ", ".join(f"'{p}'" for p in patient_ids)
            r = conn.execute(text(f"""
                DELETE FROM conversion_events
                WHERE patient_phone IN (SELECT phone FROM patients WHERE id IN ({pid_list}))
                AND doctor_id IN (SELECT doctor_id FROM patients WHERE id IN ({pid_list}))
            """))
            deleted["conversion_events"] = r.rowcount

        # 2. MessageDeliveries referencing seeded appointments/conversations
        if appt_ids:
            aid_list = ", ".join(f"'{a}'" for a in appt_ids)
            conn.execute(text(f"""
                UPDATE message_deliveries SET appointment_id = NULL
                WHERE appointment_id IN ({aid_list})
            """))
        if conv_ids:
            cid_list = ", ".join(f"'{c}'" for c in conv_ids)
            conn.execute(text(f"""
                UPDATE message_deliveries SET conversation_id = NULL
                WHERE conversation_id IN ({cid_list})
            """))

        # 3. CallLogs referencing seeded appointments/conversations
        if appt_ids:
            aid_list = ", ".join(f"'{a}'" for a in appt_ids)
            conn.execute(text(f"""
                UPDATE call_logs SET appointment_id = NULL
                WHERE appointment_id IN ({aid_list})
            """))
        if conv_ids:
            cid_list = ", ".join(f"'{c}'" for c in conv_ids)
            conn.execute(text(f"""
                UPDATE call_logs SET conversation_id = NULL
                WHERE conversation_id IN ({cid_list})
            """))

        # 4. Appointments
        if appt_ids:
            aid_list = ", ".join(f"'{a}'" for a in appt_ids)
            r = conn.execute(text(f"DELETE FROM appointments WHERE id IN ({aid_list})"))
            deleted["appointments"] = r.rowcount

        # 5. Conversations
        if conv_ids:
            cid_list = ", ".join(f"'{c}'" for c in conv_ids)
            r = conn.execute(text(f"DELETE FROM conversations WHERE id IN ({cid_list})"))
            deleted["conversations"] = r.rowcount

        # 6. Patients
        if patient_ids:
            pid_list = ", ".join(f"'{p}'" for p in patient_ids)
            r = conn.execute(text(f"DELETE FROM patients WHERE id IN ({pid_list})"))
            deleted["patients"] = r.rowcount

        # 7. Optimization suggestions referencing seeded campaigns
        if campaign_ids:
            cid_list = ", ".join(f"'{c}'" for c in campaign_ids)
            conn.execute(text(f"""
                DELETE FROM optimization_suggestions
                WHERE campaign_id IN ({cid_list})
            """))

        # 8. Campaigns
        if campaign_ids:
            cid_list = ", ".join(f"'{c}'" for c in campaign_ids)
            r = conn.execute(text(f"DELETE FROM campaigns WHERE id IN ({cid_list})"))
            deleted["campaigns"] = r.rowcount

        after = _get_dashboard_aggregates(conn, confirm_clinic)

        print("\nDeleted:")
        for table, count in deleted.items():
            print(f"  {table}: {count}")

        print(f"\nAfter:  {after[0]} patients, {after[1]} appointments, "
              f"₹{after[2]:,.0f} revenue")

        print("\n✓ Purge complete (committed).")


def main():
    parser = argparse.ArgumentParser(
        description="Purge synthetic data seeded by the /seed/initialize endpoint."
    )
    parser.add_argument(
        "--confirm", metavar="CLINIC_NAME",
        help="Actually delete seeded data for this clinic. Without this flag, "
             "the script does a dry run only.",
    )
    args = parser.parse_args()
    run(confirm_clinic=args.confirm)


if __name__ == "__main__":
    main()
