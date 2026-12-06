import { test, expect } from "@playwright/test";
import { isBackendAvailable } from "./helpers/auth";

test.describe("Signup journey", () => {
  let backendUp: boolean;

  test.beforeAll(async () => {
    backendUp = await isBackendAvailable();
  });

  test("renders the signup form with all fields", async ({ page }) => {
    await page.goto("/signup");

    await expect(page.getByRole("heading", { name: "Start your free trial" })).toBeVisible();
    await expect(page.getByText("14-day free trial")).toBeVisible();
    await expect(page.getByText("No credit card")).toBeVisible();

    // All form fields
    await expect(page.getByPlaceholder("Dr. Priya Sharma")).toBeVisible();
    await expect(page.getByPlaceholder("priya@clinic.com")).toBeVisible();
    await expect(page.getByPlaceholder("9876543210")).toBeVisible();
    await expect(page.getByPlaceholder("At least 8 characters")).toBeVisible();
    await expect(page.getByPlaceholder("Repeat your password")).toBeVisible();
    await expect(page.getByRole("button", { name: "Create account" })).toBeVisible();
  });

  test("validates required fields", async ({ page }) => {
    await page.goto("/signup");
    await page.getByRole("button", { name: "Create account" }).click();

    await expect(page.getByText("Name is required")).toBeVisible();
    await expect(page.getByText("Email is required")).toBeVisible();
    await expect(page.getByText("Phone is required")).toBeVisible();
    await expect(page.getByText("Password is required")).toBeVisible();
  });

  test("validates email format", async ({ page }) => {
    await page.goto("/signup");
    await page.getByPlaceholder("priya@clinic.com").fill("not-an-email");
    await page.getByRole("button", { name: "Create account" }).click();

    await expect(page.getByText("Enter a valid email")).toBeVisible();
  });

  test("validates phone number format", async ({ page }) => {
    await page.goto("/signup");
    await page.getByPlaceholder("Dr. Priya Sharma").fill("Dr. Test");
    await page.getByPlaceholder("priya@clinic.com").fill("test@example.com");
    await page.getByPlaceholder("9876543210").fill("123"); // Too short
    await page.getByPlaceholder("At least 8 characters").fill("TestPass123!");
    await page.getByPlaceholder("Repeat your password").fill("TestPass123!");
    await page.getByRole("button", { name: "Create account" }).click();

    await expect(page.getByText("Enter a valid 10-digit phone number")).toBeVisible();
  });

  test("validates password length", async ({ page }) => {
    await page.goto("/signup");
    await page.getByPlaceholder("At least 8 characters").fill("short");
    await page.getByRole("button", { name: "Create account" }).click();

    await expect(page.getByText("Password must be at least 8 characters")).toBeVisible();
  });

  test("validates password match", async ({ page }) => {
    await page.goto("/signup");
    await page.getByPlaceholder("At least 8 characters").fill("TestPass123!");
    await page.getByPlaceholder("Repeat your password").fill("Different123!");
    await page.getByRole("button", { name: "Create account" }).click();

    await expect(page.getByText("Passwords do not match")).toBeVisible();
  });

  test("successful signup redirects to onboarding", async ({ page }) => {
    test.skip(!backendUp, "Backend not available");

    // Use a unique email to avoid conflicts with existing test accounts
    const uniqueEmail = `e2e-${Date.now()}@example.com`;

    await page.goto("/signup");
    await page.getByPlaceholder("Dr. Priya Sharma").fill("Dr. E2E Test");
    await page.getByPlaceholder("priya@clinic.com").fill(uniqueEmail);
    await page.getByPlaceholder("9876543210").fill("9999999999");
    await page.getByPlaceholder("At least 8 characters").fill("TestPass123!");
    await page.getByPlaceholder("Repeat your password").fill("TestPass123!");

    await page.getByRole("button", { name: "Create account" }).click();

    // Should redirect to /onboarding after successful signup
    await page.waitForURL(/\/onboarding/, { timeout: 20_000 });
    expect(page.url()).toContain("/onboarding");
  });

  test("shows API error on duplicate email", async ({ page }) => {
    test.skip(!backendUp, "Backend not available");

    await page.goto("/signup");
    await page.getByPlaceholder("Dr. Priya Sharma").fill("Dr. Duplicate");
    await page.getByPlaceholder("priya@clinic.com").fill("test@example.com");
    await page.getByPlaceholder("9876543210").fill("9999999999");
    await page.getByPlaceholder("At least 8 characters").fill("TestPass123!");
    await page.getByPlaceholder("Repeat your password").fill("TestPass123!");

    await page.getByRole("button", { name: "Create account" }).click();

    // Should show an error (duplicate email)
    await expect(page.locator(".bg-red-50")).toBeVisible({ timeout: 15_000 });
  });

  test("link to login page works", async ({ page }) => {
    await page.goto("/signup");
    await page.getByRole("link", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/\/login/);
  });
});
