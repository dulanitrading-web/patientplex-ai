#!/usr/bin/env bash
# Render build script
set -o errexit

pip install -r requirements.txt

# Run database migrations — add new columns to existing tables
# This runs BEFORE the app starts so all columns exist when SQLAlchemy queries them
python - <<'PYTHON'
import os, sys
db_url = os.environ.get('DATABASE_URL', '')
if not db_url:
    sys.exit('DATABASE_URL is required for deployment migrations')

# Convert asyncpg URL to psycopg2 for sync operations
sync_url = db_url.replace('postgresql+asyncpg://', 'postgresql://').replace('asyncpg://', 'postgresql://')

import psycopg2
conn = psycopg2.connect(sync_url)
conn.autocommit = False
cur = conn.cursor()
# Serialize migration runners and fail rather than block indefinitely.
cur.execute("SET LOCAL lock_timeout = '30s'")
cur.execute("SELECT pg_advisory_xact_lock(1885434996, 1)")

# Add new columns to doctors table
columns = [
    ('google_ads_customer_id', 'VARCHAR(20)'),
    ('google_ads_refresh_token', 'TEXT'),
    ('google_ads_connected', 'BOOLEAN DEFAULT FALSE'),
    ('meta_ads_access_token', 'TEXT'),
    ('meta_ads_account_id', 'VARCHAR(100)'),
    ('meta_ads_page_id', 'VARCHAR(100)'),
    ('meta_ads_connected', 'BOOLEAN DEFAULT FALSE'),
    ('twilio_phone_number', 'VARCHAR(20)'),
    ('reset_token', 'VARCHAR(100)'),
    ('reset_token_expires', 'TIMESTAMPTZ'),
    ('email_verified', 'BOOLEAN DEFAULT FALSE'),
    ('verification_token', 'VARCHAR(100)'),
    ('verification_token_expires', 'TIMESTAMPTZ'),
]

for col_name, col_type in columns:
    cur.execute(f'ALTER TABLE doctors ADD COLUMN IF NOT EXISTS {col_name} {col_type}')
    print(f'  ✓ doctors.{col_name} — OK')

# Add new enum values
for val in ('CHATGPT', 'INSTAGRAM', 'GMB', 'WHATSAPP'):
    cur.execute(f"ALTER TYPE ad_platform_enum ADD VALUE IF NOT EXISTS '{val}'")
    print(f'  ✓ enum {val} — OK')

# Migration 005: Add appointment tracking fields
for col_name, col_type in [
    ('source', "VARCHAR(50) DEFAULT 'Walk-in' NOT NULL"),
    ('revenue_amount', 'FLOAT'),
    ('treatment_done', 'VARCHAR(255)'),
    ('patient_email', 'VARCHAR(255)'),
]:
    cur.execute(f'ALTER TABLE appointments ADD COLUMN IF NOT EXISTS {col_name} {col_type}')
    print(f'  ✓ appointments.{col_name} — OK')

# Migration 006: Create staff_role_enum and clinic_staff table
cur.execute("""
    DO $$
    BEGIN
        CREATE TYPE staff_role_enum AS ENUM (
            'OWNER', 'DOCTOR', 'SPECIALIST', 'HYGIENIST', 'ASSISTANT'
        );
    EXCEPTION WHEN duplicate_object THEN NULL;
    END
    $$;
""")
print('  ✓ staff_role_enum — OK')

cur.execute("""
    CREATE TABLE IF NOT EXISTS clinic_staff (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        doctor_id UUID NOT NULL REFERENCES doctors(id),
        full_name VARCHAR(255) NOT NULL,
        title VARCHAR(100) DEFAULT 'Dr.',
        specialty VARCHAR(100) NOT NULL,
        role staff_role_enum DEFAULT 'DOCTOR',
        phone VARCHAR(20),
        email VARCHAR(255),
        photo_url TEXT,
        services JSONB,
        weekly_schedule JSONB,
        slot_duration_minutes INTEGER DEFAULT 30,
        max_patients_per_day INTEGER DEFAULT 20,
        google_calendar_id VARCHAR(255),
        google_calendar_connected BOOLEAN DEFAULT FALSE,
        is_active BOOLEAN DEFAULT TRUE,
        display_order INTEGER DEFAULT 0,
        calendar_color VARCHAR(7) DEFAULT '#10b981',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );
""")
print('  ✓ clinic_staff table — OK')

