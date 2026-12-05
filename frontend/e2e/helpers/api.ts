/**
 * Test-setup helpers that call the backend API directly.
 * These are used in beforeAll / beforeEach hooks to seed state
 * that tests depend on (appointments, etc.).
 */

const API_BASE =
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000/api/v1";

/** Convenience wrapper — JSON POST with auth. */
async function apiPost(
  path: string,
  body: Record<string, unknown>,
  token: string,
): Promise<Record<string, unknown> | null> {
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${token}`,
      },
      body: JSON.stringify(body),
    });
    if (res.ok) return (await res.json()) as Record<string, unknown>;
  } catch {
    // Backend unavailable
  }
  return null;
}

/** Convenience wrapper — JSON GET with auth. */
async function apiGet(
  path: string,
  token: string,
): Promise<Record<string, unknown> | null> {
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (res.ok) return (await res.json()) as Record<string, unknown>;
  } catch {
    // Backend unavailable
  }
  return null;
}

/**
 * Book a test appointment for today.
 * Returns the appointment object or null when the backend is unreachable.
 */
export async function createTestAppointment(
  token: string,
  overrides: Record<string, unknown> = {},
): Promise<Record<string, unknown> | null> {
  const today = new Date().toLocaleDateString("en-CA"); // YYYY-MM-DD
  return apiPost(
    "/appointments/book",
    {
      patient_name: "Test Patient",
      patient_phone: "9876543210",
      treatment: "General Consultation",
      date: today,
      time: "10:00",
      source: "Walk-in",
      ...overrides,
    },
    token,
  );
}

/**
 * Fetch the list of appointments (most recent first).
 */
export async function getAppointments(
  token: string,
  params: Record<string, string> = {},
): Promise<Record<string, unknown> | null> {
  const qs = new URLSearchParams(params).toString();
  return apiGet(`/appointments/${qs ? `?${qs}` : ""}`, token);
}

/**
 * Update an appointment's status.
 */
export async function updateAppointmentStatus(
  token: string,
  appointmentId: string,
  status: string,
): Promise<Record<string, unknown> | null> {
  try {
    const res = await fetch(
      `${API_BASE}/appointments/${appointmentId}/status`,
      {
        method: "PUT",
        headers: {
          "Content-Type": "application/json",
          Authorization: `Bearer ${token}`,
        },
        body: JSON.stringify({ status }),
      },
    );
    if (res.ok) return (await res.json()) as Record<string, unknown>;
  } catch {
    // Backend unavailable
  }
  return null;
}

/**
 * Fetch the doctor profile (/auth/me).
 */
export async function getMe(
  token: string,
): Promise<Record<string, unknown> | null> {
  return apiGet("/auth/me", token);
}
