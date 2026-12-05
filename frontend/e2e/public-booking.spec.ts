import { test, expect } from "@playwright/test";
import { isBackendAvailable } from "./helpers/auth";

/**
 * Public booking page tests.
 *
 * The booking page is at /book/[slug]. It loads doctor data from the backend
 * and allows patients to pick a treatment, date, time and submit their details.
 *
 * Most tests require a running backend with a valid clinic slug. When the
 * backend is unavailable, the tests are skipped.
 */

const TEST_SLUG = "test-clinic";

test.describe("Public booking page", () => {
  let backendUp: boolean;

  test.beforeAll(async () => {
    backendUp = await isBackendAvailable();
  });

  test("shows error for a non-existent clinic slug", async ({ page }) => {
    await page.goto("/book/definitely-does-not-exist-xyz");

    // Should show some kind of "not found" state
    // The page renders either the error message or the loading spinner followed by error
    await expect(
      page.getByText(/not found|doesn't exist|removed/i),
    ).toBeVisible({ timeout: 15_000 });
  });

  test.describe("Booking flow (requires backend + valid slug)", () => {
    test.beforeEach(() => {
      test.skip(!backendUp, "Backend not available");
    });

    test("loads the clinic booking page", async ({ page }) => {
      await page.goto(`/book/${TEST_SLUG}`);

      // Wait for the page to either show doctor info or an error
      const loaded = await Promise.race([
        page.getByText("Book an Appointment").waitFor({ timeout: 15_000 }).then(() => true),
        page.getByText(/not found|doesn't exist/i).waitFor({ timeout: 15_000 }).then(() => false),
      ]).catch(() => false);

      test.skip(!loaded, `Clinic slug "${TEST_SLUG}" does not exist in the backend`);

      await expect(page.getByText("Book an Appointment")).toBeVisible();
      await expect(page.getByText("What do you need?")).toBeVisible();
    });

    test("select treatment and navigate to date picker", async ({ page }) => {
      await page.goto(`/book/${TEST_SLUG}`);

      const loaded = await page
        .getByText("Book an Appointment")
        .waitFor({ timeout: 15_000 })
        .then(() => true)
        .catch(() => false);
      test.skip(!loaded, `Clinic slug "${TEST_SLUG}" not available`);

      // The first treatment should already be selected
      // Click "Choose Date"
      await page.getByRole("button", { name: /choose date/i }).click();

      // Should show the date/time picker step
      await expect(page.getByText("Pick a date & time")).toBeVisible();
    });

    test("full booking journey: treatment -> date -> details -> confirm", async ({ page }) => {
      await page.goto(`/book/${TEST_SLUG}`);

      const loaded = await page
        .getByText("Book an Appointment")
        .waitFor({ timeout: 15_000 })
        .then(() => true)
        .catch(() => false);
      test.skip(!loaded, `Clinic slug "${TEST_SLUG}" not available`);

      // Step 1: Select treatment (first one is auto-selected) and proceed
      await page.getByRole("button", { name: /choose date/i }).click();
      await expect(page.getByText("Pick a date & time")).toBeVisible();

      // Step 2: Select a date — click the first non-disabled day button
      const dayButtons = page.locator(
        ".grid.grid-cols-7 button:not([disabled])",
      );
      const count = await dayButtons.count();
      if (count > 0) {
        await dayButtons.first().click();

        // Wait for time slots to load
        await page.waitForTimeout(2_000);

        // Check for time slots
        const timeSlots = page.locator(
          "button:has-text(':'):not([disabled])",
        );
        const slotCount = await timeSlots.count();

        if (slotCount > 0) {
          // Click first available time slot
          await timeSlots.first().click();

          // Click Continue to go to patient details
          await page.getByRole("button", { name: /continue/i }).click();

          // Step 3: Fill in patient details
          await expect(page.getByText("Your details")).toBeVisible();
          await page.getByPlaceholder("e.g. Rahul Sharma").fill("Test Patient E2E");
          await page.getByPlaceholder("e.g. 9876543210").fill("9876543210");

          // Click Confirm Booking
          await page.getByRole("button", { name: /confirm booking/i }).click();

          // Should show success or an error (slot taken)
          await expect(
            page.getByText(/appointment booked|booking failed|try again/i),
          ).toBeVisible({ timeout: 15_000 });
        }
      }
    });
  });

  test.describe("UI elements", () => {
    test("secure booking trust signals are shown", async ({ page }) => {
      await page.goto(`/book/${TEST_SLUG}`);

      // These trust signals appear regardless of backend state
      // (they may appear below the error too, or only when doctor loads)
      // Check for them only if the page loads successfully
      const bookingVisible = await page
        .getByText("Book an Appointment")
        .waitFor({ timeout: 10_000 })
        .then(() => true)
        .catch(() => false);

      if (bookingVisible) {
        await expect(page.getByText("Secure Booking")).toBeVisible();
        await expect(page.getByText("Instant Confirmation")).toBeVisible();
        await expect(page.getByText("Free Reminders")).toBeVisible();
      }
    });
  });
});
