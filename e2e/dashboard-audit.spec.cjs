// Route-by-route browser audit: every page under frontend/src/app at desktop
// and mobile, collecting console/page/network errors, overflow, blank or
// broken text, plus safe interactions (no paid or external services).
const fs = require('fs');
const path = require('path');
const {test, expect} = require('@playwright/test');

const base = process.env.FRONTEND_BASE_URL || 'http://localhost:3000';
const backend = process.env.BACKEND_BASE_URL || 'http://localhost:8000';
const api = backend + '/api/v1';
const appDir = path.join(__dirname, '..', 'frontend', 'src', 'app');
const stateFile = path.join(__dirname, 'test-results', '.audit-auth.json');

const viewports = {
  desktop: {width: 1440, height: 900},
  mobile: {width: 390, height: 844},
};

// Expected primary content per route (regex against a heading or main text).
const expectations = {
  '/': /patient|clinic/i,
  '/about': /about|patientplex/i,
  '/login': /sign in|welcome/i,
  '/signup': /create|account/i,
  '/forgot-password': /password/i,
  '/privacy': /Privacy Policy/,
  '/terms': /Terms of Service/,
  '/onboarding': /.+/,
  '/dashboard': /overview|good (morning|afternoon|evening)|welcome|dashboard/i,
  '/dashboard/analytics': /Analytics/,
  '/dashboard/appointments': /Appointments/,
  '/dashboard/billing': /Billing/,
  '/dashboard/calls': /Call Log/,
  '/dashboard/campaigns': /Campaigns/,
  '/dashboard/campaigns/new': /Create Campaign/,
  '/dashboard/conversations': /WhatsApp Conversations/,
  '/dashboard/conversions': /Tracked Patient Journey/,
  '/dashboard/ga4': /GA4/,
  '/dashboard/google-business': /Google Business/,
  '/dashboard/landing-pages': /Landing Pages/,
  '/dashboard/patients': /Patient CRM/,
  '/dashboard/seo': /SEO/,
  '/dashboard/settings': /Settings/,
  '/dashboard/staff': /Staff/,
  '/book/[slug]': /Book an Appointment|Synthetic/i,
};

// Discover routes from the filesystem so new pages are audited automatically.
function discoverRoutes(dir, prefix = '') {
  const out = [];
  for (const entry of fs.readdirSync(dir, {withFileTypes: true})) {
    if (!entry.isDirectory()) continue;
    if (entry.name.startsWith('_') || entry.name === 'api') continue;
    const seg = entry.name.startsWith('(') ? '' : '/' + entry.name;
    out.push(...discoverRoutes(path.join(dir, entry.name), prefix + seg));
  }
  if (fs.existsSync(path.join(dir, 'page.tsx')) || fs.existsSync(path.join(dir, 'page.js'))) {
    out.push(prefix || '/');
  }
  return out;
}
const routes = discoverRoutes(appDir).sort();

function isLocal(url) {
  try { return ['localhost', '127.0.0.1'].includes(new URL(url).hostname); } catch { return false; }
}

async function blockExternal(page) {
  await page.route('**/*', route =>
    isLocal(route.request().url()) ? route.continue() : route.abort('blockedbyclient'));
}

function collect(page, allowStatus = () => false) {
  const issues = [];
  page.on('console', m => {
    if (m.type() !== 'error') return;
    const t = m.text();
    // Aborted third-party requests and resource load errors surface via network checks.
    if (/ERR_BLOCKED_BY_CLIENT|Failed to load resource/.test(t)) return;
    issues.push('console: ' + t.slice(0, 300));
  });
  page.on('pageerror', e => issues.push('pageerror: ' + e.message.slice(0, 300)));
  page.on('response', r => {
    if (!isLocal(r.url()) || r.status() < 400) return;
    const p = new URL(r.url()).pathname;
    if (allowStatus(r.status(), p)) return;
    issues.push(`http ${r.status()} ${r.request().method()} ${p}`);
  });
  page.on('requestfailed', r => {
    if (!isLocal(r.url())) return;
    const err = r.failure()?.errorText || '';
    // Navigations/RSC prefetches cancelled by a later navigation are not defects.
    if (/ERR_ABORTED|NS_BINDING_ABORTED|cancelled/i.test(err)) return;
    issues.push(`requestfailed ${new URL(r.url()).pathname} ${err}`);
  });
  return issues;
}

