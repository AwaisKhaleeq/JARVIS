"""
skills/google/calendar.py — Google Calendar for JARVIS.

Read upcoming / today's events, create and delete events, and find free
time slots. All times are handled in the laptop's local timezone; inputs
accept ISO 8601 strings ("2026-10-17T15:00", "2026-10-17") or datetime /
date objects. A date without a time creates an all-day event.

Every function takes an optional `account` (default "main") and is wrapped
by @google_api so errors are logged and an empty result is returned.
Calendar id comes from google.default_calendar_id in config.yaml.
Supports: all accounts (uni only if its admin allows third-party apps).

Scope used: https://www.googleapis.com/auth/calendar
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any

from core.logger import log_action
from skills.google.auth import _cfg, get_google_service, google_api, record_error


# ----------------------------------------------------------------- helpers
def _service(account: str) -> Any | None:
    """Return the Calendar v3 service for an account (None if unavailable)."""
    return get_google_service("calendar", "v3", account=account)


def _calendar_id() -> str:
    """Return the calendar to use (google.default_calendar_id)."""
    return str(_cfg().get("google.default_calendar_id", "primary"))


def _local_tz():
    """Return the laptop's local timezone as a tzinfo."""
    return datetime.now().astimezone().tzinfo


def _parse_datetime(value: Any) -> datetime | date:
    """
    Parse user/LLM input into an aware datetime, or a date for all-day values.

    Accepts datetime, date, or ISO strings ("2026-10-17T15:00", "2026-10-17 15:00",
    "2026-10-17", with optional "Z"/offset). Naive datetimes get the local timezone.
    """
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=_local_tz())
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("Z", "+00:00")
    if len(text) == 10:
        return date.fromisoformat(text)
    parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_local_tz())


def _parse_date(value: Any) -> date:
    """Parse a date (date/datetime/ISO string, or "today"/"tomorrow")."""
    if isinstance(value, datetime):
        return value.astimezone(_local_tz()).date()
    if isinstance(value, date):
        return value
    text = str(value).strip().lower()
    today = datetime.now(_local_tz()).date()
    if text in ("", "today"):
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(text[:10])


def _event_time(raw: dict[str, Any]) -> str:
    """Return an event start/end as ISO text (dateTime, or date for all-day events)."""
    return raw.get("dateTime") or raw.get("date") or ""


def _format_event(event: dict[str, Any]) -> dict[str, Any]:
    """Convert an API event into JARVIS's event dict."""
    start = event.get("start", {}) or {}
    return {
        "event_id": event.get("id"),
        "title": event.get("summary", "(no title)"),
        "start": _event_time(start),
        "end": _event_time(event.get("end", {}) or {}),
        "all_day": "date" in start and "dateTime" not in start,
        "location": event.get("location", ""),
        "description": (event.get("description") or "")[:500],
        "link": event.get("htmlLink", ""),
    }


