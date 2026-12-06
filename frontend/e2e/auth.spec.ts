import { test, expect } from "@playwright/test";
import { isBackendAvailable, TEST_DOCTOR, setFakeAuthToken } from "./helpers/auth";

test.describe("Auth flows", () => {
  let backendUp: boolean;

  test.beforeAll(async () => {
    backendUp = await isBackendAvailable();
  });

  test.describe("Login page", () => {
    test("renders the login form", async ({ page }) => {
      await page.goto("/login");

      await expect(page.getByRole("heading", { name: "Welcome back" })).toBeVisible();
      await expect(page.getByPlaceholder("priya@clinic.com")).toBeVisible();
      await expect(page.getByPlaceholder("Enter your password")).toBeVisible();
      await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
    });

    test("shows validation errors for empty fields", async ({ page }) => {
      await page.goto("/login");
      await page.getByRole("button", { name: "Sign in" }).click();

      await expect(page.getByText("Email is required")).toBeVisible();
      await expect(page.getByText("Password is required")).toBeVisible();
    });

    test("shows error for invalid credentials", async ({ page }) => {
      test.skip(!backendUp, "Backend not available");

      await page.goto("/login");
      await page.getByPlaceholder("priya@clinic.com").fill("wrong@example.com");
      await page.getByPlaceholder("Enter your password").fill("WrongPassword123");
      await page.getByRole("button", { name: "Sign in" }).click();

      // The API should return an error — shown in the red alert banner
      await expect(
        page.locator(".bg-red-50").filter({ hasText: /failed|invalid|not found/i }),
      ).toBeVisible({ timeout: 15_000 });
    });

    test("successful login redirects to dashboard or onboarding", async ({ page }) => {
      test.skip(!backendUp, "Backend not available");

      await page.goto("/login");
      await page.getByPlaceholder("priya@clinic.com").fill(TEST_DOCTOR.email);
      await page.getByPlaceholder("Enter your password").fill(TEST_DOCTOR.password);
      await page.getByRole("button", { name: "Sign in" }).click();

      // Should navigate away from /login
      await page.waitForURL(
        (url) => url.pathname.startsWith("/dashboard") || url.pathname.startsWith("/onboarding"),
        { timeout: 15_000 },
      );

      const url = new URL(page.url());
      expect(
        url.pathname.startsWith("/dashboard") || url.pathname.startsWith("/onboarding"),
      ).toBe(true);
    });

    test("toggle password visibility", async ({ page }) => {
      await page.goto("/login");
      const passwordInput = page.getByPlaceholder("Enter your password");
      await passwordInput.fill("MySecret");

      // Initially type=password
      await expect(passwordInput).toHaveAttribute("type", "password");

      // Click the eye icon to show password
      await page.getByRole("button", { name: /show password/i }).click();
      await expect(passwordInput).toHaveAttribute("type", "text");

      // Click again to hide
      await page.getByRole("button", { name: /hide password/i }).click();
      await expect(passwordInput).toHaveAttribute("type", "password");
    });

    test("link to signup page works", async ({ page }) => {
      await page.goto("/login");
      await page.getByRole("link", { name: "Create one" }).click();
      await expect(page).toHaveURL(/\/signup/);
    });

    test("link to forgot password page works", async ({ page }) => {
      await page.goto("/login");
      await page.getByRole("link", { name: "Forgot password?" }).click();
      await expect(page).toHaveURL(/\/forgot-password/);
    });
  });

  test.describe("Logout", () => {
    test("clearing token redirects to login", async ({ page }) => {
      // Set a fake token so the middleware allows access
      await setFakeAuthToken(page);

      // Navigate to dashboard — the middleware should let us through
      // but the client-side auth context will likely fail /auth/me and redirect
      await page.goto("/dashboard");

      // If the backend is down, the auth context clears the token and redirects
      // Either way we should end up at /login eventually
      await page.waitForURL((url) => url.pathname.startsWith("/login"), {
        timeout: 20_000,
      });
      expect(page.url()).toContain("/login");
    });
  });

  test.describe("Forgot Password page", () => {
    test("renders the reset form", async ({ page }) => {
      await page.goto("/forgot-password");

      await expect(page.getByRole("heading", { name: "Reset your password" })).toBeVisible();
      await expect(page.getByPlaceholder("priya@clinic.com")).toBeVisible();
      await expect(page.getByRole("button", { name: "Send reset link" })).toBeVisible();
    });

    test("validates email is required", async ({ page }) => {
      await page.goto("/forgot-password");
      await page.getByRole("button", { name: "Send reset link" }).click();

      await expect(page.getByText("Email is required")).toBeVisible();
    });

    test("submits and shows confirmation", async ({ page }) => {
      test.skip(!backendUp, "Backend not available");

      await page.goto("/forgot-password");
      await page.getByPlaceholder("priya@clinic.com").fill(TEST_DOCTOR.email);
      await page.getByRole("button", { name: "Send reset link" }).click();

      // Should show the "Check your email" confirmation
      await expect(
        page.getByRole("heading", { name: "Check your email" }),
      ).toBeVisible({ timeout: 15_000 });
    });

    test("back to sign in link works", async ({ page }) => {
      await page.goto("/forgot-password");
      await page.getByRole("link", { name: "Back to sign in" }).click();
      await expect(page).toHaveURL(/\/login/);
    });
  });
});
