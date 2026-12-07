"""
skills/icloud/calendar.py — iCloud Calendar via CalDAV (caldav library).

List calendars, read upcoming / today's events, create and delete events,
and find free time on a day. Connects to icloud.caldav_url with the
app-specific password from .env (see skills/icloud/auth.py).

Calendar selection (`calendar_name` argument):
  * None  -> icloud.default_calendar from config.yaml ("Home"); if no calendar
             has that name, the first event calendar is used
  * "all" -> every event calendar (Reminders lists are excluded)
  * name  -> that calendar (case-insensitive)
find_free_slots() treats None as "all", because you are busy if ANY
calendar has an event.

Times: everything is returned in the laptop's local timezone; inputs accept
ISO 8601 strings ("2026-10-17T15:00", "2026-10-17") or datetime/date
objects. Recurring events are expanded into individual occurrences.

Every function is wrapped by @icloud_api: errors are logged, an empty
result is returned, and the reason is recorded for the LLM.
"""

from __future__ import annotations

import threading
import time as time_module
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

from loguru import logger

from core.logger import log_action
from skills.icloud.auth import _cfg, get_caldav_client, icloud_api, last_error, message, record_error, setting

_calendar_cache: dict[str, Any] = {"at": 0.0, "items": []}
_cache_lock = threading.Lock()


# ----------------------------------------------------------------- helpers
def _local_tz():
    """Return the laptop's local timezone."""
    return datetime.now().astimezone().tzinfo


def _to_local(value: Any) -> datetime | date:
    """Normalise an iCalendar date/datetime to local time (dates stay dates)."""
    if isinstance(value, datetime):
        return value.astimezone(_local_tz()) if value.tzinfo else value.replace(tzinfo=_local_tz())
    return value


def _parse_datetime(value: Any) -> datetime | date:
    """Parse ISO text / datetime / date into an aware local datetime, or a date for all-day values."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=_local_tz())
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("Z", "+00:00")
    if len(text) == 10:
        return date.fromisoformat(text)
    parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_local_tz())


def _parse_day(value: Any) -> date:
    """Parse a day: date/datetime/ISO text, "today" or "tomorrow"."""
    if isinstance(value, datetime):
        return value.astimezone(_local_tz()).date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip().lower()
    today = datetime.now(_local_tz()).date()
    if text in ("", "today"):
        return today
    if text == "tomorrow":
        return today + timedelta(days=1)
    return date.fromisoformat(text[:10])


def _day_start(day: date) -> datetime:
    """Local midnight at the start of `day`."""
    return datetime.combine(day, time.min, tzinfo=_local_tz())


def _iso(value: datetime | date) -> str:
    """ISO text for an event time (minutes precision for datetimes)."""
    return value.isoformat(timespec="minutes") if isinstance(value, datetime) else value.isoformat()


def _calendar_name(cal: Any) -> str:
    """Return a calendar's display name across caldav versions."""
    try:
        name = cal.get_display_name()
        if name:
            return str(name)
    except Exception:
        pass
    return str(getattr(cal, "name", "") or cal.url)


def _supports_events(cal: Any) -> bool:
    """True if a calendar holds events (iCloud Reminders lists only hold VTODO)."""
    try:
        components = [str(c).upper() for c in cal.get_supported_components()]
        return not components or "VEVENT" in components
    except Exception:
        return True


def _discover(force: bool = False) -> list[dict[str, Any]]:
    """
    Return [{name, url, components}] for every calendar, cached for
    icloud.calendar_cache_seconds. Raises nothing; returns [] on failure.
    """
    ttl = float(setting("calendar_cache_seconds", 300))
    with _cache_lock:
        if not force and _calendar_cache["items"] and time_module.monotonic() - _calendar_cache["at"] < ttl:
            return list(_calendar_cache["items"])
    if not force:
        cached = _load_disk_cache()
        if cached:
            with _cache_lock:
                _calendar_cache.update(at=time_module.monotonic(), items=cached)
            return list(cached)
    client = get_caldav_client(verify=False)
    if client is None:
        return []
    principal = client.principal()
    items = []
    for cal in principal.calendars():
        items.append({"name": _calendar_name(cal), "url": str(cal.url), "events": _supports_events(cal)})
    with _cache_lock:
        _calendar_cache.update(at=time_module.monotonic(), items=items)
    _save_disk_cache(items)
    logger.debug("Discovered {} iCloud calendars", len(items))
    return list(items)


def _disk_cache_path() -> Any:
    """File that remembers the calendar list across restarts (inside paths.memory_dir)."""
    return _cfg().path("paths.memory_dir") / "icloud_calendars.json"