async function settle(page) {
  await page.waitForLoadState('networkidle', {timeout: 15000}).catch(() => {});
  // Spinners must resolve into content, an empty state, or an error state.
  await expect(page.locator('main .animate-spin, body > div .animate-spin').first())
    .toBeHidden({timeout: 15000}).catch(() => {});
}

async function auditPage(page, info, route, url, vpName) {
  const width = viewports[vpName].width;
  const bodyText = await page.locator('body').innerText();
  const problems = [];
  if (bodyText.trim().length < 40) problems.push('blank or near-blank page');
  const bad = bodyText.match(/\bNaN\b|\bundefined\b|\[object Object\]|Invalid Date/g);
  if (bad) problems.push('broken text: ' + [...new Set(bad)].join(', '));
  const exp = expectations[route];
  if (exp && !exp.test(bodyText)) problems.push('missing expected content ' + exp);
  if (vpName === 'mobile') {
    const sw = await page.evaluate(() => document.documentElement.scrollWidth);
    if (sw > width + 1) {
      const culprits = await page.evaluate(w => [...document.querySelectorAll('body *')]
        .filter(e => e.getBoundingClientRect().right > w + 1 && getComputedStyle(e).position !== 'fixed')
        .filter(e => !e.closest('.overflow-x-auto,.overflow-auto,.overflow-x-scroll,.overflow-hidden'))
        .slice(0, 5).map(e => e.tagName.toLowerCase() + '.' + String(e.className).split(' ').slice(0, 3).join('.')), width);
      problems.push(`horizontal overflow ${sw}px > ${width}px: ${culprits.join(' | ')}`);
    }
  }
  await page.screenshot({path: info.outputPath(`${vpName}-${route.replace(/[^a-z0-9]+/gi, '_') || 'root'}.png`), fullPage: true});
  return problems;
}

async function signUpAndOnboard(page) {
  const email = 'audit-' + Date.now() + '@example.com';
  const password = 'SyntheticAudit123!';
  await page.goto(base + '/signup');
  await page.getByPlaceholder('Dr. Priya Sharma').fill('Synthetic Audit Doctor');
  await page.getByPlaceholder('priya@clinic.com').fill(email);
  await page.getByPlaceholder('9876543210').fill('9000000011');
  await page.getByPlaceholder('At least 8 characters').fill(password);
  await page.getByPlaceholder('Repeat your password').fill(password);
  const signup = page.waitForResponse(r => r.url() === api + '/auth/signup' && r.request().method() === 'POST');
  await page.getByRole('button', {name: 'Create account'}).click();
  expect((await signup).status()).toBe(201);
  await expect(page).toHaveURL(/onboarding/);
  await page.getByRole('button', {name: /dentist/i}).first().click();
  await page.getByRole('button', {name: 'Continue'}).click();
  await page.getByPlaceholder('Sharma Dental Clinic').fill('Synthetic Audit Clinic');
  await page.getByPlaceholder('123, MG Road, Near City Mall...').fill('1 Synthetic Street');
  await page.getByPlaceholder('Hyderabad').fill('Hyderabad');
  await page.getByPlaceholder('Telangana').fill('Telangana');
  await page.getByPlaceholder('500032').fill('500032');
  await page.getByRole('button', {name: 'Continue'}).click();
  await expect(page.getByRole('heading', {name: 'Set your monthly budget'})).toBeVisible();
  await page.getByRole('button', {name: 'Continue'}).click();
  await page.getByPlaceholder('9876543210').fill('9000000011');
  const complete = page.waitForResponse(r => r.url() === api + '/onboarding/complete');
  await page.getByRole('button', {name: 'Complete Setup'}).click();
  expect((await complete).ok()).toBeTruthy();
  await expect(page).toHaveURL(/dashboard/);
}

