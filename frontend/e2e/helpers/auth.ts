import { Page } from "@playwright/test";

const API_BASE =
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1";

/** Fake credentials for test accounts. Never real data. */
export const TEST_DOCTOR = {
  full_name: "Dr. Test Clinic",
  email: "test@example.com",
  phone: "9999999999",
  password: "TestPass123!",
};

/**
 * Check whether the backend is reachable.
 * Returns true when the server responds (any status), false on network error.
 */
export async function isBackendAvailable(): Promise<boolean> {
  try {
    const res = await fetch(`${API_BASE}/health`, {
      signal: AbortSignal.timeout(5_000),
    });
    // Any response means the server is up — even 404 from a missing /health
    return res.status < 500;
  } catch {
    return false;
  }
}

/**
 * Log in via the API and inject the JWT into localStorage + a cookie so
 * both client-side auth context and server-side middleware accept the session.
 *
 * Falls back to the UI login form when the API call fails.
 */
export async function loginAsDoctor(
  page: Page,
  email = TEST_DOCTOR.email,
  password = TEST_DOCTOR.password,
): Promise<void> {
  try {
    // Try the fast path: call the login API directly
    const res = await fetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
    });

    if (res.ok) {
      const data = await res.json();
      const token: string = data.access_token;

      // Inject the token into the browser context before navigating
      await page.addInitScript((tok: string) => {
        localStorage.setItem("pp_token", tok);
        document.cookie = `pp_token=${tok}; path=/; max-age=86400; SameSite=Lax`;
      }, token);

      return;
    }
  } catch {
    // Backend not available — fall through to UI login
  }

  // Fallback: use the login form
  await page.goto("/login");
  await page.getByPlaceholder("priya@clinic.com").fill(email);
  await page.getByPlaceholder("Enter your password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  // Wait for redirect away from /login
  await page.waitForURL((url) => !url.pathname.startsWith("/login"), {
    timeout: 15_000,
  });
}

/**
 * Set a fake JWT token in localStorage and a cookie.
 * Useful when the backend is unavailable and you just need to bypass
 * client-side auth guards to test UI rendering.
 */
export async function setFakeAuthToken(page: Page): Promise<void> {
  const fakeToken = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ0ZXN0LWRvY3Rvci1pZCIsImV4cCI6OTk5OTk5OTk5OX0.fake";

  await page.addInitScript((tok: string) => {
    localStorage.setItem("pp_token", tok);
    document.cookie = `pp_token=${tok}; path=/; max-age=86400; SameSite=Lax`;
  }, fakeToken);
}

/**
 * Create a fresh test doctor via the signup API.
 * Returns the access_token or null if the backend is unavailable.
 */
export async function createTestDoctor(): Promise<string | null> {
  try {
    const res = await fetch(`${API_BASE}/auth/signup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(TEST_DOCTOR),
    });
    if (res.ok) {
      const data = await res.json();
      return data.access_token as string;
    }
    // 409 = already exists, try logging in instead
    if (res.status === 409) {
      const loginRes = await fetch(`${API_BASE}/auth/login`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: TEST_DOCTOR.email,
          password: TEST_DOCTOR.password,
        }),
      });
      if (loginRes.ok) {
        const data = await loginRes.json();
        return data.access_token as string;
      }
    }
  } catch {
    // Backend unavailable
  }
  return null;
}
