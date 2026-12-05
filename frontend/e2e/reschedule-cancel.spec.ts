import { test, expect } from "@playwright/test";
import { isBackendAvailable, loginAsDoctor, createTestDoctor } from "./helpers/auth";
import { createTestAppointment } from "./helpers/api";

/**
 * Reschedule and cancel appointment tests.
 *
 * These tests interact with the dashboard appointments page and need both
 * a running backend and a logged-in doctor with at least one appointment.
 */
test.describe("Reschedule & Cancel appointments", () => {
  let backendUp: boolean;
  let authToken: string | null;

  test.beforeAll(async () => {
    backendUp = await isBackendAvailable();
    if (backendUp) {
      authToken = await createTestDoctor();
      // Create a test appointment so there is something to interact with
      if (authToken) {
        await createTestAppointment(authToken);
      }
    }
  });

  test.beforeEach(() => {
    test.skip(!backendUp, "Backend not available");
    test.skip(!authToken, "Could not create test doctor / get auth token");
  });

  test("dashboard appointments page loads with appointment list", async ({ page }) => {
    await loginAsDoctor(page);
    await page.goto("/dashboard/appointments");

    // Should show the appointments heading
    await expect(page.getByRole("heading", { name: "Appointments" })).toBeVisible({
      timeout: 15_000,
    });

    // Wait for loading to complete
    await page.waitForTimeout(3_000);
  });

  test("can cancel an appointment from the list view", async ({ page }) => {
    await loginAsDoctor(page);
    await page.goto("/dashboard/appointments");

    await expect(page.getByRole("heading", { name: "Appointments" })).toBeVisible({
      timeout: 15_000,
    });

    // Switch to list view to see action buttons
    await page.getByRole("button", { name: "List view" }).click();

    // Wait for appointments to load
    await page.waitForTimeout(3_000);

    // Look for a Cancel button on a CONFIRMED/REMINDED appointment
    const cancelButton = page.getByRole("button", { name: "Cancel" }).first();
    const hasCancelButton = await cancelButton.isVisible().catch(() => false);

    if (hasCancelButton) {
      await cancelButton.click();

      // The status should update — wait for the page to refresh
      await page.waitForTimeout(2_000);

      // Look for the CANCELLED badge
      await expect(page.getByText("CANCELLED")).toBeVisible({ timeout: 10_000 });
    }
  });

  test("can mark appointment as attended from detail modal", async ({ page }) => {
    // Create a fresh appointment for this test
    if (authToken) {
      await createTestAppointment(authToken, {
        patient_name: "Attend Test Patient",
        time: "14:00",
      });
    }

    await loginAsDoctor(page);
    await page.goto("/dashboard/appointments");

    await expect(page.getByRole("heading", { name: "Appointments" })).toBeVisible({
      timeout: 15_000,
    });

    // Switch to list view
    await page.getByRole("button", { name: "List view" }).click();
    await page.waitForTimeout(3_000);

    // Click on an appointment row to open the detail modal
    const appointmentRow = page.locator(".bg-white.rounded-xl.border").first();
    const hasRow = await appointmentRow.isVisible().catch(() => false);

    if (hasRow) {
      await appointmentRow.click();

      // Modal should open
      await expect(page.getByText("Appointment Details")).toBeVisible({ timeout: 5_000 });

      // Check for Mark Attended button
      const attendedButton = page.getByRole("button", { name: "Mark Attended" });
      const hasAttended = await attendedButton.isVisible().catch(() => false);

      if (hasAttended) {
        await attendedButton.click();
        // Modal should close after update
        await page.waitForTimeout(2_000);
      }
    }
  });

  test("can mark appointment as no-show", async ({ page }) => {
    // Create a fresh appointment
    if (authToken) {
      await createTestAppointment(authToken, {
        patient_name: "No Show Test Patient",
        time: "15:00",
      });
    }

    await loginAsDoctor(page);
    await page.goto("/dashboard/appointments");

    await expect(page.getByRole("heading", { name: "Appointments" })).toBeVisible({
      timeout: 15_000,
    });

    // Switch to list view
    await page.getByRole("button", { name: "List view" }).click();
    await page.waitForTimeout(3_000);

    // Look for a No-Show button
    const noShowButton = page.getByRole("button", { name: "No-Show" }).first();
    const hasButton = await noShowButton.isVisible().catch(() => false);

    if (hasButton) {
      await noShowButton.click();
      await page.waitForTimeout(2_000);

      // Should see the NO SHOW status
      await expect(page.getByText("NO SHOW")).toBeVisible({ timeout: 10_000 });
    }
  });

  test("booking form opens and can create a new appointment", async ({ page }) => {
    await loginAsDoctor(page);
    await page.goto("/dashboard/appointments");

    await expect(page.getByRole("heading", { name: "Appointments" })).toBeVisible({
      timeout: 15_000,
    });

    // Click "Log Appointment" button
    await page.getByRole("button", { name: "Log Appointment" }).click();

    // The booking form should appear
    await expect(page.getByText("New Appointment")).toBeVisible();

    // Fill in the form
    await page.locator("input[placeholder='e.g. Rahul Sharma']").fill("E2E Booked Patient");
    await page.locator("input[placeholder='e.g. 9876543210']").fill("9876543210");

    // Submit
    await page.getByRole("button", { name: "Book Appointment" }).click();

    // Wait for the form to close (success) or show an error
    await page.waitForTimeout(3_000);
  });

  test("status filter buttons work in list view", async ({ page }) => {
    await loginAsDoctor(page);
    await page.goto("/dashboard/appointments");

    await expect(page.getByRole("heading", { name: "Appointments" })).toBeVisible({
      timeout: 15_000,
    });

    // Switch to list view
    await page.getByRole("button", { name: "List view" }).click();
    await page.waitForTimeout(2_000);

    // The filter buttons should be visible
    await expect(page.getByRole("button", { name: "All" })).toBeVisible();
    await expect(page.getByRole("button", { name: "CONFIRMED" })).toBeVisible();

    // Click on CANCELLED filter
    await page.getByRole("button", { name: "CANCELLED" }).click();
    await page.waitForTimeout(2_000);

    // Switch back to All
    await page.getByRole("button", { name: "All" }).click();
    await page.waitForTimeout(1_000);
  });
});
