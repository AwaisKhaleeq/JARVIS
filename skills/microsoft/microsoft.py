"""
skills/microsoft/microsoft.py — Outlook mail and calendar via Microsoft Graph (OPTIONAL skill).

Auth: MSAL **device code flow** as a public client. scripts/microsoft_login.py
prints a URL and a short code; you sign in on any browser/phone, and the
token cache is saved to microsoft.token_path (token_microsoft.json). After
that JARVIS refreshes tokens silently and never prompts.

  * MICROSOFT_CLIENT_ID   the Azure app registration's Application (client) ID
  * MICROSOFT_TENANT_ID   "consumers" (personal Outlook/Hotmail), "organizations"
                          (work/school), "common" (both) or a tenant GUID
  * MICROSOFT_CLIENT_SECRET is NOT used by the device-code flow (public clients
                          have no secret). It is read only for a future
                          confidential-client/daemon flow (see TODO in __init__).
The Azure app must have "Allow public client flows" = Yes.

API calls use `requests` against microsoft.graph_url with the bearer token;
429s honour Retry-After (one short retry) and a 401 triggers one token refresh.

Every function is wrapped by @safe_api: not configured / not logged in /
Graph errors / network errors are logged, recorded for the LLM, and an empty
result is returned.
"""

from __future__ import annotations

import html
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from loguru import logger

from core.logger import log_action
from skills._common import ConfigHolder, ErrorState, safe_api

CFG = ConfigHolder("microsoft")
ERRORS = ErrorState()
SERVICE = "Microsoft 365"
_cache_lock = threading.Lock()
_calendar_id_cache: dict[str, Any] = {"name": None, "id": None}
_WELL_KNOWN = {
    "inbox": "inbox", "archive": "archive", "trash": "deleteditems", "deleted": "deleteditems",
    "deleted items": "deleteditems", "bin": "deleteditems", "junk": "junkemail", "spam": "junkemail",
    "junk email": "junkemail", "sent": "sentitems", "sent items": "sentitems", "drafts": "drafts",
}


class GraphError(Exception):
    """A Microsoft Graph HTTP error with status and Graph error code."""

    def __init__(self, status: int, code: str, message: str) -> None:
        """Store the HTTP status, Graph error code and message."""
        super().__init__(f"{status} {code}: {message}")
        self.status, self.code, self.message = status, code, message


# ------------------------------------------------------------------ auth
def msg(key: str, **values: Any) -> str:
    """Render messages.<key> from config.yaml."""
    template = CFG.config.message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def is_configured() -> bool:
    """True if the client id and tenant are set in .env."""
    return bool(CFG.secret("client_id_env") and CFG.secret("tenant_id_env"))


def scopes() -> list[str]:
    """Graph scopes from config.yaml (MSAL adds offline_access/openid/profile itself)."""
    return [str(s) for s in (CFG.get("scopes") or [])]