def _list_events(service: Any, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """List events overlapping [start, end) on the configured calendar, expanded and ordered."""
    events: list[dict[str, Any]] = []
    page_token = None
    limit = int(_cfg().get("google.calendar_max_results", 50))
    while len(events) < limit:
        response = service.events().list(
            calendarId=_calendar_id(),
            timeMin=start.isoformat(),
            timeMax=end.isoformat(),
            singleEvents=True,
            orderBy="startTime",
            maxResults=min(250, limit - len(events)),
            pageToken=page_token,
        ).execute()
        events.extend(_format_event(e) for e in response.get("items", []) or [])
        page_token = response.get("nextPageToken")
        if not page_token:
            break
    return events


def _time_setting(key: str) -> time:
    """Read an "HH:MM" setting such as google.work_day_start."""
    return time.fromisoformat(str(_cfg().require(key)))


# ---------------------------------------------------------------- public API
@google_api("Calendar", default=list)
def get_events(days_ahead: int = 7, account: str = "main") -> list[dict[str, Any]]:
    """
    Fetch upcoming events from now until N days ahead.

    Parameters:
        days_ahead: how many days to look ahead (default 7).
        account:    account label/alias/email (default "main").

    Returns:
        list of dicts {event_id, title, start, end, all_day, location, description, link},
        ordered by start time. Empty list on error.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    now = datetime.now(_local_tz())
    return _list_events(service, now, now + timedelta(days=max(0, float(days_ahead))))


@google_api("Calendar", default=list)
def get_todays_events(account: str = "main") -> list[dict[str, Any]]:
    """
    Fetch every event today (local midnight to midnight, including ones already finished).

    Parameters:
        account: account label/alias/email (default "main").

    Returns: list of event dicts (same format as get_events). Empty on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    start = datetime.combine(datetime.now(_local_tz()).date(), time.min, tzinfo=_local_tz())
    return _list_events(service, start, start + timedelta(days=1))


@google_api("Calendar", default=lambda: None)
def create_event(
    title: str,
    start_datetime: Any,
    end_datetime: Any,
    description: str | None = None,
    account: str = "main",
) -> dict[str, Any] | None:
    """
    Create a calendar event.

    Parameters:
        title:          event title.
        start_datetime: ISO string / datetime ("2026-10-17T15:00"); a bare date makes an all-day event.
        end_datetime:   ISO string / datetime; for all-day events the (inclusive) last day.
        description:    optional notes.
        account:        account label/alias/email (default "main").

    Returns: the created event dict (see get_events), or None on error.
    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return None
    start = _parse_datetime(start_datetime)
    end = _parse_datetime(end_datetime)
    body: dict[str, Any] = {"summary": title}
    if description:
        body["description"] = description

    if isinstance(start, datetime) or isinstance(end, datetime):
        if not isinstance(start, datetime):
            start = datetime.combine(start, time.min, tzinfo=_local_tz())
        if not isinstance(end, datetime):
            end = datetime.combine(end, time.min, tzinfo=_local_tz())
        if end <= start:
            record_error("The event must end after it starts")
            return None
        body["start"] = {"dateTime": start.isoformat()}
        body["end"] = {"dateTime": end.isoformat()}
    else:
        if end < start:
            record_error("The event must end on or after its start date")
            return None
        # Google's all-day end date is exclusive.
        body["start"] = {"date": start.isoformat()}
        body["end"] = {"date": (end + timedelta(days=1)).isoformat()}

    created = service.events().insert(calendarId=_calendar_id(), body=body).execute()
    log_action("google", "Created calendar event", account=account, title=title, start=str(start))
    return _format_event(created)


@google_api("Calendar", default=lambda: False)
def delete_event(event_id: str, account: str = "main") -> bool:
    """
    Delete a calendar event by id.

    Parameters:
        event_id: the event id (from get_events / get_todays_events).
        account:  account label/alias/email (default "main").

    Returns: True on success, False on error.
    Supports: all accounts. The brain is instructed to confirm with the user first.
    """
    service = _service(account)
    if service is None:
        return False
    service.events().delete(calendarId=_calendar_id(), eventId=event_id).execute()
    log_action("google", "Deleted calendar event", account=account, event_id=event_id)
    return True


@google_api("Calendar", default=list)
def find_free_slots(date: Any, duration_minutes: int, account: str = "main") -> list[dict[str, Any]]:
    """
    Find free time windows on a day that are at least `duration_minutes` long.

    Only the working window google.work_day_start .. google.work_day_end
    (config.yaml) is searched; for today the search starts from now.
    Busy times come from the Calendar free/busy API, so private event
    details are not needed.

    Parameters:
        date:             ISO date ("2026-10-18"), date object, "today" or "tomorrow".
        duration_minutes: minimum slot length.
        account:          account label/alias/email (default "main").

    Returns:
        list of dicts {start, end, minutes} (ISO local times), earliest first. Empty on error
        or if the day is fully booked.

    Supports: all accounts.
    """
    service = _service(account)
    if service is None:
        return []
    tz = _local_tz()
    day = _parse_date(date)
    window_start = datetime.combine(day, _time_setting("google.work_day_start"), tzinfo=tz)
    window_end = datetime.combine(day, _time_setting("google.work_day_end"), tzinfo=tz)
    now = datetime.now(tz)
    if day == now.date():
        # Round up to the next 5 minutes so slots look natural.
        rounded = now + timedelta(minutes=(5 - now.minute % 5) % 5)
        window_start = max(window_start, rounded.replace(second=0, microsecond=0))
    if window_start >= window_end:
        return []

    response = service.freebusy().query(body={
        "timeMin": window_start.isoformat(),
        "timeMax": window_end.isoformat(),
        "items": [{"id": _calendar_id()}],
    }).execute()
    calendar = (response.get("calendars", {}) or {}).get(_calendar_id(), {}) or {}
    if calendar.get("errors"):
        record_error(f"Free/busy lookup failed: {calendar['errors']}")
        return []
    busy = sorted(
        (datetime.fromisoformat(b["start"].replace("Z", "+00:00")).astimezone(tz),
         datetime.fromisoformat(b["end"].replace("Z", "+00:00")).astimezone(tz))
        for b in calendar.get("busy", []) or []
    )

    needed = timedelta(minutes=max(1, int(duration_minutes)))
    slots: list[dict[str, Any]] = []
    cursor = window_start
    for busy_start, busy_end in busy:
        if busy_start - cursor >= needed:
            slots.append({"start": cursor.isoformat(timespec="minutes"),
                          "end": busy_start.isoformat(timespec="minutes"),
                          "minutes": int((busy_start - cursor).total_seconds() // 60)})
        cursor = max(cursor, busy_end)
    if window_end - cursor >= needed:
        slots.append({"start": cursor.isoformat(timespec="minutes"),
                      "end": window_end.isoformat(timespec="minutes"),
                      "minutes": int((window_end - cursor).total_seconds() // 60)})
    return slots
