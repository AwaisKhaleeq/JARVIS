"""
skills/icloud — PHASE 3: Apple iCloud integration (Mail, Calendar, Contacts).

Modules
-------
  auth.py      credentials from .env + IMAP / SMTP / CalDAV / CardDAV connections
  mail.py      get_unread_count, read_inbox, search_emails, get_email, send_email,
               mark_read, move_to_folder, list_folders            (IMAP + SMTP)
  calendar.py  get_calendars, get_events, get_todays_events, create_event,
               delete_event, find_free_slots                      (CalDAV)
  contacts.py  list_contacts, search_contacts, get_contact         (CardDAV)

Registered exactly like skills/google:
  * ICLOUD_SKILLS          {tool_name: function}
  * ICLOUD_SKILL_SPECS     descriptions + argument schemas shown to the LLM
  * ICloudSkill            the Skill (name "icloud" in config.yaml skills.enabled):
                           exposes every spec as a Tool, adds an iCloud status line
                           (unread mail + today's events) to every prompt, and
                           detects when you say "iCloud"/"Apple" so the brain
                           knows which provider you mean.

Single account: iCloud uses one Apple ID from .env, so iCloud tools have no
`account` argument (unlike Google's main/work/uni).

NOT available — and why
-----------------------
Apple only exposes Mail (IMAP/SMTP), Calendars (CalDAV) and Contacts
(CardDAV) through open standard protocols that accept an app-specific
password. Everything else is private:
  * iCloud Drive  — no public protocol; only Apple's private web API, which
                    needs the real password + interactive 2FA (pyicloud) and
                    breaks without notice
  * iCloud Photos — same private API as Drive; no app-specific-password access
  * Reminders     — since iOS 13 "upgraded" Reminders are no longer served over
                    CalDAV (old lists may still appear as VTODO calendars; they
                    are excluded from event calendars here)
  * Notes         — stored in a private CloudKit database; no third-party access
For those, Google equivalents (Drive, Photos, Tasks) are available via skills/google.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills.base import Skill, Tool
from skills.icloud import auth, calendar, contacts, mail


# ======================================================================
# Function specs
# ======================================================================
@dataclass(frozen=True)
class ICloudFunctionSpec:
    """Describes one iCloud function for the LLM and the dispatcher."""

    name: str
    func: Callable[..., Any]
    description: str
    params: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    writes: bool = False


def _p(kind: str, description: str, **extra: Any) -> dict[str, Any]:
    """Shorthand for a JSON-schema property."""
    return {"type": kind, "description": description, **extra}


_CAL_PARAM = _p("string", "Calendar name; omit for the default calendar, or 'all' for every calendar")

ICLOUD_SKILL_SPECS: list[ICloudFunctionSpec] = [
    # ------------------------------------------------------------- Mail
    ICloudFunctionSpec(
        "icloud_mail_get_unread_count", mail.get_unread_count,
        "Number of unread emails in the iCloud (Apple) Mail inbox.",
    ),
    ICloudFunctionSpec(
        "icloud_mail_read_inbox", mail.read_inbox,
        "Latest emails in the iCloud Mail inbox (sender, subject, snippet, date, email_id). "
        "Use for 'any new iCloud email?', 'check my Apple mail'.",
        {"max_results": _p("integer", "How many emails (default 10)")},
    ),
    ICloudFunctionSpec(
        "icloud_mail_search", mail.search_emails,
        "Search iCloud Mail for emails whose subject or sender contains a keyword.",
        {"query": _p("string", "Keyword or sender name/address"),
         "max_results": _p("integer", "Maximum results (default 10)"),
         "folder": _p("string", "Folder to search (default INBOX)")},
        ("query",),
    ),
    ICloudFunctionSpec(
        "icloud_mail_get_email", mail.get_email,
        "Read the full body and headers of one iCloud email by email_id (from read_inbox/search).",
        {"email_id": _p("string", "Email UID"),
         "folder": _p("string", "Folder the email is in (default INBOX)")},
        ("email_id",),
    ),
    ICloudFunctionSpec(
        "icloud_mail_send", mail.send_email,
        "Send a plain-text email from the iCloud address. ONLY call after reading the recipient, "
        "subject and body back to the user and getting an explicit 'yes'. Use "
        "icloud_contacts_search first to find an address by name.",
        {"to": _p("string", "Recipient email address(es), comma-separated"),
         "subject": _p("string", "Subject line"),
         "body": _p("string", "Plain-text body")},
        ("to", "subject", "body"), writes=True,
    ),
    ICloudFunctionSpec(
        "icloud_mail_mark_read", mail.mark_read,
        "Mark an iCloud email as read.",
        {"email_id": _p("string", "Email UID"), "folder": _p("string", "Folder (default INBOX)")},
        ("email_id",), writes=True,
    ),
    ICloudFunctionSpec(
        "icloud_mail_move", mail.move_to_folder,
        "Move an iCloud email to another folder (a folder name, or 'trash', 'archive', 'junk').",
        {"email_id": _p("string", "Email UID"),
         "folder_name": _p("string", "Destination folder"),
         "source_folder": _p("string", "Current folder (default INBOX)")},
        ("email_id", "folder_name"), writes=True,
    ),
    ICloudFunctionSpec(
        "icloud_mail_list_folders", mail.list_folders,
        "List the iCloud Mail folders (mailboxes).",
    ),
    # ---------------------------------------------------------- Calendar
    ICloudFunctionSpec(
        "icloud_calendar_list", calendar.get_calendars,
        "List the user's iCloud (Apple) calendars.",
    ),
    ICloudFunctionSpec(
        "icloud_calendar_get_events", calendar.get_events,
        "Upcoming iCloud/Apple calendar events. For a specific day use start_date (e.g. 'tomorrow') "
        "with days_ahead=1.",
        {"days_ahead": _p("integer", "Number of days to cover (default 7)"),
         "calendar_name": _CAL_PARAM,
         "start_date": _p("string", "Optional first day: YYYY-MM-DD, 'today' or 'tomorrow'")},
    ),
    ICloudFunctionSpec(
        "icloud_calendar_get_todays_events", calendar.get_todays_events,
        "Today's iCloud/Apple calendar events.",
        {"calendar_name": _CAL_PARAM},
    ),
    ICloudFunctionSpec(
        "icloud_calendar_create_event", calendar.create_event,
        "Create an event in an iCloud calendar. Times are local ISO 8601 ('2026-10-17T15:00'); a date "
        "alone makes an all-day event. Assume 1 hour if no end time is given.",
        {"title": _p("string", "Event title"),
         "start_datetime": _p("string", "Start, ISO 8601 local time or date"),
         "end_datetime": _p("string", "End, ISO 8601 local time or date"),
         "description": _p("string", "Optional notes"),
         "calendar_name": _p("string", "Calendar to add it to (omit for the default)")},
        ("title", "start_datetime", "end_datetime"), writes=True,
    ),
    ICloudFunctionSpec(
        "icloud_calendar_delete_event", calendar.delete_event,
        "Delete an iCloud calendar event by event_uid. ONLY call after reading the event back to "
        "the user and getting an explicit 'yes'.",
        {"event_uid": _p("string", "Event UID from icloud_calendar_get_events"),
         "calendar_name": _p("string", "Calendar it is in (omit to search all)")},
        ("event_uid",), writes=True,
    ),
    ICloudFunctionSpec(
        "icloud_calendar_find_free_slots", calendar.find_free_slots,
        "Find free time on a day in the iCloud calendars (all calendars unless one is named).",
        {"date": _p("string", "Day as YYYY-MM-DD, or 'today' / 'tomorrow'"),
         "duration_minutes": _p("integer", "Required length in minutes"),
         "calendar_name": _p("string", "Optional single calendar to check")},
        ("date", "duration_minutes"),
    ),
    # ---------------------------------------------------------- Contacts
    ICloudFunctionSpec(
        "icloud_contacts_search", contacts.search_contacts,
        "Find someone in iCloud (Apple) Contacts by name; returns name, email and phone.",
        {"name": _p("string", "Name (or part of it) to search for")},
        ("name",),
    ),
    ICloudFunctionSpec(
        "icloud_contacts_list", contacts.list_contacts,
        "List iCloud contacts alphabetically.",
        {"max_results": _p("integer", "How many (default 20)")},
    ),
    ICloudFunctionSpec(
        "icloud_contacts_get", contacts.get_contact,
        "Full details of one iCloud contact (addresses, birthday, notes...) by vcard_url.",
        {"vcard_url": _p("string", "vcard_url from icloud_contacts_search / list")},
        ("vcard_url",),
    ),
]

#: {tool_name: function} — every iCloud function, for the brain / scripts to call dynamically.
ICLOUD_SKILLS: dict[str, Callable[..., Any]] = {spec.name: spec.func for spec in ICLOUD_SKILL_SPECS}

#: {tool_name: description} — when the brain should call each function.
ICLOUD_SKILL_DESCRIPTIONS: dict[str, str] = {spec.name: spec.description for spec in ICLOUD_SKILL_SPECS}

#: Short guide added to every prompt (with the status line) so the model knows the tools exist.
ICLOUD_PROMPT_GUIDE = (
    "iCloud tools: icloud_mail_* (Apple Mail: unread, inbox, search, read, send, move), "
    "icloud_calendar_* (Apple calendars: events, create, delete, free slots), "
    "icloud_contacts_* (Apple contacts: search, list, details). Not available: iCloud Drive, "
    "Photos, Reminders and Notes (Apple offers no third-party access)."
)


ICLOUD_PROMPT_GUIDE_NO_MAIL = (
    "iCloud tools: icloud_calendar_* (Apple calendars: events, create, delete, free slots), "
    "icloud_contacts_* (Apple contacts: search, list, details). iCloud Mail is not set up on this Apple ID — "
    "use Gmail/Outlook for email. Not available: iCloud Drive, Photos, Reminders and Notes."
)


# ======================================================================
# Dispatch helpers
# ======================================================================
def _coerce(value: Any, schema: dict[str, Any]) -> Any:
    """Coerce an LLM argument to its schema type ("10" -> 10)."""
    kind = schema.get("type")
    try:
        if kind == "integer" and not isinstance(value, bool):
            return int(float(value))
        if kind == "string" and value is not None and not isinstance(value, str):
            return str(value)
    except (TypeError, ValueError):
        pass
    return value


def invoke(spec: ICloudFunctionSpec, arguments: dict[str, Any]) -> dict[str, Any]:
    """
    Run one iCloud function synchronously and wrap the outcome for the LLM.

    Drops unknown/empty arguments, coerces numbers, and returns
    {"ok", "service": "icloud", "result", "error"}. Runs in a worker thread.
    """
    accepted = set(inspect.signature(spec.func).parameters)
    kwargs = {
        key: _coerce(value, spec.params.get(key, {}))
        for key, value in (arguments or {}).items()
        if key in accepted and value is not None and not (isinstance(value, str) and not value.strip())
    }
    auth.clear_error()
    result = spec.func(**kwargs)
    error = auth.last_error()
    return {"ok": error is None, "service": "icloud", "result": result, "error": error}


def _short_time(value: str) -> str:
    """'2026-10-17T15:00+05:00' -> '15:00'; all-day dates -> 'all day'."""
    if "T" not in value:
        return "all day"
    try:
        return datetime.fromisoformat(value).strftime("%H:%M")
    except ValueError:
        return value


def _quiet(func: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, str | None]:
    """Call an iCloud function and return (result, error) from the same worker thread."""
    result = func(*args, **kwargs)
    return result, auth.last_error()


# ======================================================================
# The Skill registered with JARVIS
# ======================================================================
class ICloudSkill(Skill):
    """iCloud Mail, Calendar and Contacts for the Apple ID in .env."""

    name = "icloud"
    description = "Apple iCloud Mail (IMAP/SMTP), Calendar (CalDAV) and Contacts (CardDAV)"
    phase = 3

    def __init__(self, config: Config) -> None:
        """Point the auth module at the JARVIS config and prepare the status cache."""
        super().__init__(config)
        auth.configure(config)
        self._status_text: str | None = None
        self._status_at = 0.0
        self._refresh_task: asyncio.Task | None = None
        self._check_task: asyncio.Task | None = None

    # ---------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        """Log whether iCloud is configured and test the connections in the background."""
        if not auth.is_configured():
            logger.warning(auth.message("icloud_not_configured"))
            return

        async def _check() -> None:
            """Test Mail / Calendar / Contacts without delaying JARVIS startup."""
            results = await asyncio.to_thread(auth.check_all)
            for service, (ok, detail) in results.items():
                if ok:
                    logger.info("iCloud {} connected ({})", service, detail)
                elif service.startswith("mail") and not auth.mail_enabled():
                    if service == "mail":
                        logger.info("iCloud Mail skipped: {}", detail)  # expected, not an error
                else:
                    logger.warning("iCloud {} unavailable: {}", service, detail)

        self._check_task = asyncio.create_task(_check())
        log_action("icloud", "iCloud skill ready", apple_id=auth.apple_id())

    async def teardown(self) -> None:
        """Cancel a still-running startup check."""
        if self._check_task and not self._check_task.done():
            self._check_task.cancel()

    # -------------------------------------------------------------- tools
    def _make_handler(self, spec: ICloudFunctionSpec) -> Callable[..., Any]:
        """Build the async tool handler for one spec (blocking I/O runs in a thread)."""

        async def handler(**arguments: Any) -> dict[str, Any]:
            """Execute the iCloud function off the event loop and return its wrapped outcome."""
            outcome = await asyncio.to_thread(invoke, spec, arguments)
            if spec.writes and outcome.get("ok"):
                self._status_at = 0.0  # data changed -> refresh the status line next turn
            return outcome

        return handler

    def tools(self) -> list[Tool]:
        """Expose every iCloud function as an LLM tool (none if credentials are missing)."""
        if not auth.is_configured():
            return []
        return [
            Tool(
                name=spec.name,
                description=spec.description,
                parameters={"type": "object", "properties": dict(spec.params), "required": list(spec.required)},
                handler=self._make_handler(spec),
                writes=spec.writes,
                account_param=None,
                meta={"service": "icloud"},
            )
            for spec in ICLOUD_SKILL_SPECS
            if auth.mail_enabled() or not spec.name.startswith("icloud_mail_")  # no mailbox -> no mail tools
        ]

    # --------------------------------------------------- account detection
    def detect_account(self, text: str) -> str | None:
        """
        Return "icloud" if the user's words point at iCloud.

        Strong aliases ("icloud", "me.com") count anywhere; weak ones ("apple",
        "iphone") only directly before a mail/calendar/contacts word
        ("my Apple calendar", "iPhone contacts"), so "buy apples" doesn't count.
        """
        lowered = text.lower()
        own = auth.apple_id().lower()
        if own and own in lowered:
            return "icloud"
        strong = [str(w).lower() for w in (self.config.get("icloud.aliases") or [])]
        if any(re.search(rf"(?<![\w.]){re.escape(w)}(?![\w])", lowered) for w in strong if w):
            return "icloud"
        weak = [str(w).lower() for w in (self.config.get("icloud.weak_aliases") or [])]
        keywords = self.config.get("tools.domain_keywords") or {}
        nouns = sorted({str(k).lower() for d in ("email", "calendar", "contacts") for k in keywords.get(d, [])},
                       key=len, reverse=True)
        if weak and nouns:
            pattern = (rf"\b(?:{'|'.join(map(re.escape, weak))})(?:'s)?\s+(?:\w+\s+)?"
                       rf"(?:{'|'.join(map(re.escape, nouns))})\b")
            if re.search(pattern, lowered):
                return "icloud"
        return None

    # ------------------------------------------------------ status context
    async def _refresh_status(self) -> str:
        """Fetch iCloud unread count and today's events (in parallel worker threads)."""
        calendar_name = str(self.config.get("icloud.context_calendar") or "all")
        max_events = int(self.config.get("icloud.context_max_events", 5))
        has_mail = auth.mail_enabled()
        unread, unread_err = 0, None
        if has_mail:
            (unread, unread_err), (events, events_err) = await asyncio.gather(
                asyncio.to_thread(_quiet, mail.get_unread_count),
                asyncio.to_thread(_quiet, calendar.get_todays_events, calendar_name),
            )
            mail_part = f" {unread} unread email{'s' if unread != 1 else ''}" if not unread_err else " email unavailable"
        else:
            events, events_err = await asyncio.to_thread(_quiet, calendar.get_todays_events, calendar_name)
            mail_part = " calendar and contacts (no iCloud Mail on this Apple ID)"
        lines = [f"iCloud ({auth.apple_id()}):" + mail_part]
        if events_err:
            lines.append("Today's iCloud events: unavailable")
        elif events:
            shown = "; ".join(f"{_short_time(e['start'])} {e['title']}" for e in events[:max_events])
            more = f" (+{len(events) - max_events} more)" if len(events) > max_events else ""
            lines.append(f"Today's iCloud events: {shown}{more}")
        else:
            lines.append("Today's iCloud events: none")
        lines.append(ICLOUD_PROMPT_GUIDE if has_mail else ICLOUD_PROMPT_GUIDE_NO_MAIL)
        text = "\n".join(lines)
        self._status_text, self._status_at = text, time.monotonic()
        return text

    async def prompt_hook(self) -> str | None:
        """
        iCloud status block for every prompt: unread count + today's events.

        Cached for icloud.context_refresh_minutes; the refresh runs as a shared
        background task, so a slow iCloud server never blocks a reply for longer
        than tools.prompt_hook_timeout_seconds (the registry's time box).
        """
        if not auth.is_configured():
            return None
        ttl = float(self.config.get("icloud.context_refresh_minutes", 2)) * 60
        if self._status_text and time.monotonic() - self._status_at < ttl:
            return self._status_text
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_status())
        if self._status_text:  # stale-while-revalidate: answer now, refresh in the background
            return self._status_text
        try:
            return await asyncio.shield(self._refresh_task)
        except Exception as exc:
            logger.warning("iCloud status refresh failed: {}", exc)
            return self._status_text or ICLOUD_PROMPT_GUIDE


__all__ = [
    "ICLOUD_SKILLS",
    "ICLOUD_SKILL_SPECS",
    "ICLOUD_SKILL_DESCRIPTIONS",
    "ICLOUD_PROMPT_GUIDE",
    "ICloudFunctionSpec",
    "ICloudSkill",
    "invoke",
]