def _load_cache() -> Any:
    """Load the MSAL token cache from token_microsoft.json (empty cache if missing)."""
    import msal

    cache = msal.SerializableTokenCache()
    path = CFG.path("token_path")
    if path.exists():
        try:
            cache.deserialize(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Microsoft token cache unreadable ({}); a new login is needed", exc)
    return cache


def _save_cache(cache: Any) -> None:
    """Persist the MSAL token cache if it changed."""
    if cache.has_state_changed:
        path = CFG.path("token_path")
        path.write_text(cache.serialize(), encoding="utf-8")


def make_app(cache: Any) -> Any:
    """Build the MSAL PublicClientApplication for the configured tenant."""
    import msal

    authority = f"{str(CFG.require('authority_base')).rstrip('/')}/{CFG.secret('tenant_id_env')}"
    return msal.PublicClientApplication(CFG.secret("client_id_env"), authority=authority, token_cache=cache,
                                        timeout=int(CFG.get("timeout_seconds", 20)))


def get_token(force_refresh: bool = False) -> str | None:
    """
    Return a valid Graph access token from the cache (refreshing silently), or None.

    Never prompts — if there is no cached account, records "run microsoft_login.py".
    """
    if not is_configured():
        ERRORS.record(msg("microsoft_not_configured"))
        return None
    with _cache_lock:
        cache = _load_cache()
        app = make_app(cache)
        accounts = app.get_accounts()
        if not accounts:
            ERRORS.record(msg("microsoft_not_logged_in"))
            return None
        result = app.acquire_token_silent(scopes(), account=accounts[0], force_refresh=force_refresh)
        _save_cache(cache)
    if not result or "access_token" not in result:
        detail = (result or {}).get("error_description", "") if result else ""
        logger.warning("Microsoft silent token failed: {}", detail or "no token")
        ERRORS.record(msg("microsoft_not_logged_in"))
        return None
    return str(result["access_token"])


def device_login(show: Any = print) -> dict[str, Any] | None:
    """
    Run the device-code login (used by scripts/microsoft_login.py).

    Prints Microsoft's "go to https://microsoft.com/devicelogin and enter CODE"
    message via `show`, waits until you finish (or the code expires), saves
    the token cache, and returns the MSAL result (None on failure, reason recorded).
    """
    if not is_configured():
        ERRORS.record(msg("microsoft_not_configured"))
        return None
    cache = _load_cache()
    app = make_app(cache)
    flow = app.initiate_device_flow(scopes=scopes())
    if "user_code" not in flow:
        ERRORS.record(f"Could not start Microsoft login: {flow.get('error_description') or flow}")
        return None
    show(flow["message"])
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        ERRORS.record(f"Microsoft login failed: {result.get('error_description') or result.get('error')}")
        return None
    with _cache_lock:
        _save_cache(cache)
    log_action("microsoft", "Microsoft login completed")
    return result


def _request(method: str, path: str, **kwargs: Any) -> Any:
    """
    Call Microsoft Graph and return parsed JSON (or None for 202/204).

    Retries once on 401 (fresh token) and once on a short 429. Raises GraphError.
    """
    import requests

    token = get_token()
    if token is None:
        raise PermissionError(ERRORS.last() or msg("microsoft_not_logged_in"))
    url = path if path.startswith("http") else f"{str(CFG.require('graph_url')).rstrip('/')}/{path.lstrip('/')}"
    headers = dict(kwargs.pop("headers", {}) or {})
    timeout = int(CFG.get("timeout_seconds", 20))
    for attempt in range(2):
        headers["Authorization"] = f"Bearer {token}"
        response = requests.request(method, url, headers=headers, timeout=timeout, **kwargs)
        if response.status_code == 401 and attempt == 0:
            token = get_token(force_refresh=True)
            if token is None:
                raise PermissionError(msg("microsoft_not_logged_in"))
            continue
        if response.status_code == 429 and attempt == 0:
            wait = int(response.headers.get("Retry-After", "5") or 5)
            if wait <= 10:
                time.sleep(wait)
                continue
        break
    if response.status_code in (202, 204):
        return None
    if response.status_code >= 400:
        try:
            err = response.json().get("error", {})
        except ValueError:
            err = {}
        raise GraphError(response.status_code, str(err.get("code", "")), str(err.get("message", response.text[:200])))
    return response.json() if response.content else None


def _classify(exc: Exception) -> str | None:
    """Map Graph/network/auth exceptions to clear messages."""
    import requests

    if isinstance(exc, PermissionError):
        return str(exc)
    if isinstance(exc, GraphError):
        if exc.status == 429:
            return msg("service_rate_limited", service=SERVICE, seconds="a few")
        if exc.status == 404:
            return msg("not_found", what="Item", name="(requested)", service=SERVICE)
        if exc.status in (401, 403):
            return f"Microsoft refused access ({exc.code}). Re-run scripts/microsoft_login.py and accept all permissions."
        return f"Microsoft Graph error {exc.status} {exc.code}: {exc.message}"
    if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
        return msg("service_unreachable", service=SERVICE, error=exc)
    return None


def _api(default: Any = None):
    """Shorthand for this module's safe_api decorator."""
    return safe_api(SERVICE, ERRORS, _classify, default if callable(default) else (lambda: default))


# --------------------------------------------------------------- helpers
def _limit(n: int | None) -> int:
    """Clamp a result count (default microsoft.max_results)."""
    return max(1, min(100, int(n or CFG.get("max_results", 10))))


def _local_tz():
    """The laptop's local timezone."""
    return datetime.now().astimezone().tzinfo


def _graph_time(value: dict[str, Any] | None, all_day: bool = False) -> str:
    """Graph {dateTime, timeZone} (UTC by default) -> local ISO text; all-day -> date only."""
    if not value or not value.get("dateTime"):
        return ""
    raw = value["dateTime"]
    if all_day:
        return raw[:10]
    text = re.sub(r"(\.\d{6})\d+", r"\1", raw)
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc) if str(value.get("timeZone", "UTC")).upper() == "UTC" \
            else parsed.replace(tzinfo=_local_tz())
    return parsed.astimezone(_local_tz()).isoformat(timespec="minutes")


