"""Google Calendar integration for reading availability and booking appointments."""

import logging
import os
import time
from datetime import datetime, timedelta, timezone

# Allow Google OAuth to return additional scopes (e.g. adwords) without error
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.encryption import decrypt_json, encrypt_json
from app.models.doctor import Doctor
from app.services.reminder_service import clinic_tz

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/calendar"]

# Store PKCE code_verifiers keyed by doctor_id (in production use Redis)
_pkce_store: dict[str, dict] = {}
_PKCE_TTL = 600  # 10 minutes


class GoogleCalendarService:
    """Manages Google Calendar OAuth, availability checks, and appointment booking."""

    @staticmethod
    def _get_flow() -> Flow:
        """Create a Google OAuth flow with the configured credentials."""
        client_config = {
            "web": {
                "client_id": settings.GOOGLE_CLIENT_ID,
                "client_secret": settings.GOOGLE_CLIENT_SECRET,
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": [settings.GOOGLE_REDIRECT_URI],
            }
        }
        flow = Flow.from_client_config(client_config, scopes=SCOPES)
        flow.redirect_uri = settings.GOOGLE_REDIRECT_URI
        return flow

    @staticmethod
    async def _build_service(token_data, db: AsyncSession = None, doctor_id: str = None):
        """Build an authorized Calendar API service from stored token data.

        If ``db`` and ``doctor_id`` are provided and the access token has
        expired, the credentials are refreshed using the stored refresh token
        and the updated token is persisted back to the database.

        ``token_data`` may be a dict (legacy/unencrypted) or an encrypted
        string produced by :func:`encrypt_json`.
        """
        token_data = decrypt_json(token_data)
        creds = Credentials(
            token=token_data["token"],
            refresh_token=token_data.get("refresh_token"),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=settings.GOOGLE_CLIENT_ID,
            client_secret=settings.GOOGLE_CLIENT_SECRET,
        )

        # Refresh expired credentials when possible
        if creds.expired and creds.refresh_token:
            from google.auth.transport.requests import Request

            creds.refresh(Request())

            # Persist the refreshed token back to the database
            if db is not None and doctor_id is not None:
                result = await db.execute(
                    select(Doctor).where(Doctor.id == doctor_id)
                )
                doctor = result.scalar_one()
                updated_token_data = dict(token_data)
                updated_token_data["token"] = creds.token
                doctor.google_calendar_token = encrypt_json(updated_token_data)
                await db.flush()

        return build("calendar", "v3", credentials=creds)

    async def get_auth_url(self, doctor_id: str, state: str) -> str:
        """Generate a Google OAuth consent URL.

        Args:
            doctor_id: The doctor's UUID (keys the PKCE verifier).
            state: Signed OAuth ``state`` token. Never pass the raw doctor id:
                a raw doctor id lets anyone bind their Google account to
                another clinic.

        Returns:
            The authorization URL the frontend should redirect the doctor to.
        """
        flow = self._get_flow()
        auth_url, _ = flow.authorization_url(
            access_type="offline",
            prompt="consent",
            state=state,
        )

        # Store the PKCE code_verifier so handle_callback can use it
        code_verifier = getattr(flow, "code_verifier", None)
        if code_verifier:
            logger.info("Storing PKCE code_verifier for doctor %s", doctor_id)
            # Cleanup expired entries
            now = time.time()
            expired = [k for k, v in _pkce_store.items() if v["expires"] < now]
            for k in expired:
                del _pkce_store[k]
            _pkce_store[doctor_id] = {
                "code_verifier": code_verifier,
                "expires": now + _PKCE_TTL,
            }

        return auth_url

    async def handle_callback(
        self, code: str, doctor_id: str, db: AsyncSession
    ) -> dict:
        """Exchange the OAuth authorization code for tokens and persist them.

        Args:
            code: Authorization code returned by Google.
            doctor_id: UUID of the doctor to store the tokens against.
            db: Active database session.

        Returns:
            A dict with ``calendar_id`` and ``connected`` status.
        """
        flow = self._get_flow()

        # Restore the PKCE code_verifier from the auth URL step
        pkce_entry = _pkce_store.pop(doctor_id, None)
        if pkce_entry and pkce_entry.get("code_verifier"):
            flow.code_verifier = pkce_entry["code_verifier"]
            logger.info("Restored PKCE code_verifier for doctor %s", doctor_id)

        flow.fetch_token(code=code)
        credentials = flow.credentials

        token_data = {
            "token": credentials.token,
            "refresh_token": credentials.refresh_token,
            "token_uri": credentials.token_uri,
            "client_id": credentials.client_id,
            "client_secret": credentials.client_secret,
            "scopes": credentials.scopes,
        }

        # Fetch the primary calendar ID
        service = build("calendar", "v3", credentials=credentials)
        calendar = service.calendars().get(calendarId="primary").execute()
        calendar_id = calendar.get("id", "primary")

        # Persist to database
        result = await db.execute(
            select(Doctor).where(Doctor.id == doctor_id)
        )
        doctor = result.scalar_one()
        doctor.google_calendar_token = encrypt_json(token_data)
        doctor.google_calendar_id = calendar_id
        doctor.google_calendar_connected = True
        await db.commit()
        await db.refresh(doctor)

        return {"calendar_id": calendar_id, "connected": True}

    async def get_busy_periods(
        self, doctor_id: str, date: str, db: AsyncSession, calendar_id: str | None = None,
    ) -> list[tuple[datetime, datetime]]:
        """Busy (start, end) periods on ``date`` (clinic timezone) for a calendar.

        ``calendar_id`` selects a practitioner's calendar under the clinic's
        Google account; defaults to the clinic calendar. Raises on API failure so
        callers can fail closed instead of offering slots they cannot verify.
        """
        doctor = (await db.execute(select(Doctor).where(Doctor.id == doctor_id))).scalar_one()
        if not doctor.google_calendar_connected or not doctor.google_calendar_token:
            raise ValueError("Google Calendar is not connected for this doctor.")
        service = await self._build_service(doctor.google_calendar_token, db=db, doctor_id=str(doctor.id))
        day_start = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=clinic_tz())
        events = service.events().list(
            calendarId=calendar_id or doctor.google_calendar_id or "primary",
            timeMin=day_start.isoformat(),
            timeMax=(day_start + timedelta(days=1)).isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute().get("items", [])
        busy = []
        for event in events:
            start = event.get("start", {}).get("dateTime")
            end = event.get("end", {}).get("dateTime")
            if start and end:
                busy.append((datetime.fromisoformat(start), datetime.fromisoformat(end)))
        return busy

    async def get_available_slots(
        self, doctor_id: str, date: str, db: AsyncSession
    ) -> list[dict]:
        """Return free slots for a given date.

        Reads the doctor's calendar events for the requested day and returns
        the gaps within clinic hours (clinic timezone) that fit one slot.

        Args:
            doctor_id: UUID of the doctor.
            date: Date string in ``YYYY-MM-DD`` format.
            db: Active database session.

        Returns:
            A list of dicts, each with ``start`` and ``end`` ISO timestamps.
        """
        result = await db.execute(
            select(Doctor).where(Doctor.id == doctor_id)
        )
        doctor = result.scalar_one()

        if not doctor.google_calendar_connected or not doctor.google_calendar_token:
            return []

        service = await self._build_service(doctor.google_calendar_token, db=db, doctor_id=str(doctor.id))
        calendar_id = doctor.google_calendar_id or "primary"

        # Working hours in the clinic timezone (CLINIC_TIMEZONE, default Asia/Kolkata)
        open_h, open_m = map(int, settings.CLINIC_DEFAULT_OPEN_TIME.split(":"))
        close_h, close_m = map(int, settings.CLINIC_DEFAULT_CLOSE_TIME.split(":"))
        day_start = datetime.strptime(date, "%Y-%m-%d").replace(
            hour=open_h, minute=open_m, second=0, tzinfo=clinic_tz()
        )
        day_end = day_start.replace(hour=close_h, minute=close_m)

        events_result = service.events().list(
            calendarId=calendar_id,
            timeMin=day_start.isoformat(),
            timeMax=day_end.isoformat(),
            singleEvents=True,
            orderBy="startTime",
        ).execute()
        events = events_result.get("items", [])

        # Collect busy periods
        busy_periods: list[tuple[datetime, datetime]] = []
        for event in events:
            start = event["start"].get("dateTime")
            end = event["end"].get("dateTime")
            if start and end:
                busy_periods.append(
                    (datetime.fromisoformat(start), datetime.fromisoformat(end))
                )
        busy_periods.sort(key=lambda p: p[0])

        # Compute free slots
        slot_duration = timedelta(minutes=settings.SLOT_DURATION_MINUTES)
        free_slots: list[dict] = []
        current = day_start

        for busy_start, busy_end in busy_periods:
            while current + slot_duration <= busy_start:
                free_slots.append(
                    {
                        "start": current.isoformat(),
                        "end": (current + slot_duration).isoformat(),
                    }
                )
                current += slot_duration
            if busy_end > current:
                current = busy_end

        # Remaining slots after last busy period
        while current + slot_duration <= day_end:
            free_slots.append(
                {
                    "start": current.isoformat(),
                    "end": (current + slot_duration).isoformat(),
                }
            )
            current += slot_duration

        return free_slots

    async def book_slot(
        self,
        doctor_id: str,
        slot_start: datetime,
        patient_name: str,
        patient_phone: str,
        treatment: str,
        db: AsyncSession,
        calendar_id: str | None = None,
        duration_minutes: int | None = None,
        practitioner_name: str | None = None,
    ) -> dict:
        """Create a calendar event for a patient appointment.

        ``calendar_id`` targets a practitioner's calendar (defaults to the
        clinic calendar); ``duration_minutes`` defaults to SLOT_DURATION_MINUTES.

        Args:
            doctor_id: UUID of the doctor.
            slot_start: Start time of the booked slot (timezone-aware).
            patient_name: Name of the patient.
            patient_phone: Patient's phone number.
            treatment: Treatment or service being booked.
            db: Active database session.

        Returns:
            A dict with ``event_id``, ``start``, ``end``, and ``summary``.

        Raises:
            ValueError: If the doctor's Google Calendar is not connected.
        """
        result = await db.execute(
            select(Doctor).where(Doctor.id == doctor_id)
        )
        doctor = result.scalar_one()

        if not doctor.google_calendar_connected or not doctor.google_calendar_token:
            raise ValueError("Google Calendar is not connected for this doctor.")

        service = await self._build_service(doctor.google_calendar_token, db=db, doctor_id=str(doctor.id))
        calendar_id = calendar_id or doctor.google_calendar_id or "primary"

        slot_end = slot_start + timedelta(minutes=duration_minutes or settings.SLOT_DURATION_MINUTES)
        summary = f"{treatment} — {patient_name}"
        if practitioner_name:
            summary = f"{summary} ({practitioner_name})"
        description = (
            f"Patient: {patient_name}\n"
            f"Phone: {patient_phone}\n"
            f"Treatment: {treatment}\n"
            + (f"Practitioner: {practitioner_name}\n" if practitioner_name else "")
            + "Booked via PatientPlex AI"
        )

        event = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": slot_start.isoformat(), "timeZone": str(clinic_tz())},
            "end": {"dateTime": slot_end.isoformat(), "timeZone": str(clinic_tz())},
            "reminders": {
                "useDefault": False,
                "overrides": [
                    {"method": "popup", "minutes": 30},
                ],
            },
        }

        created_event = (
            service.events()
            .insert(calendarId=calendar_id, body=event)
            .execute()
        )

        return {
            "event_id": created_event["id"],
            "start": created_event["start"]["dateTime"],
            "end": created_event["end"]["dateTime"],
            "summary": created_event["summary"],
        }


    async def delete_event(
        self,
        doctor_id: str,
        event_id: str,
        db: AsyncSession,
        calendar_id: str | None = None,
    ) -> dict:
        """Delete (cancel) a calendar event by its Google event ID.

        Args:
            doctor_id: UUID of the doctor who owns the calendar.
            event_id: The Google Calendar event ID to delete.
            db: Active database session.

        Returns:
            A dict with ``deleted`` status and ``event_id``.

        Raises:
            ValueError: If the doctor's Google Calendar is not connected.
        """
        result = await db.execute(
            select(Doctor).where(Doctor.id == doctor_id)
        )
        doctor = result.scalar_one()

        if not doctor.google_calendar_connected or not doctor.google_calendar_token:
            raise ValueError("Google Calendar is not connected for this doctor.")

        service = await self._build_service(
            doctor.google_calendar_token, db=db, doctor_id=str(doctor.id)
        )
        calendar_id = calendar_id or doctor.google_calendar_id or "primary"

        try:
            service.events().delete(
                calendarId=calendar_id, eventId=event_id
            ).execute()
            logger.info("Deleted calendar event %s for doctor %s", event_id, doctor_id)
            return {"deleted": True, "event_id": event_id}
        except Exception as exc:
            logger.warning(
                "Failed to delete calendar event %s: %s", event_id, type(exc).__name__
            )
            raise

    async def update_event(
        self,
        doctor_id: str,
        event_id: str,
        updates: dict,
        db: AsyncSession,
    ) -> dict:
        """Update (patch) a calendar event.

        Args:
            doctor_id: UUID of the doctor.
            event_id: The Google Calendar event ID to update.
            updates: Dict of event fields to patch (summary, start, end, etc.).
            db: Active database session.

        Returns:
            A dict with the updated event fields.
        """
        result = await db.execute(
            select(Doctor).where(Doctor.id == doctor_id)
        )
        doctor = result.scalar_one()

        if not doctor.google_calendar_connected or not doctor.google_calendar_token:
            raise ValueError("Google Calendar is not connected for this doctor.")

        service = await self._build_service(
            doctor.google_calendar_token, db=db, doctor_id=str(doctor.id)
        )
        calendar_id = doctor.google_calendar_id or "primary"

        updated_event = (
            service.events()
            .patch(calendarId=calendar_id, eventId=event_id, body=updates)
            .execute()
        )
        return {
            "event_id": updated_event["id"],
            "summary": updated_event.get("summary"),
            "start": updated_event.get("start", {}).get("dateTime"),
            "end": updated_event.get("end", {}).get("dateTime"),
        }


google_calendar_service = GoogleCalendarService()
