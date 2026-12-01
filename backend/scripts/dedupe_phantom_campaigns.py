#!/usr/bin/env python3
"""Identify and archive phantom campaigns created by repeated /launch calls.

Phantom campaigns share the same doctor_id + platform and were created within
minutes of each other.  This script keeps the newest campaign per
doctor+platform combination and marks the rest COMPLETED so they stop
appearing in the dashboard and AI recommendations.

Usage:
    # Dry run — prints what would be archived
    python dedupe_phantom_campaigns.py

    # Actually archive duplicates
    python dedupe_phantom_campaigns.py --confirm

Requires DATABASE_URL in the environment.
"""

import argparse
import os
import sys
from collections import defaultdict

import sqlalchemy as sa
from sqlalchemy import create_engine, text


def _get_engine():
    url = os.environ.get("DATABASE_URL", "")
    if not url:
        print("ERROR: DATABASE_URL is not set.", file=sys.stderr)
        sys.exit(1)
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql://", 1)
    return create_engine(url)


def run(confirm: bool = False):
    engine = _get_engine()

    with engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT id, doctor_id, platform, name, status, daily_budget,
                   impressions, clicks, spend, created_at, platform_campaign_id
            FROM campaigns
            ORDER BY doctor_id, platform, created_at DESC
        """)).fetchall()

        groups = defaultdict(list)
        for r in rows:
            key = (str(r[1]), r[2])  # (doctor_id, platform)
            groups[key].append(r)

        to_archive = []
        for (doctor_id, platform), campaigns in groups.items():
            if len(campaigns) <= 1:
                continue

            keep = campaigns[0]
            for dup in campaigns[1:]:
                cid, _, _, name, status, budget, impr, clicks, spend, created, platform_id = dup
                has_real_data = (impr or 0) > 0 or (spend or 0) > 0 or platform_id is not None
                if has_real_data and status not in ("COMPLETED", "ERROR"):
                    continue
                if status == "COMPLETED":
                    continue
                to_archive.append({
                    "id": cid,
                    "doctor_id": doctor_id,
                    "platform": platform,
                    "name": name,
                    "status": status,
                    "created_at": created,
                    "kept": keep[3],
                })

        print("=" * 60)
        print("PHANTOM CAMPAIGN DEDUP" + (" — DRY RUN" if not confirm else " — ARCHIVING"))
        print("=" * 60)
        print(f"\nTotal campaigns: {len(rows)}")
        print(f"Doctor+platform groups with duplicates: {sum(1 for g in groups.values() if len(g) > 1)}")
        print(f"Phantom campaigns to archive: {len(to_archive)}")

        if to_archive:
            print("\nCampaigns to archive (mark COMPLETED):")
            for a in to_archive[:20]:
                print(f"  {a['platform']:10s}  {a['name']:50s}  "
                      f"status={a['status']:15s}  created={a['created_at']}  "
                      f"(keeping: {a['kept'][:40]})")
            if len(to_archive) > 20:
                print(f"  ... and {len(to_archive) - 20} more")

        if not confirm:
            print("\n-> This was a DRY RUN. Run with --confirm to archive.")
            return

        archived = 0
        for a in to_archive:
            conn.execute(text(
                "UPDATE campaigns SET status = 'COMPLETED' WHERE id = :id"
            ), {"id": a["id"]})
            archived += 1

        print(f"\nArchived {archived} phantom campaigns.")
        print("Done.")


def main():
    parser = argparse.ArgumentParser(
        description="Deduplicate phantom campaigns created by repeated /launch calls."
    )
    parser.add_argument(
        "--confirm", action="store_true",
        help="Actually archive duplicates. Without this flag, dry run only.",
    )
    args = parser.parse_args()
    run(confirm=args.confirm)


if __name__ == "__main__":
    main()
