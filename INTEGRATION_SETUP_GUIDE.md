# PatientPlex AI — Integration Setup Guide

## Prerequisites

- Render backend deployed at: `https://patientplex-ai-g7ce.onrender.com`
- Vercel frontend deployed at: `https://patientplex-ai.vercel.app`
- PostgreSQL database provisioned on Render
- All environment variables set (see Environment Variables section)

---

## 1. Google Ads Integration

### What You Need
- Google Ads account (MCC or individual)
- Google Cloud Console project with OAuth configured
- Google Ads API developer token (apply at https://ads.google.com/nav/account)

### Setup Steps

1. **Google Cloud Console** (https://console.cloud.google.com)
   - Create project or use existing (`bdc-agent-507019`)
   - Enable "Google Ads API"
   - Create OAuth 2.0 credentials (Web application type)
   - Add authorized redirect URIs:
     - `https://patientplex-ai-g7ce.onrender.com/api/v1/integrations/google-ads/callback`
   - **IMPORTANT:** Publish OAuth consent screen to "Production" (currently in "Testing" mode)

2. **Render Environment Variables**
   ```
   GOOGLE_CLIENT_ID=<from Google Cloud Console>
   GOOGLE_CLIENT_SECRET=<from Google Cloud Console>
   GOOGLE_ADS_DEVELOPER_TOKEN=<from Google Ads API Center>
   GOOGLE_ADS_LOGIN_CUSTOMER_ID=<MCC customer ID, no dashes>
   ```

3. **Per-Clinic Connection**
   - Clinic owner clicks "Connect" on Settings → Google Ads
   - Redirected to Google OAuth consent screen
   - Authorizes PatientPlex to manage their ads
   - Refresh token stored (encrypted) in doctor record
   - Customer ID auto-detected

4. **Import Campaigns**
   - After connecting, click "Import Campaigns"
   - Uses Google Ads REST API v17 (no SDK needed)
   - Imports existing campaigns with metrics

### Current Status
- OAuth flow: ✅ Working
- REST API: ✅ Implemented (no SDK dependency)
- Import: ⚠️ Deployed but needs production testing
- OAuth consent: ❌ Still in "Testing" mode — only 1 test user can authorize

---

## 2. Meta (Facebook) Ads Integration

### What You Need
- Facebook Business account
- Meta App on developers.facebook.com
- Ad account access

### Setup Steps

1. **Meta for Developers** (https://developers.facebook.com)
   - Create app (Business type)
   - Add "Marketing API" product
   - Note App ID and App Secret

2. **Render Environment Variables**
   ```
   META_APP_ID=<Facebook App ID>
   META_APP_SECRET=<Facebook App Secret>
   ```

3. **Per-Clinic Connection**
   - Clinic clicks "Connect" on Settings → Meta Ads
   - Redirected to Facebook OAuth
   - Authorizes ad management + page access
   - Long-lived token (60 days) stored encrypted
   - Ad account and page auto-detected

### Current Status
- OAuth flow: ✅ Implemented
- Token exchange: ✅ Short → long-lived token
- Campaign creation: ⚠️ Engine exists but untested with real account
- Ad account: ⚠️ Auto-selects first account (may not be correct for multi-account users)

---

## 3. Google Calendar Integration

### What You Need
- Google Cloud Console project (same as Google Ads)
- Calendar API enabled

### Setup Steps

1. **Google Cloud Console**
   - Enable "Google Calendar API"
   - Add redirect URI:
     - `https://patientplex-ai-g7ce.onrender.com/api/v1/onboarding/google-calendar/callback`

2. **Render Environment Variables**
   ```
   GOOGLE_CLIENT_ID=<same as Google Ads>
   GOOGLE_CLIENT_SECRET=<same as Google Ads>
   GOOGLE_REDIRECT_URI=https://patientplex-ai-g7ce.onrender.com/api/v1/onboarding/google-calendar/callback
   ```

3. **Connection**
   - During onboarding or from Settings, click "Connect Google Calendar"
   - Authorize calendar access
   - Token stored in `google_calendar_token` JSON column

### Current Status
- OAuth flow: ✅ Working
- Appointment sync: ✅ Implemented
- Token: ⚠️ Stored unencrypted (JSON column) — needs encryption migration

---

## 4. WhatsApp Business API

### What You Need
- Meta Business account
- WhatsApp Business API access
- Phone number verified on WhatsApp Business

### Setup Steps

1. **Meta Business** (https://business.facebook.com)
   - Set up WhatsApp Business API
   - Get Phone Number ID and permanent access token
   - Create message templates

2. **Render Environment Variables**
   ```
   WHATSAPP_API_TOKEN=<permanent access token>
   WHATSAPP_PHONE_NUMBER_ID=<phone number ID>
   WHATSAPP_VERIFY_TOKEN=<webhook verification token>
   ```

3. **Verification**
   - Clinic enters WhatsApp number during onboarding
   - Click "Verify" on Settings page
   - Test message sent via Cloud API

### Current Status
- API client: ✅ Implemented
- Verification: ⚠️ Token format parsing fragile
- AI receptionist: ✅ Claude-powered responses
- Templates: ❌ Need to create approved templates

---

## 5. Twilio Voice & SMS

### What You Need
- Twilio account (paid, not trial)
- Indian phone number capability (or US fallback)

### Setup Steps

1. **Twilio Console** (https://console.twilio.com)
   - Upgrade from trial to paid account
   - Enable India number provisioning (requires business verification)

2. **Render Environment Variables**
   ```
   TWILIO_ACCOUNT_SID=<Account SID>
   TWILIO_AUTH_TOKEN=<Auth Token>
   TWILIO_WHATSAPP_NUMBER=<Twilio WhatsApp number>
   ```

3. **Number Provisioning**
   - Click "Provision Number" in Settings
   - System tries India first, falls back to US
   - Number used in Google Ads call extensions

### Current Status
- Integration: ✅ Implemented
- Number provisioning: ⚠️ Blocked on trial accounts
- Call tracking: ✅ Webhook handler exists
- WhatsApp via Twilio: ⚠️ Sandbox only

---

## 6. Razorpay Payments

### What You Need
- Razorpay account (https://razorpay.com)
- KYC completed
- Test mode keys for development

### Setup Steps

1. **Razorpay Dashboard**
   - Get API Key ID and Key Secret
   - Note test vs live keys

2. **Render Environment Variables**
   ```
   RAZORPAY_KEY_ID=<Key ID>
   RAZORPAY_KEY_SECRET=<Key Secret>
   ```

3. **Frontend** (NOT YET IMPLEMENTED)
   - Load Razorpay checkout SDK
   - Call backend to create order
   - Open Razorpay checkout modal
   - Verify payment on success

### Current Status
- Backend endpoints: ✅ Create order + verify payment
- Frontend checkout: ❌ Not implemented — no way for users to pay
- Plans: ₹9,999 / ₹24,999 / ₹49,999 per month

---

## 7. Google Analytics 4 reporting

The GA4 Analytics page reads the **Google Analytics Data API** (`v1beta`,
`batchRunReports` / `runRealtimeReport`), which needs an OAuth access token
with scope `https://www.googleapis.com/auth/analytics.readonly`. The backend
mints and renews that token itself from a service account key. **Do not paste
an access token** into `GA4_OAUTH_TOKEN`: it expires after about an hour.

### Setup Steps (service account — recommended)

1. **Google Cloud Console → IAM & Admin → Service Accounts**
   (https://console.cloud.google.com/iam-admin/serviceaccounts)
   - Pick (or create) the project, click **Create service account**
     (e.g. `ga4-reader`). No project roles are needed.
   - Open the account → **Keys → Add key → Create new key → JSON**.
     Download the file and note its `client_email`.
2. **Google Cloud Console → APIs & Services → Library**
   (https://console.cloud.google.com/apis/library/analyticsdata.googleapis.com)
   - In the **same project**, enable **Google Analytics Data API**.
3. **Google Analytics → Admin → (Property) Property access management**
   - **+ → Add users**, paste the service account `client_email`,
     role **Viewer**, untick "Notify new users", **Add**.
4. **Google Analytics → Admin → Property details**
   - Copy the numeric **Property ID** (not the `G-XXXX` measurement ID).
5. **Render → backend service → Environment**
   - `GA4_PROPERTY_ID` = numeric property ID
   - `GA4_SERVICE_ACCOUNT_JSON` = contents of the key file (the JSON itself,
     or its base64 encoding: `base64 -w0 key.json`)
   - **Delete** `GA4_OAUTH_TOKEN` if present.
   - Save; Render redeploys.
6. Open **Dashboard → GA4 Analytics** and press **Refresh**. If something is
   wrong, the page shows the state and the fix:
   - `not_configured` — lists the missing variable names.
   - `permission_denied` (`api_disabled`) — step 2 not done, or done in a
     different project from the key.
   - `permission_denied` (`no_property_access`) — step 3 not done, or
     `GA4_PROPERTY_ID` is a different property.
   - `credential_invalid` — key deleted/disabled or malformed JSON; create a
     new key (step 1) and replace `GA4_SERVICE_ACCOUNT_JSON`.
   - `credential_expired` — legacy `GA4_OAUTH_TOKEN`, or a revoked refresh token.
   - `provider_error` — Google outage or quota; retry later.

### Alternative: OAuth refresh token

Set `GA4_OAUTH_REFRESH_TOKEN` (issued to the existing `GOOGLE_CLIENT_ID` /
`GOOGLE_CLIENT_SECRET` with the `analytics.readonly` scope and
`access_type=offline`). Refresh tokens of OAuth clients in "Testing"
publishing status expire after 7 days, so prefer the service account.

### Current Status
- Measurement Protocol event tracking: `GA4_MEASUREMENT_ID` + `GA4_API_SECRET`.
- Reporting: needs `GA4_PROPERTY_ID` + `GA4_SERVICE_ACCOUNT_JSON`.
- The property is platform-wide: every clinic account sees the same GA4 property.

---

## Environment Variables Checklist

| Variable | Required | Set on Render |
|----------|----------|---------------|
| DATABASE_URL | ✅ | ✅ |
| SECRET_KEY | ✅ | ✅ |
| ENCRYPTION_KEY | ✅ | ✅ |
| ENVIRONMENT | ✅ | ✅ |
| BACKEND_BASE_URL | ✅ | ❌ (uses default) |
| FRONTEND_BASE_URL | ✅ | ❌ (uses default) |
| GOOGLE_CLIENT_ID | ✅ | ✅ |
| GOOGLE_CLIENT_SECRET | ✅ | ✅ |
| GOOGLE_REDIRECT_URI | ✅ | ✅ |
| GOOGLE_ADS_DEVELOPER_TOKEN | ✅ | ✅ |
| GOOGLE_ADS_LOGIN_CUSTOMER_ID | ✅ | ✅ |
| META_APP_ID | ✅ | ✅ |
| META_APP_SECRET | ✅ | ✅ |
| TWILIO_ACCOUNT_SID | ✅ | ✅ |
| TWILIO_AUTH_TOKEN | ✅ | ✅ |
| WHATSAPP_API_TOKEN | For WhatsApp | ❌ |
| RAZORPAY_KEY_ID | For payments | ❓ |
| RAZORPAY_KEY_SECRET | For payments | ❓ |
| CLAUDE_API_KEY | For AI features | ✅ |
| REDIS_URL | For caching | ❌ (no Redis) |
| GA4_PROPERTY_ID | For GA4 reporting | ❓ |
| GA4_SERVICE_ACCOUNT_JSON | For GA4 reporting | ❌ |
| GA4_OAUTH_TOKEN | Legacy last-resort credential | ⚠️ read by ga4_credentials.py as fallback; expires hourly — prefer GA4_SERVICE_ACCOUNT_JSON or GA4_OAUTH_REFRESH_TOKEN |
