import { defineConfig, devices } from "@playwright/test";

/**
 * Playwright E2E configuration for PatientPlex AI frontend.
 *
 * Tests run against http://localhost:3000. The webServer block starts
 * `npm run dev` automatically if nothing is already listening.
 */
export default defineConfig({
  testDir: "./e2e",
  fullyParallel: true,
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 2 : 0,
  workers: process.env.CI ? 1 : undefined,
  reporter: [["html", { open: "never" }]],

  use: {
    baseURL: "http://localhost:3000",
    screenshot: "only-on-failure",
    trace: "on-first-retry",
    // Reasonable timeout for page loads against a local dev server
    navigationTimeout: 30_000,
    actionTimeout: 15_000,
  },

  /* Chromium only — keep the suite fast */
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],

  /* Start the dev server automatically when running tests */
  webServer: {
    command: "npm run dev",
    url: "http://localhost:3000",
    reuseExistingServer: !process.env.CI,
    timeout: 120_000,
  },
});