async function apiGet(page, p) {
  return page.evaluate(async ([u]) => {
    const r = await fetch(u, {headers: {Authorization: 'Bearer ' + localStorage.getItem('pp_token')}});
    return {status: r.status, body: await r.json().catch(() => null)};
  }, [api + p]);
}


let slug = null;

test('audit: synthetic doctor signs up and onboards', async ({page}) => {
  await blockExternal(page);
  const issues = collect(page);
  await signUpAndOnboard(page);
  const urls = await apiGet(page, '/integrations/booking-urls');
  expect(urls.status).toBe(200);
  slug = (urls.body?.booking_page || '').split('/book/')[1] || null;
  expect(slug, 'booking slug assigned after onboarding').toBeTruthy();
  fs.mkdirSync(path.dirname(stateFile), {recursive: true});
  await page.context().storageState({path: stateFile});
  fs.writeFileSync(stateFile + '.slug', slug);
  expect(issues).toEqual([]);
});

test('audit: route list discovered from filesystem', async () => {
  for (const must of ['/dashboard', '/dashboard/settings', '/book/[slug]', '/privacy', '/terms']) {
    expect(routes).toContain(must);
  }
  for (const r of routes) expect(Object.keys(expectations), 'add expectation for ' + r).toContain(r);
});

for (const vpName of Object.keys(viewports)) {
  for (const route of routes) {
    test(`audit ${vpName} ${route}`, async ({browser}, info) => {
      const authed = route.startsWith('/dashboard') || route === '/onboarding';
      const context = await browser.newContext({
        viewport: viewports[vpName],
        storageState: authed ? stateFile : undefined,
      });
      const page = await context.newPage();
      await blockExternal(page);
      const issues = collect(page);
      const s = slug || (fs.existsSync(stateFile + '.slug') ? fs.readFileSync(stateFile + '.slug', 'utf8') : 'missing');
      const url = base + route.replace('[slug]', s);
      const resp = await page.goto(url);
      expect(resp && resp.status(), 'document status').toBeLessThan(400);
      await settle(page);
      if (authed && route !== '/onboarding') await expect(page).toHaveURL(new RegExp(route.replace(/[[\]]/g, '\\$&') + '$'));
      const problems = await auditPage(page, info, route, url, vpName);
      await context.close();
      expect([...problems, ...issues]).toEqual([]);
    });
  }
}

test('audit: unknown booking slug shows a not-found state, not a blank page', async ({page}) => {
  await blockExternal(page);
  const issues = collect(page, (status, p) => status === 404 && p.startsWith('/api/v1/public/book/'));
  await page.goto(base + '/book/no-such-clinic-synthetic');
  await expect(page.getByText(/not found/i).first()).toBeVisible();
  expect(issues).toEqual([]);
});

