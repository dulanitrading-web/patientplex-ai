# WhatsApp Business API Setup Guide

End-to-end guide for connecting PatientPlex AI to WhatsApp via the Meta Cloud API.
After setup, the AI receptionist will automatically reply to patient messages,
book appointments, and send confirmations.

---

## Prerequisites

- A **Meta Business Account** (business.facebook.com)
- A **Meta Developer Account** (developers.facebook.com)
- A phone number **not already registered** with WhatsApp/WhatsApp Business
- A PatientPlex backend deployed on **Render** (or any host with HTTPS)

---

## 1. Create a Meta App

1. Go to **developers.facebook.com/apps** → **Create App**
2. Select **Business** type → choose your Business Account
3. Add the **WhatsApp** product from the App Dashboard

---

## 2. Get Your WhatsApp API Credentials

From the App Dashboard → **WhatsApp** → **API Setup**:

| Credential | Where to find it | Env variable |
|---|---|---|
| Temporary/permanent access token | API Setup page | `WHATSAPP_API_TOKEN` |
| Phone Number ID | Below "From" phone number | `WHATSAPP_PHONE_NUMBER_ID` |
| WhatsApp Business Account ID | Business Settings | `WHATSAPP_BUSINESS_ACCOUNT_ID` |
| App ID | App Dashboard top bar | `WHATSAPP_APP_ID` (or `META_APP_ID`) |
| App Secret | App Settings → Basic | `WHATSAPP_APP_SECRET` (or `META_APP_SECRET`) |

> **Important:** The temporary token expires in 24 hours. For production, generate
> a **System User token** with `whatsapp_business_messaging` permission
> (Business Settings → System Users → Generate Token).

---

## 3. Set Up Webhook

The webhook lets Meta deliver incoming patient messages to your server.

### 3a. Choose a Verify Token

Pick a random string (e.g., `openssl rand -hex 32`). You will use this in both
Meta's dashboard and your environment variables.

### 3b. Configure on Meta

1. App Dashboard → **WhatsApp** → **Configuration**
2. Under **Webhook**, click **Edit**
3. Set:
   - **Callback URL:** `https://YOUR-BACKEND.onrender.com/api/v1/whatsapp/webhook`
   - **Verify token:** the random string from step 3a
4. Click **Verify and Save**
5. Under **Webhook fields**, subscribe to: `messages`

### 3c. Set Environment Variables

On your Render dashboard (or `.env` for local dev):

```
WHATSAPP_API_URL=https://graph.facebook.com/v25.0
WHATSAPP_API_TOKEN=<your system user token>
WHATSAPP_PHONE_NUMBER_ID=<from API Setup>
WHATSAPP_VERIFY_TOKEN=<the random string from step 3a>
WHATSAPP_APP_SECRET=<App Settings → Basic → App Secret>
```

---

## 4. Render Deployment

### 4a. Environment Variables

In Render Dashboard → your service → **Environment**:

| Variable | Value |
|---|---|
| `WHATSAPP_API_URL` | `https://graph.facebook.com/v25.0` |
| `WHATSAPP_API_TOKEN` | System User token (never the temp one) |
| `WHATSAPP_PHONE_NUMBER_ID` | Your phone number ID |
| `WHATSAPP_VERIFY_TOKEN` | Your random verify string |
| `WHATSAPP_APP_SECRET` | App secret for webhook signature verification |
| `WHATSAPP_BUSINESS_ACCOUNT_ID` | *(optional)* Enables subscription health check |

### 4b. Webhook URL Must Be Live First

Render services sleep on the free tier. Meta's webhook verification needs
an immediate 200 response. Either:

- Use a **paid Render plan** (always-on), or
- Temporarily wake the service (visit any page) right before clicking
  "Verify and Save" in Meta's dashboard

### 4c. Redeploy After Setting Env Vars

After adding/changing env vars, Render auto-redeploys. Verify the deploy
completed before testing.

---

## 5. Switch Meta App to Live Mode

> **This is the most common issue.** While the app is in Development mode, you can
> only send messages to 5 pre-approved test numbers, and real patients cannot
> message you. PatientPlex will show "recipient not allowed" errors.