# Add staff_id to appointments
cur.execute('ALTER TABLE appointments ADD COLUMN IF NOT EXISTS staff_id UUID REFERENCES clinic_staff(id)')
print('  ✓ appointments.staff_id — OK')

# Migration 007: Create patients table
cur.execute("""
    CREATE TABLE IF NOT EXISTS patients (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        doctor_id UUID NOT NULL REFERENCES doctors(id),
        name VARCHAR(255) NOT NULL,
        phone VARCHAR(20) NOT NULL,
        email VARCHAR(255),
        source VARCHAR(50) DEFAULT 'Walk-in',
        first_visit_date TIMESTAMPTZ,
        utm_campaign VARCHAR(255),
        utm_source VARCHAR(255),
        total_visits INTEGER DEFAULT 0,
        total_revenue FLOAT DEFAULT 0,
        total_no_shows INTEGER DEFAULT 0,
        last_visit_date TIMESTAMPTZ,
        treatments JSONB,
        notes TEXT,
        tags JSONB,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        CONSTRAINT uq_patient_phone_clinic UNIQUE (doctor_id, phone)
    );
""")
print('  ✓ patients table — OK')

# Migration 008: Performance indexes
indexes = [
    ('ix_appointments_doctor_date', 'appointments', 'doctor_id, appointment_date'),
    ('ix_appointments_doctor_status', 'appointments', 'doctor_id, status'),
    ('ix_patients_doctor_phone', 'patients', 'doctor_id, phone'),
    ('ix_clinic_staff_doctor', 'clinic_staff', 'doctor_id, is_active'),
    ('ix_appointments_staff', 'appointments', 'staff_id'),
    ('ix_clinic_staff_doctor_id', 'clinic_staff', 'doctor_id'),
]
for idx_name, table, cols in indexes:
    cur.execute(f'CREATE INDEX IF NOT EXISTS {idx_name} ON {table} ({cols})')
    print(f'  ✓ index {idx_name} — OK')

# Migration 010: Outbound WhatsApp delivery tracking
cur.execute("""
    CREATE TABLE IF NOT EXISTS message_deliveries (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        doctor_id UUID NOT NULL REFERENCES doctors(id),
        appointment_id UUID REFERENCES appointments(id) ON DELETE SET NULL,
        conversation_id UUID REFERENCES conversations(id) ON DELETE SET NULL,
        channel VARCHAR(20) NOT NULL DEFAULT 'whatsapp',
        purpose VARCHAR(40) NOT NULL,
        provider_message_id VARCHAR(128) UNIQUE,
        recipient_last4 VARCHAR(4),
        status VARCHAR(20) NOT NULL,
        error_category VARCHAR(40),
        error_code INTEGER,
        error_detail VARCHAR(255),
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );
""")
for idx_name, cols in [
    ('ix_message_deliveries_doctor_id', 'doctor_id'),
    ('ix_message_deliveries_doctor_status', 'doctor_id, status'),
    ('ix_message_deliveries_appointment_purpose', 'appointment_id, purpose'),
]:
    cur.execute(f'CREATE INDEX IF NOT EXISTS {idx_name} ON message_deliveries ({cols})')
print('  ✓ message_deliveries table — OK')

# Migration 011: Ad platform sync state + provider campaign de-duplication
cur.execute("""
    CREATE TABLE IF NOT EXISTS ad_platform_syncs (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        doctor_id UUID NOT NULL REFERENCES doctors(id),
        platform VARCHAR(20) NOT NULL,
        account_id VARCHAR(64),
        account_name VARCHAR(255),
        currency VARCHAR(8),
        timezone VARCHAR(64),
        last_check_at TIMESTAMPTZ,
        last_check_ok BOOLEAN,
        last_sync_attempt_at TIMESTAMPTZ,
        last_successful_sync TIMESTAMPTZ,
        last_sync_campaign_count INTEGER,
        metrics_since VARCHAR(10),
        metrics_until VARCHAR(10),
        last_error_category VARCHAR(40),
        last_error_detail VARCHAR(255),
        last_error_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW(),
        CONSTRAINT uq_ad_platform_syncs_doctor_platform UNIQUE (doctor_id, platform)
    );
""")
cur.execute('CREATE INDEX IF NOT EXISTS ix_ad_platform_syncs_doctor_id ON ad_platform_syncs (doctor_id)')
print('  ✓ ad_platform_syncs table — OK')