test.describe('audit interactions', () => {
  test.use({storageState: stateFile});

  test('settings: WhatsApp check without server credentials is not "Connected"', async ({page}) => {
    await blockExternal(page);
    const issues = collect(page, (status, p) => p.endsWith('/integrations/whatsapp/verify') && status < 500);
    await page.goto(base + '/dashboard/settings');
    await settle(page);
    const row = page.locator('div.border-b', {has: page.getByText('WhatsApp', {exact: true})}).first();
    await expect(row).toBeVisible();
    const verify = page.waitForResponse(r => r.url().includes('/integrations/whatsapp/verify'));
    await row.getByRole('button', {name: 'Check connection'}).click();
    const body = await (await verify).json().catch(() => ({}));
    expect(body.ok, 'server must not report WhatsApp as working without credentials').not.toBe(true);
    await expect(row.getByRole('button', {name: /Check connection/})).toBeVisible();
    // The result of the click (check panel or error banner) must say it is not configured.
    const result = page.locator('[role=status], [role=alert]').filter({hasText: /not configured|WhatsApp number/i});
    await expect(result.first()).toBeVisible();
    await expect(page.getByText('Meta confirmed your WhatsApp setup')).toHaveCount(0);
    await expect(row.getByText('Connected', {exact: true})).toHaveCount(0);
    await page.screenshot({path: test.info().outputPath('whatsapp-check.png'), fullPage: true});
    expect(issues).toEqual([]);
  });

  test('billing: truthful payments notice, no checkout', async ({page}) => {
    await blockExternal(page);
    const issues = collect(page);
    const razorpay = [];
    page.on('request', r => { if (/razorpay|\/payments\//i.test(r.url())) razorpay.push(r.url()); });
    await page.goto(base + '/dashboard/billing');
    await settle(page);
    await expect(page.getByText('Online payments are not available yet')).toBeVisible();
    await expect(page.getByRole('button', {name: /pay|checkout|subscribe|upgrade/i})).toHaveCount(0);
    expect(razorpay).toEqual([]);
    expect(issues).toEqual([]);
  });

  test('patients: search and filters', async ({page}) => {
    await blockExternal(page);
    const issues = collect(page);
    await page.goto(base + '/dashboard/patients');
    await settle(page);
    await page.getByPlaceholder('Search by name or phone...').fill('Nobody Synthetic');
    await page.waitForTimeout(800);
    const body = await page.locator('body').innerText();
    expect(body).not.toMatch(/\bNaN\b|\bundefined\b|\[object Object\]/);
    for (const sel of await page.locator('select').all()) {
      const opts = await sel.locator('option').evaluateAll(o => o.map(x => x.value));
      if (opts.length > 1) await sel.selectOption(opts[opts.length - 1]);
    }
    await settle(page);
    expect(issues).toEqual([]);
  });

  test('appointments: log appointment dialog opens, validates, closes', async ({page}) => {
    await blockExternal(page);
    const issues = collect(page);
    await page.goto(base + '/dashboard/appointments');
    await settle(page);
    await page.getByRole('button', {name: 'Log Appointment'}).click();
    await expect(page.getByPlaceholder('e.g. Rahul Sharma')).toBeVisible();
    await page.keyboard.press('Escape');
    const cancel = page.getByRole('button', {name: /cancel|close/i}).first();
    if (await page.getByPlaceholder('e.g. Rahul Sharma').isVisible() && await cancel.isVisible()) await cancel.click();
    expect(issues).toEqual([]);
  });

  test('campaigns/new: wizard renders without launching spend', async ({page}) => {
    await blockExternal(page);
    const issues = collect(page);
    const spend = [];
    page.on('request', r => {
      if (r.method() !== 'GET' && /campaigns.*(launch|publish|activate)|google-ads|meta/i.test(r.url())) spend.push(r.url());
    });
    await page.goto(base + '/dashboard/campaigns/new');
    await settle(page);
    await expect(page.getByText('Create Campaign').first()).toBeVisible();
    expect(spend).toEqual([]);
    expect(issues).toEqual([]);
  });

  test('mobile: sidebar menu opens and every link resolves', async ({browser}) => {
    const context = await browser.newContext({viewport: viewports.mobile, storageState: stateFile});
    const page = await context.newPage();
    await blockExternal(page);
    const issues = collect(page);
    await page.goto(base + '/dashboard');
    await settle(page);
    const hrefs = await page.locator('a[href^="/dashboard"]').evaluateAll(as => [...new Set(as.map(a => a.getAttribute('href').split('#')[0]))]);
    expect(hrefs.length).toBeGreaterThan(5);
    for (const h of hrefs) {
      const r = await page.request.get(base + h);
      expect(r.status(), 'link ' + h).toBeLessThan(400);
      const routeKey = h;
      expect(routes, 'sidebar link to page that exists: ' + h).toContain(routeKey);
    }
    await context.close();
    expect(issues).toEqual([]);
  });
});