def _load_disk_cache() -> list[dict[str, Any]] | None:
    """
    Calendar list saved by an earlier run, if younger than icloud.calendar_list_cache_hours
    and for the same Apple ID. Discovery costs ~10 s on iCloud; the list rarely changes.
    """
    import json

    from skills.icloud.auth import apple_id

    try:
        data = json.loads(_disk_cache_path().read_text(encoding="utf-8"))
        max_age = float(setting("calendar_list_cache_hours", 24)) * 3600
        if data.get("apple_id") == apple_id() and time_module.time() - float(data.get("saved", 0)) < max_age:
            return list(data.get("items") or []) or None
    except (OSError, ValueError, TypeError):
        pass
    return None


def _save_disk_cache(items: list[dict[str, Any]]) -> None:
    """Remember the calendar list for the next start (failures are ignored)."""
    import json

    from skills.icloud.auth import apple_id

    try:
        path = _disk_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"apple_id": apple_id(), "saved": time_module.time(), "items": items}),
                        encoding="utf-8")
    except OSError as exc:
        logger.debug("Could not save the iCloud calendar list: {}", exc)


def _open_calendars(calendar_name: str | None, none_means_all: bool = False) -> list[Any]:
    """
    Resolve `calendar_name` to caldav.Calendar objects (see module docstring).
    Records an error and returns [] if nothing matches.
    """
    import caldav

    discovered = [c for c in _discover() if c["events"]]
    if not discovered:
        if last_error() is None:
            record_error(message("icloud_not_found", what="Any calendar", name="", service="Calendar"))
        return []
    wanted = (calendar_name or "").strip()
    if not wanted and none_means_all:
        wanted = "all"
    if wanted.lower() == "all":
        chosen = discovered
    else:
        target = wanted or str(setting("default_calendar") or "")
        chosen = [c for c in discovered if c["name"].lower() == target.lower()]
        if not chosen and not wanted:
            chosen = discovered[:1]  # configured default doesn't exist: use the first calendar
            logger.info("iCloud calendar '{}' not found; using '{}'", target, chosen[0]["name"])
        if not chosen:
            names = ", ".join(c["name"] for c in discovered)
            record_error(message("icloud_not_found", what="Calendar", name=wanted, service="Calendar")
                         + f" Available: {names}")
            return []
    from urllib.parse import urlsplit

    clients: dict[str, Any] = {}
    calendars = []
    for item in chosen:
        # One client per host: iCloud keeps calendars on a per-user server (p132-caldav...),
        # and caldav refuses to join a URL from another host onto the discovery client.
        parts = urlsplit(item["url"])
        base = f"{parts.scheme}://{parts.netloc}"
        # A client per calendar (not per host): searches run in parallel threads and
        # an HTTP session shouldn't be shared between threads.
        client = get_caldav_client(verify=False, url=base)
        clients[item["url"]] = client
        if client is None:
            return []
        cal = caldav.Calendar(client=client, url=item["url"])
        cal.jarvis_name = item["name"]  # remember the display name without another request
        calendars.append(cal)
    return calendars


def _format_occurrence(component: Any, calendar_name: str) -> dict[str, Any] | None:
    """Convert one VEVENT occurrence into JARVIS's event dict (None if malformed)."""
    start_prop = component.get("DTSTART")
    if start_prop is None:
        return None
    start = _to_local(start_prop.dt)
    end_prop = component.get("DTEND")
    if end_prop is not None:
        end = _to_local(end_prop.dt)
    elif component.get("DURATION") is not None:
        end = start + component.get("DURATION").dt
    else:
        end = start + (timedelta(days=1) if not isinstance(start, datetime) else timedelta(0))
    all_day = not isinstance(start, datetime)
    if all_day and isinstance(end, date) and not isinstance(end, datetime):
        end = end - timedelta(days=1)  # iCalendar all-day DTEND is exclusive
    return {
        "event_uid": str(component.get("UID", "")),
        "title": str(component.get("SUMMARY", "(no title)")),
        "start": _iso(start),
        "end": _iso(end),
        "all_day": all_day,
        "location": str(component.get("LOCATION", "") or ""),
        "description": str(component.get("DESCRIPTION", "") or "")[:500],
        "calendar": calendar_name,
        "busy": str(component.get("TRANSP", "OPAQUE")).upper() != "TRANSPARENT",
        "_start": start,
        "_end": end,
    }


