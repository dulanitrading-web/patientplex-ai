# Razorpay Subscription Payments — Design Note

## Overview

PatientPlex uses Razorpay Subscriptions API (not one-time orders) for recurring
SaaS billing. This replaces the deferred one-time order flow with proper
subscription lifecycle management.

## Plans

| Plan     | Monthly (INR) | Razorpay plan_id    | Notes                   |
|----------|---------------|---------------------|-------------------------|
| Starter  | 999           | Configured via env  | Placeholder test price  |
| Growth   | 2,499         | Configured via env  | Placeholder test price  |
| Scale    | 4,999         | Configured via env  | Placeholder test price  |

Plans are created in Razorpay Dashboard (or via API) and their IDs stored in
`RAZORPAY_PLAN_ID_STARTER`, `RAZORPAY_PLAN_ID_GROWTH`, `RAZORPAY_PLAN_ID_SCALE`
environment variables. All amounts are in INR.

## Subscription Lifecycle

```
Free Trial (14 days)
    |
    v
POST /payments/subscribe  -->  Razorpay creates subscription  -->  short_url returned
    |
    v
Doctor completes checkout on Razorpay hosted page
    |
    v
Webhook: subscription.authenticated  -->  record subscription link
Webhook: subscription.activated      -->  status = ACTIVE
Webhook: subscription.charged        -->  record invoice, reset period
    |
    v  (recurring monthly)
Webhook: subscription.charged        -->  new invoice, extend period
    |
    v  (payment fails)
Webhook: subscription.pending        -->  status = PAST_DUE, start grace period
    |  3 days grace period
    v
Webhook: subscription.halted         -->  downgrade to free tier
    |
    v  (doctor cancels)
POST /payments/cancel                -->  cancel_at_period_end = true
Webhook: subscription.cancelled      -->  status = CANCELLED at period end
```

## Webhook Signature Verification

All webhooks are verified using HMAC-SHA256:
1. Read raw request body bytes
2. Compute `hmac.new(RAZORPAY_WEBHOOK_SECRET, body, sha256).hexdigest()`
3. Compare with `X-Razorpay-Signature` header using `hmac.compare_digest`
4. Reject with 401 if mismatch — fail closed
5. If `RAZORPAY_WEBHOOK_SECRET` is not set, reject with 503

## Idempotency

- Each Razorpay webhook event has a unique event ID in `payload.event_id`
- We store processed event IDs in a `processed_webhook_events` table
- Duplicate events return 200 OK without re-processing
- The `razorpay_subscription_id` column on `subscriptions` is used to look up
  the local subscription for each webhook event

## Grace Period

- When `subscription.pending` fires (payment retry in progress), set
  `status = PAST_DUE` and record `grace_period_ends_at = now + 3 days`
- When `subscription.halted` fires (all retries exhausted), downgrade the
  clinic's access to free-tier limits
- During the grace period, the clinic retains full access to their current plan
  features

## Migration from Free Trial

- Existing trial subscriptions remain untouched
- When a trial user subscribes, the existing `subscriptions` row is updated
  with the Razorpay subscription ID and plan details
- The trial period is not counted toward the first billing period
- If trial expires without subscribing, status becomes EXPIRED

## Database Schema

### subscriptions table (existing, columns added)
- `cancel_at_period_end BOOLEAN DEFAULT FALSE`
- `grace_period_ends_at TIMESTAMPTZ`
- Existing columns already cover: razorpay_subscription_id, razorpay_plan_id,
  status, current_period_start/end, etc.

### invoices table (existing, column added)
- `razorpay_event_id VARCHAR(255)` — for deduplication

### processed_webhook_events table (new)
- `id UUID PRIMARY KEY`
- `razorpay_event_id VARCHAR(255) UNIQUE` — the event ID from Razorpay
- `event_type VARCHAR(100)`
- `processed_at TIMESTAMPTZ`

## Tenant Isolation

Every subscription query is scoped to `doctor_id`. The webhook handler
looks up subscriptions by `razorpay_subscription_id` (globally unique from
Razorpay) and validates that the matched record belongs to the expected
doctor before mutating it.

## Security

- No secrets in code or commits
- Test mode only: RAZORPAY_KEY_ID starts with `rzp_test_`
- Webhook secret is mandatory — unsigned webhooks are rejected
- The `/payments/webhook/razorpay` endpoint has no auth (Razorpay calls it
  directly) but enforces HMAC verification