# Unique provider campaign per clinic. Never deletes data: if legacy duplicate
# rows exist the index is skipped (the app upserts on the provider id anyway).
cur.execute("""
    SELECT COUNT(*) FROM (
        SELECT 1 FROM campaigns
        WHERE platform_campaign_id IS NOT NULL
        GROUP BY doctor_id, platform, platform_campaign_id
        HAVING COUNT(*) > 1
    ) d
""")
dupes = cur.fetchone()[0]
if dupes:
    print(f'  ! campaigns: {dupes} duplicated provider campaign ids; unique index skipped')
else:
    cur.execute(
        'CREATE UNIQUE INDEX IF NOT EXISTS uq_campaigns_doctor_platform_provider_id '
        'ON campaigns (doctor_id, platform, platform_campaign_id)'
    )
    print('  ✓ campaigns provider-id unique index — OK')

# Migration 012: WhatsApp marketing consent + last automated outreach
for col_sql in [
    "ADD COLUMN IF NOT EXISTS whatsapp_opt_out BOOLEAN NOT NULL DEFAULT FALSE",
    "ADD COLUMN IF NOT EXISTS opted_out_at TIMESTAMPTZ",
    "ADD COLUMN IF NOT EXISTS last_outreach_at TIMESTAMPTZ",
]:
    cur.execute(f"ALTER TABLE patients {col_sql}")
print('  ✓ patients consent/outreach columns — OK')

cur.execute("""
    SELECT a.atttypid = 'staff_role_enum'::regtype
    FROM pg_attribute a
    WHERE a.attrelid = 'clinic_staff'::regclass
      AND a.attname = 'role' AND NOT a.attisdropped
""")
if cur.fetchone() != (True,):
    sys.exit('clinic_staff.role must use staff_role_enum')
print('  ✓ clinic_staff.role schema verified')

# Migration 013: Per-clinician scheduling
cur.execute('ALTER TABLE clinic_staff ADD COLUMN IF NOT EXISTS time_off JSONB')
print('  ✓ clinic_staff.time_off — OK')
cur.execute('ALTER TABLE appointments ADD COLUMN IF NOT EXISTS calendar_sync_status VARCHAR(20)')
print('  ✓ appointments.calendar_sync_status — OK')
# One active booking per clinician per start time. Existing duplicates would make
# CREATE UNIQUE INDEX fail the deploy, so report them and skip until resolved.
cur.execute("""
    SELECT COUNT(*) FROM (
        SELECT 1 FROM appointments
        WHERE staff_id IS NOT NULL AND status IN ('CONFIRMED', 'REMINDED')
        GROUP BY staff_id, appointment_date, appointment_time
        HAVING COUNT(*) > 1
    ) dupes
""")
duplicate_slots = cur.fetchone()[0]
if duplicate_slots:
    print(f'  ! WARNING: {duplicate_slots} clinician slot(s) are double-booked; '
          'uq_appointments_staff_active_slot NOT created. Reschedule or cancel the '
          'duplicates and redeploy.')