def _parse_input_time(value: Any) -> datetime | date:
    """ISO text/datetime/date -> aware datetime (local if naive), or a date for all-day."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=_local_tz())
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("Z", "+00:00")
    if len(text) == 10:
        return date.fromisoformat(text)
    parsed = datetime.fromisoformat(text.replace(" ", "T", 1))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=_local_tz())


def _address(entry: dict[str, Any] | None) -> str:
    """Graph recipient -> 'Name <email>'."""
    email = (entry or {}).get("emailAddress") or {}
    name, addr = email.get("name") or "", email.get("address") or ""
    return f"{name} <{addr}>" if name and addr and name != addr else (addr or name)


def _summary(m: dict[str, Any]) -> dict[str, Any]:
    """Compact email dict."""
    return {"email_id": m.get("id"), "sender": _address(m.get("from")), "subject": m.get("subject") or "(no subject)",
            "snippet": (m.get("bodyPreview") or "")[:200], "date": _graph_time({"dateTime": m.get("receivedDateTime")}),
            "unread": not m.get("isRead", True)}


_SUMMARY_SELECT = "id,subject,from,receivedDateTime,bodyPreview,isRead"


def _event(e: dict[str, Any]) -> dict[str, Any]:
    """Compact event dict."""
    all_day = bool(e.get("isAllDay"))
    end = _graph_time(e.get("end"), all_day)
    if all_day and end:
        end = (date.fromisoformat(end) - timedelta(days=1)).isoformat()  # Graph's all-day end is exclusive
    return {"event_id": e.get("id"), "title": e.get("subject") or "(no title)",
            "start": _graph_time(e.get("start"), all_day), "end": end, "all_day": all_day,
            "location": (e.get("location") or {}).get("displayName", ""),
            "organizer": _address(e.get("organizer")), "online_meeting": (e.get("onlineMeeting") or {}).get("joinUrl"),
            "link": e.get("webLink")}


def _calendar_path() -> str:
    """Graph path of microsoft.default_calendar (falls back to the default calendar)."""
    wanted = str(CFG.get("default_calendar") or "").strip()
    if not wanted:
        return "me/calendar"
    with _cache_lock:
        if _calendar_id_cache["name"] == wanted and _calendar_id_cache["id"]:
            return f"me/calendars/{_calendar_id_cache['id']}"
    data = _request("GET", "me/calendars", params={"$select": "id,name,isDefaultCalendar", "$top": "100"}) or {}
    match = next((c for c in data.get("value", []) if str(c.get("name", "")).lower() == wanted.lower()), None)
    if match is None:
        logger.info("Outlook calendar '{}' not found; using the default calendar", wanted)
        return "me/calendar"
    with _cache_lock:
        _calendar_id_cache.update(name=wanted, id=match["id"])
    return f"me/calendars/{match['id']}"


def _events_between(start: datetime, end: datetime) -> list[dict[str, Any]]:
    """calendarView of the configured calendar between two aware datetimes, ordered by start."""
    data = _request("GET", f"{_calendar_path()}/calendarView", params={
        "startDateTime": start.astimezone(timezone.utc).isoformat(),
        "endDateTime": end.astimezone(timezone.utc).isoformat(),
        "$orderby": "start/dateTime", "$top": "100",
        "$select": "id,subject,start,end,isAllDay,location,organizer,onlineMeeting,webLink",
    }) or {}
    return [_event(e) for e in data.get("value", [])]


# ------------------------------------------------------------- mail API
@_api(default=lambda: 0)
def get_unread_count() -> int:
    """Number of unread emails in the Outlook inbox (0 on error; the error is reported separately)."""
    data = _request("GET", "me/mailFolders/inbox", params={"$select": "unreadItemCount"}) or {}
    return int(data.get("unreadItemCount", 0))


@_api(default=list)
def read_inbox(max_results: int = 10) -> list[dict[str, Any]]:
    """
    Latest Outlook inbox emails, newest first.

    Parameters:
        max_results: how many (default 10).

    Returns: list of {email_id, sender, subject, snippet, date, unread}. Empty on error.
    """
    data = _request("GET", "me/mailFolders/inbox/messages", params={
        "$top": str(_limit(max_results)), "$select": _SUMMARY_SELECT, "$orderby": "receivedDateTime desc"}) or {}
    return [_summary(m) for m in data.get("value", [])]


@_api(default=list)
def search_emails(query: str, max_results: int = 10) -> list[dict[str, Any]]:
    """
    Search all Outlook mail by keyword (subject, body, sender...).

    Parameters:
        query:       keyword(s).
        max_results: how many (default 10).

    Returns: list of email summary dicts (relevance order). Empty on error.
    """
    term = str(query or "").replace('"', "").strip()
    if not term:
        ERRORS.record("Give a keyword to search for.")
        return []
    data = _request("GET", "me/messages", params={
        "$search": f'"{term}"', "$top": str(_limit(max_results)), "$select": _SUMMARY_SELECT}) or {}
    return [_summary(m) for m in data.get("value", [])]


@_api(default=None)
def get_email(email_id: str) -> dict[str, Any] | None:
    """
    Full email (plain-text body, recipients, attachment names).

    Parameters:
        email_id: id from read_inbox / search_emails.

    Returns: {email_id, sender, to, cc, subject, date, body, attachments, unread, link}, or None.
    """
    m = _request("GET", f"me/messages/{email_id}", headers={"Prefer": 'outlook.body-content-type="text"'},
                 params={"$select": "id,subject,from,toRecipients,ccRecipients,receivedDateTime,body,"
                                    "hasAttachments,isRead,webLink"}) or {}
    body = html.unescape((m.get("body") or {}).get("content", "")).strip()
    max_chars = int(CFG.get("body_max_chars", 8000))
    if len(body) > max_chars:
        body = body[:max_chars] + "\n...[truncated]"
    attachments: list[str] = []
    if m.get("hasAttachments"):
        att = _request("GET", f"me/messages/{email_id}/attachments", params={"$select": "name"}) or {}
        attachments = [a.get("name") for a in att.get("value", [])]
    return {"email_id": m.get("id"), "sender": _address(m.get("from")),
            "to": ", ".join(_address(r) for r in m.get("toRecipients", [])),
            "cc": ", ".join(_address(r) for r in m.get("ccRecipients", [])),
            "subject": m.get("subject") or "(no subject)", "date": _graph_time({"dateTime": m.get("receivedDateTime")}),
            "body": body, "attachments": attachments, "unread": not m.get("isRead", True), "link": m.get("webLink")}


@_api(default=None)
def send_email(to: str, subject: str, body: str) -> dict[str, Any] | None:
    """
    Send a plain-text email from Outlook (a copy is saved to Sent Items).

    Parameters:
        to:      recipient(s), comma-separated.
        subject: subject line.
        body:    plain-text body.

    Returns: {"to", "subject"} on success, None on error.
    The brain is instructed to read the email back and get a "yes" first.
    """
    recipients = [r.strip() for r in str(to).split(",") if r.strip()]
    if not recipients:
        ERRORS.record("No recipient given.")
        return None
    _request("POST", "me/sendMail", json={
        "message": {"subject": subject, "body": {"contentType": "Text", "content": body},
                    "toRecipients": [{"emailAddress": {"address": r}} for r in recipients]},
        "saveToSentItems": True})
    log_action("microsoft", "Sent email", to=", ".join(recipients), subject=subject)
    return {"to": ", ".join(recipients), "subject": subject}


@_api(default=None)
def move_email(email_id: str, folder_name: str) -> dict[str, Any] | None:
    """
    Move an email to a folder.

    Parameters:
        email_id:    id of the email.
        folder_name: a folder's display name, or "archive", "trash"/"deleted", "junk"/"spam",
                     "inbox", "sent", "drafts".

    Returns: {"email_id" (new id after the move), "folder"} or None on error.
    """
    wanted = str(folder_name).strip().lower()
    destination = _WELL_KNOWN.get(wanted)
    label = folder_name
    if destination is None:
        folders = (_request("GET", "me/mailFolders", params={"$top": "100", "$select": "id,displayName"}) or {}).get("value", [])
        match = next((f for f in folders if str(f.get("displayName", "")).lower() == wanted), None)
        if match is None:
            names = ", ".join(f.get("displayName", "") for f in folders)
            ERRORS.record(msg("not_found", what="Folder", name=folder_name, service="Outlook") + f" Available: {names}")
            return None
        destination, label = match["id"], match.get("displayName", folder_name)
    moved = _request("POST", f"me/messages/{email_id}/move", json={"destinationId": destination}) or {}
    log_action("microsoft", "Moved email", folder=label)
    return {"email_id": moved.get("id"), "folder": label}


# --------------------------------------------------------- calendar API
@_api(default=list)
def get_events(days_ahead: int = 7) -> list[dict[str, Any]]:
    """
    Upcoming Outlook calendar events from now (microsoft.default_calendar).

    Parameters:
        days_ahead: how many days (default 7).

    Returns: list of {event_id, title, start, end, all_day, location, organizer,
    online_meeting, link}, by start time. Empty on error.
    """
    now = datetime.now(_local_tz())
    return _events_between(now, now + timedelta(days=max(0.0, float(days_ahead))))


@_api(default=list)
def get_todays_events() -> list[dict[str, Any]]:
    """All of today's Outlook events (local midnight to midnight). Empty on error."""
    start = datetime.combine(datetime.now(_local_tz()).date(), datetime.min.time(), tzinfo=_local_tz())
    return _events_between(start, start + timedelta(days=1))


