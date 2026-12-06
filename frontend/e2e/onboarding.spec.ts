import { test, expect } from "@playwright/test";
import { isBackendAvailable, setFakeAuthToken, loginAsDoctor } from "./helpers/auth";

test.describe("Onboarding wizard", () => {
  let backendUp: boolean;

  test.beforeAll(async () => {
    backendUp = await isBackendAvailable();
  });

  test.describe("Step 1 — Specialty", () => {
    test("renders specialty selection grid", async ({ page }) => {
      await setFakeAuthToken(page);
      await page.goto("/onboarding");

      await expect(page.getByText("What's your specialty?")).toBeVisible({ timeout: 10_000 });

      // Should show specialty buttons
      await expect(page.getByRole("button", { name: "Dentist" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Dermatologist" })).toBeVisible();
      await expect(page.getByRole("button", { name: "Cardiologist" })).toBeVisible();

      // Continue button should be present
      await expect(page.getByRole("button", { name: /continue/i })).toBeVisible();
    });

    test("selecting a specialty shows services checklist", async ({ page }) => {
      await setFakeAuthToken(page);
      await page.goto("/onboarding");

      await expect(page.getByText("What's your specialty?")).toBeVisible({ timeout: 10_000 });

      // Click on Dentist
      await page.getByRole("button", { name: "Dentist" }).click();

      // Should show the services checklist
      await expect(page.getByText("Services you offer")).toBeVisible();
      await expect(page.getByText("Teeth Cleaning")).toBeVisible();
      await expect(page.getByText("Root Canal")).toBeVisible();
    });
  });

  test.describe("Full wizard flow (requires backend)", () => {
    test("step through all 4 steps", async ({ page }) => {
      test.skip(!backendUp, "Backend not available — cannot complete onboarding API calls");

      await loginAsDoctor(page);
      await page.goto("/onboarding");

      // --- Step 1: Specialty ---
      await expect(page.getByText("What's your specialty?")).toBeVisible({ timeout: 10_000 });

      // Select Dentist
      await page.getByRole("button", { name: "Dentist" }).click();
      await expect(page.getByText("Services you offer")).toBeVisible();

      // Click Continue
      await page.getByRole("button", { name: /continue/i }).click();

      // --- Step 2: Location ---
      await expect(page.getByText("Where's your clinic?")).toBeVisible({ timeout: 10_000 });

      await page.getByPlaceholder("Sharma Dental Clinic").fill("Test E2E Clinic");
      await page.getByPlaceholder("123, MG Road, Near City Mall...").fill("42 Test Street, Near Test Mall");
      await page.getByPlaceholder("Hyderabad").fill("Mumbai");
      await page.getByPlaceholder("Telangana").fill("Maharashtra");
      await page.getByPlaceholder("500032").fill("400001");

      await page.getByRole("button", { name: /continue/i }).click();

      // --- Step 3: Budget ---
      await expect(page.getByText("Set your monthly budget")).toBeVisible({ timeout: 10_000 });

      // The budget slider is pre-set at 15,000 — just continue
      await page.getByRole("button", { name: /continue/i }).click();

      // --- Step 4: Connect ---
      await expect(page.getByText("Connect your channels")).toBeVisible({ timeout: 10_000 });

      // Fill in WhatsApp number
      await page.getByPlaceholder("9876543210").fill("9999999999");

      // Click Complete Setup
      await page.getByRole("button", { name: /complete setup/i }).click();

      // Should eventually redirect to /dashboard
      await page.waitForURL(/\/dashboard/, { timeout: 20_000 });
      expect(page.url()).toContain("/dashboard");
    });
  });

  test.describe("Step navigation", () => {
    test("can go back from step 2 to step 1", async ({ page }) => {
      test.skip(!backendUp, "Backend not available");

      await loginAsDoctor(page);
      await page.goto("/onboarding");

      await expect(page.getByText("What's your specialty?")).toBeVisible({ timeout: 10_000 });

      // Select a specialty and continue
      await page.getByRole("button", { name: "Dentist" }).click();
      await page.getByRole("button", { name: /continue/i }).click();

      // On step 2
      await expect(page.getByText("Where's your clinic?")).toBeVisible({ timeout: 10_000 });

      // Click Back
      await page.getByRole("button", { name: /back/i }).click();

      // Should be back on step 1
      await expect(page.getByText("What's your specialty?")).toBeVisible();
    });
  });
});