else:
    cur.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_appointments_staff_active_slot
        ON appointments (staff_id, appointment_date, appointment_time)
        WHERE staff_id IS NOT NULL AND status IN ('CONFIRMED', 'REMINDED')
    """)
    print('  ✓ index uq_appointments_staff_active_slot — OK')

# Migration 014: Razorpay subscription payments
# Add new columns to subscriptions table
for col_name, col_type in [
    ('cancel_at_period_end', 'BOOLEAN DEFAULT FALSE'),
    ('grace_period_ends_at', 'TIMESTAMPTZ'),
]:
    cur.execute(f'ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS {col_name} {col_type}')
    print(f'  ✓ subscriptions.{col_name} — OK')

# Add razorpay_event_id to invoices for deduplication
cur.execute('ALTER TABLE invoices ADD COLUMN IF NOT EXISTS razorpay_event_id VARCHAR(255)')
print('  ✓ invoices.razorpay_event_id — OK')

# Add paid_at to invoices
cur.execute('ALTER TABLE invoices ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ')
print('  ✓ invoices.paid_at — OK')

# Add SCALE to plan_tier_enum
cur.execute("ALTER TYPE plan_tier_enum ADD VALUE IF NOT EXISTS 'SCALE'")
print('  ✓ plan_tier_enum SCALE — OK')

# Create processed_webhook_events table for idempotent webhook handling
cur.execute("""
    CREATE TABLE IF NOT EXISTS processed_webhook_events (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        razorpay_event_id VARCHAR(255) NOT NULL UNIQUE,
        event_type VARCHAR(100) NOT NULL,
        processed_at TIMESTAMPTZ DEFAULT NOW()
    );
""")
cur.execute('CREATE INDEX IF NOT EXISTS ix_processed_webhook_events_event_id ON processed_webhook_events (razorpay_event_id)')
print('  ✓ processed_webhook_events table — OK')

# Migration 015: Multi-clinic foundation — organizations layer
cur.execute("""
    DO $$
    BEGIN
        CREATE TYPE org_role_enum AS ENUM (
            'OWNER', 'ADMIN', 'DOCTOR', 'RECEPTIONIST', 'MARKETING'
        );
    EXCEPTION WHEN duplicate_object THEN NULL;
    END
    $$;
""")
print('  ✓ org_role_enum — OK')

cur.execute("""
    CREATE TABLE IF NOT EXISTS organizations (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        name VARCHAR(255) NOT NULL,
        slug VARCHAR(100) NOT NULL UNIQUE,
        owner_doctor_id UUID NOT NULL REFERENCES doctors(id),
        plan_name VARCHAR(50) DEFAULT 'free',
        created_at TIMESTAMPTZ DEFAULT NOW(),
        updated_at TIMESTAMPTZ DEFAULT NOW()
    );
""")
print('  ✓ organizations table — OK')

cur.execute("""
    CREATE TABLE IF NOT EXISTS organization_members (
        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
        organization_id UUID NOT NULL REFERENCES organizations(id),
        doctor_id UUID REFERENCES doctors(id),
        user_email VARCHAR(255) NOT NULL,
        role org_role_enum DEFAULT 'DOCTOR',
        invited_at TIMESTAMPTZ DEFAULT NOW(),
        accepted_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ DEFAULT NOW()
    );
""")
print('  ✓ organization_members table — OK')

cur.execute('ALTER TABLE doctors ADD COLUMN IF NOT EXISTS organization_id UUID REFERENCES organizations(id)')
print('  ✓ doctors.organization_id — OK')

for idx_name, table, cols in [
    ('ix_organizations_slug', 'organizations', 'slug'),
    ('ix_organization_members_org_id', 'organization_members', 'organization_id'),
    ('ix_organization_members_doctor_id', 'organization_members', 'doctor_id'),
    ('ix_doctors_organization_id', 'doctors', 'organization_id'),
]:
    cur.execute(f'CREATE INDEX IF NOT EXISTS {idx_name} ON {table} ({cols})')
    print(f'  ✓ index {idx_name} — OK')

# Migration 016: Add is_seeded flag to patients for purge tooling,
# and is_active to doctors for account deletion.
cur.execute("ALTER TABLE patients ADD COLUMN IF NOT EXISTS is_seeded BOOLEAN NOT NULL DEFAULT FALSE")
print('  ✓ patients.is_seeded — OK')
cur.execute("ALTER TABLE doctors ADD COLUMN IF NOT EXISTS is_active BOOLEAN NOT NULL DEFAULT TRUE")
print('  ✓ doctors.is_active — OK')

conn.commit()
cur.close()
conn.close()
print('Database migrations complete!')
PYTHON