@_api(default=None)
def create_event(title: str, start_datetime: Any, end_datetime: Any,
                 description: str | None = None) -> dict[str, Any] | None:
    """
    Create an Outlook calendar event.

    Parameters:
        title:          event title.
        start_datetime: ISO local time ("2026-10-17T15:00") or a date for all-day.
        end_datetime:   ISO local time, or for all-day events the (inclusive) last day.
        description:    optional notes.

    Returns: the created event dict, or None on error.
    """
    start, end = _parse_input_time(start_datetime), _parse_input_time(end_datetime)
    body: dict[str, Any] = {"subject": title}
    if description:
        body["body"] = {"contentType": "Text", "content": description}
    if isinstance(start, datetime) or isinstance(end, datetime):
        if not isinstance(start, datetime):
            start = datetime.combine(start, datetime.min.time(), tzinfo=_local_tz())
        if not isinstance(end, datetime):
            end = datetime.combine(end, datetime.min.time(), tzinfo=_local_tz())
        if end <= start:
            ERRORS.record("The event must end after it starts.")
            return None
        fmt = "%Y-%m-%dT%H:%M:%S"
        body["start"] = {"dateTime": start.astimezone(timezone.utc).strftime(fmt), "timeZone": "UTC"}
        body["end"] = {"dateTime": end.astimezone(timezone.utc).strftime(fmt), "timeZone": "UTC"}
    else:
        if end < start:
            ERRORS.record("The event must end on or after its start date.")
            return None
        body["isAllDay"] = True
        body["start"] = {"dateTime": f"{start.isoformat()}T00:00:00", "timeZone": "UTC"}
        body["end"] = {"dateTime": f"{(end + timedelta(days=1)).isoformat()}T00:00:00", "timeZone": "UTC"}
    created = _request("POST", f"{_calendar_path()}/events", json=body) or {}
    log_action("microsoft", "Created calendar event", title=title)
    return _event(created)


@_api(default=False)
def delete_event(event_id: str) -> bool:
    """
    Delete an Outlook calendar event by id.

    Parameters:
        event_id: id from get_events / get_todays_events.

    Returns: True on success, False on error.
    The brain is instructed to read the event back and get a "yes" first.
    """
    _request("DELETE", f"me/events/{event_id}")
    log_action("microsoft", "Deleted calendar event", event_id=event_id)
    return True


@_api(default=None)
def get_me() -> dict[str, Any] | None:
    """Return the signed-in user {display_name, email} (used by login/status)."""
    me = _request("GET", "me", params={"$select": "displayName,mail,userPrincipalName"}) or {}
    return {"display_name": me.get("displayName"), "email": me.get("mail") or me.get("userPrincipalName")}