def _events_between(calendars: list[Any], start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Return expanded event occurrences in [start, end) across calendars, sorted by start."""
    from concurrent.futures import ThreadPoolExecutor

    def search(cal: Any) -> tuple[str, list[Any], Exception | None]:
        """One calendar's search (iCloud answers each in 1-4 s, so all run at once)."""
        name = getattr(cal, "jarvis_name", _calendar_name(cal))
        try:
            return name, cal.search(start=start, end=end, event=True, expand=True), None
        except Exception as exc:
            return name, [], exc

    events: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(calendars)))) as pool:
        outcomes = list(pool.map(search, calendars))
    for name, results, exc in outcomes:
        if exc is not None:
            logger.warning("iCloud calendar '{}' search failed: {}", name, exc)
            record_error(f"Could not read iCloud calendar '{name}': {exc}")
            continue
        for obj in results:
            try:
                instance = obj.icalendar_instance
                for component in instance.walk("VEVENT"):
                    formatted = _format_occurrence(component, name)
                    if formatted:
                        events.append(formatted)
            except Exception as exc:
                logger.debug("Skipping unparsable iCloud event: {}", exc)

    def sort_key(e: dict[str, Any]) -> datetime:
        """Sort all-day events at the start of their day."""
        s = e["_start"]
        return s if isinstance(s, datetime) else _day_start(s)

    events.sort(key=sort_key)
    return events