1. Go to **developers.facebook.com** → your app → **Settings** → **Basic**
2. At the top, change **App Mode** from **Development** to **Live**
3. If prompted, complete **Meta Business Verification**:
   - Go to **business.facebook.com** → **Settings** → **Security Center**
   - Upload business documents and verify your business
4. After going Live, register your **production phone number**:
   - WhatsApp Manager → **Phone numbers** → **Add phone number**
   - Complete SMS/voice verification
   - Copy the new **Phone Number ID** → update `WHATSAPP_PHONE_NUMBER_ID` in Render

> **Note:** The Meta test number (+1 555 xxx xxxx) cannot receive real inbound
> messages. You **must** register your own business number to receive patient
> messages and use the AI receptionist.

---

## 6. Verify Connection

1. Log in to PatientPlex → **Settings** → **Integrations**
2. Click **Check Connection** next to WhatsApp
3. The panel shows:
   - Token validity and scopes
   - Phone number status (registered/not)
   - **Production readiness** — detects if you're using a test number
   - Webhook subscription status
   - Inbound routing (your phone matches a clinic)
4. All green → click **Send Test Message**
5. You should receive a WhatsApp message on your registered number

---

## 7. Message Templates (Optional)

For messages sent **outside the 24-hour customer service window** (e.g., appointment
reminders the next day), you need approved Meta message templates.

1. WhatsApp Manager → **Message Templates** → **Create Template**
2. Create templates for confirmations and reminders
3. Submit for Meta review (usually approved within minutes)
4. Set in env:
   ```
   WHATSAPP_CONFIRMATION_TEMPLATE=your_confirmation_template_name
   WHATSAPP_REMINDER_TEMPLATE=your_reminder_template_name
   WHATSAPP_TEMPLATE_LANGUAGE=en
   ```

---

## 8. Go Live Checklist

- [ ] **Meta app is in Live mode** (not Development) — Settings → Basic → App Mode
- [ ] Meta Business Verification completed (Security Center)
- [ ] **Production phone number** registered (not Meta test number +1 555…)
- [ ] System User token (not temporary) set as `WHATSAPP_API_TOKEN`
- [ ] `WHATSAPP_APP_SECRET` set for webhook signature verification
- [ ] Webhook verified and subscribed to `messages` field
- [ ] Phone number registered and verified in WhatsApp Manager
- [ ] "Check Connection" in PatientPlex shows all green (including production readiness)
- [ ] "Send Test Message" delivers successfully
- [ ] AI receptionist replies to a real inbound message
- [ ] Message templates approved (if using reminders/confirmations)
- [ ] `ENVIRONMENT` set to `production` on Render

---

## Troubleshooting

### "Recipient not allowed" / "not added in test numbers"
- Your Meta app is still in **Development mode** — it can only send to 5 pre-approved numbers
- Fix: Switch to Live mode (see Step 5 above) and register a production phone number
- Temporary workaround: Add the recipient in Meta for Developers → WhatsApp → API Setup → "To" field

### Webhook verification fails
- Ensure the backend is running and reachable at the callback URL
- Check `WHATSAPP_VERIFY_TOKEN` matches exactly (no trailing spaces)
- Render free-tier services may be sleeping — wake them first

### Messages not arriving
- Check webhook subscription includes `messages` field
- Verify `WHATSAPP_APP_SECRET` is set (signature verification rejects
  unsigned webhooks in production)
- Check Render logs for "No clinic matched incoming WhatsApp message" —
  means the doctor's WhatsApp number in Settings doesn't match

### "Check Connection" shows errors
- **Token invalid:** Regenerate the System User token
- **Phone not registered:** Complete phone registration in WhatsApp Manager
- **Missing scopes:** Token needs `whatsapp_business_messaging` permission
- **Webhook not subscribed:** Re-subscribe in App Dashboard → Configuration

### Test message fails
- **503 "not configured":** `WHATSAPP_API_TOKEN` or `WHATSAPP_PHONE_NUMBER_ID` not set
- **400 "Set your WhatsApp number":** Add your number in Settings first
- **Rate limit error:** Template or message rate limit hit — wait and retry

### AI receptionist not replying
- Check `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` is set (AI provider)
- Check Render logs for "WhatsApp processing failed" errors
- Verify the doctor's WhatsApp number in Settings matches the business number