def _public(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip internal keys before returning events."""
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in events]


# ---------------------------------------------------------------- public API
@icloud_api("Calendar", default=list)
def get_calendars() -> list[dict[str, Any]]:
    """
    List all iCloud calendars.

    Returns:
        list of dicts {name, url, holds_events, is_default}. Reminders lists are
        included with holds_events=False. Empty on error.
    """
    items = _discover(force=True)
    default = str(setting("default_calendar") or "").lower()
    return [{"name": c["name"], "url": c["url"], "holds_events": c["events"],
             "is_default": c["name"].lower() == default} for c in items]


@icloud_api("Calendar", default=list)
def get_events(days_ahead: int = 7, calendar_name: str | None = None,
               start_date: Any = None) -> list[dict[str, Any]]:
    """
    Fetch upcoming events.

    Parameters:
        days_ahead:    how many days to cover (default 7).
        calendar_name: None = default calendar, "all" = every calendar, or a calendar name.
        start_date:    optional first day ("tomorrow", "2026-10-20"); default = now.
                       With a start_date the range starts at that day's midnight.

    Returns:
        list of dicts {event_uid, title, start, end, all_day, location, description,
        calendar, busy}, sorted by start. Empty on error.
    """
    calendars = _open_calendars(calendar_name)
    if not calendars:
        return []
    start = _day_start(_parse_day(start_date)) if start_date else datetime.now(_local_tz())
    end = start + timedelta(days=max(0.0, float(days_ahead)))
    return _public(_events_between(calendars, start, end))


@icloud_api("Calendar", default=list)
def get_todays_events(calendar_name: str | None = None) -> list[dict[str, Any]]:
    """
    Fetch every event today (local midnight to midnight, including finished ones).

    Parameters:
        calendar_name: None = default calendar, "all" = every calendar, or a calendar name.

    Returns: list of event dicts (see get_events). Empty on error.
    """
    calendars = _open_calendars(calendar_name)
    if not calendars:
        return []
    start = _day_start(datetime.now(_local_tz()).date())
    return _public(_events_between(calendars, start, start + timedelta(days=1)))


@icloud_api("Calendar", default=lambda: None)
def create_event(title: str, start_datetime: Any, end_datetime: Any, description: str | None = None,
                 calendar_name: str | None = None) -> dict[str, Any] | None:
    """
    Create an event in an iCloud calendar.

    Parameters:
        title:          event title.
        start_datetime: ISO local time ("2026-10-17T15:00") or a date ("2026-10-17") for all-day.
        end_datetime:   ISO local time, or for all-day events the (inclusive) last day.
        description:    optional notes.
        calendar_name:  target calendar (None = default calendar; "all" is not allowed).

    Returns: {event_uid, title, start, end, all_day, calendar} or None on error.
    """
    import icalendar

    if (calendar_name or "").lower() == "all":
        record_error("Choose one calendar to create the event in, not 'all'.")
        return None
    calendars = _open_calendars(calendar_name)
    if not calendars:
        return None
    cal = calendars[0]
    start = _parse_datetime(start_datetime)
    end = _parse_datetime(end_datetime)

    event = icalendar.Event()
    uid = f"{uuid.uuid4()}@jarvis"
    event.add("uid", uid)
    event.add("dtstamp", datetime.now(timezone.utc))
    event.add("summary", title)
    if description:
        event.add("description", description)

    if isinstance(start, datetime) or isinstance(end, datetime):
        if not isinstance(start, datetime):
            start = _day_start(start)
        if not isinstance(end, datetime):
            end = _day_start(end)
        if end <= start:
            record_error("The event must end after it starts.")
            return None
        # Stored in UTC so no VTIMEZONE block is needed; iCloud shows it in local time.
        event.add("dtstart", start.astimezone(timezone.utc))
        event.add("dtend", end.astimezone(timezone.utc))
        all_day = False
    else:
        if end < start:
            record_error("The event must end on or after its start date.")
            return None
        event.add("dtstart", start)
        event.add("dtend", end + timedelta(days=1))  # exclusive end for all-day events
        all_day = True

    ical = icalendar.Calendar()
    ical.add("prodid", f"-//{_cfg().get('jarvis.name')}//iCloud skill//EN")
    ical.add("version", "2.0")
    ical.add_component(event)
    cal.add_event(ical.to_ical().decode("utf-8"))
    name = getattr(cal, "jarvis_name", _calendar_name(cal))
    log_action("icloud", "Created calendar event", title=title, start=_iso(start), calendar=name)
    return {"event_uid": uid, "title": title, "start": _iso(start), "end": _iso(end),
            "all_day": all_day, "calendar": name}


@icloud_api("Calendar", default=lambda: False)
def delete_event(event_uid: str, calendar_name: str | None = None) -> bool:
    """
    Delete an event by its UID (from get_events / get_todays_events).

    Parameters:
        event_uid:     the event's UID.
        calendar_name: calendar to look in; None searches every calendar.

    Returns: True if deleted, False if not found or on error.
    The brain is instructed to read the event back and get a "yes" first.
    """
    from caldav.lib.error import NotFoundError

    calendars = _open_calendars(calendar_name, none_means_all=True)
    for cal in calendars:
        name = getattr(cal, "jarvis_name", "")
        target = None
        try:
            target = cal.event_by_uid(event_uid)
        except NotFoundError:
            continue
        except Exception as exc:
            # Some servers reject UID queries; iCloud stores objects as <UID>.ics.
            logger.debug("event_by_uid failed on '{}' ({}); trying direct URL", name, exc)
            try:
                import caldav

                guess = caldav.Event(client=cal.client, url=urljoin(str(cal.url), f"{event_uid}.ics"), parent=cal)
                guess.load()
                target = guess
            except Exception:
                continue
        if target is not None:
            target.delete()
            log_action("icloud", "Deleted calendar event", event_uid=event_uid, calendar=name)
            return True
    if calendars:
        record_error(message("icloud_not_found", what="Event", name=event_uid, service="Calendar"))
    return False


@icloud_api("Calendar", default=list)
def find_free_slots(date: Any, duration_minutes: int, calendar_name: str | None = None) -> list[dict[str, Any]]:
    """
    Find free time windows on a day that are at least `duration_minutes` long.

    Only icloud.work_day_start .. icloud.work_day_end is searched; for today the
    search starts now. Events marked "free" (TRANSP:TRANSPARENT) never block
    time; all-day events block the day only if icloud.all_day_events_busy is true.

    Parameters:
        date:             "2026-10-18", "today", "tomorrow", or a date object.
        duration_minutes: minimum slot length.
        calendar_name:    None = ALL calendars (you're busy if any calendar is), or a name.

    Returns: list of {start, end, minutes}, earliest first. Empty on error or a full day.
    """
    calendars = _open_calendars(calendar_name, none_means_all=True)
    if not calendars:
        return []
    tz = _local_tz()
    day = _parse_day(date)
    window_start = datetime.combine(day, time.fromisoformat(str(setting("work_day_start"))), tzinfo=tz)
    window_end = datetime.combine(day, time.fromisoformat(str(setting("work_day_end"))), tzinfo=tz)
    now = datetime.now(tz)
    if day == now.date():
        rounded = now + timedelta(minutes=(5 - now.minute % 5) % 5)
        window_start = max(window_start, rounded.replace(second=0, microsecond=0))
    if window_start >= window_end:
        return []

    all_day_busy = bool(setting("all_day_events_busy", False))
    busy: list[tuple[datetime, datetime]] = []
    for event in _events_between(calendars, _day_start(day), _day_start(day) + timedelta(days=1)):
        if not event["busy"]:
            continue
        if event["all_day"]:
            if all_day_busy:
                busy.append((window_start, window_end))
            continue
        busy.append((event["_start"], event["_end"]))
    busy.sort()

    needed = timedelta(minutes=max(1, int(duration_minutes)))
    slots: list[dict[str, Any]] = []
    cursor = window_start
    for busy_start, busy_end in busy:
        if busy_end <= cursor:
            continue
        if busy_start - cursor >= needed:
            slots.append({"start": _iso(cursor), "end": _iso(min(busy_start, window_end)),
                          "minutes": int((min(busy_start, window_end) - cursor).total_seconds() // 60)})
        cursor = max(cursor, busy_end)
        if cursor >= window_end:
            break
    if window_end - cursor >= needed:
        slots.append({"start": _iso(cursor), "end": _iso(window_end),
                      "minutes": int((window_end - cursor).total_seconds() // 60)})
    return [s for s in slots if s["minutes"] >= needed.total_seconds() // 60]
