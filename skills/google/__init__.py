"""
skills/google — PHASE 2: Google integration (Gmail, Calendar, Drive, Photos,
Contacts, Tasks) across multiple Google accounts.

Modules
-------
  auth.py      OAuth2 for every account; get_google_service() used by all others
  gmail.py     read_inbox, search_emails, get_email, send_email, label_email, mark_read, get_unread_count
  calendar.py  get_events, get_todays_events, create_event, delete_event, find_free_slots
  drive.py     search_files, get_file_content, list_recent_files, upload_file, create_folder
  photos.py    list_albums, search_photos, get_recent_photos
  contacts.py  search_contacts, list_contacts, get_contact
  tasks.py     get_tasks, create_task, complete_task, delete_task, list_tasklists

How it plugs into JARVIS
------------------------
* GOOGLE_SKILLS          {tool_name: function} — every callable, for direct/dynamic use
* GOOGLE_SKILL_SPECS     descriptions + argument schemas the brain shows the LLM
* GOOGLE_ACCOUNT_SUPPORT which accounts each function supports
* GoogleSkill            the Skill registered with the brain (name "google" in
                         config.yaml skills.enabled). It exposes every spec as a
                         Tool (Groq function calling), injects a "current status"
                         line (unread mail, today's events, pending tasks on the
                         main account) into every prompt, and detects which
                         account you mean ("my work email" -> account="work").

Account support
---------------
  Gmail, Calendar, Drive, Contacts, Tasks : every account in google.accounts
                                            (main, work, uni). uni is a
                                            Workspace account — if its admin
                                            blocks third-party apps, calls
                                            return empty results with a clear
                                            warning instead of failing.
  Photos                                  : only google.photos_accounts (main),
                                            and only app-created media (Google
                                            API policy since March 2025).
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
from skills.google import auth, calendar, contacts, drive, gmail, photos, tasks


# ======================================================================
# Function specs — what each Google function does and when to use it
# ======================================================================
@dataclass(frozen=True)
class GoogleFunctionSpec:
    """Describes one Google function for the LLM and the dispatcher."""

    name: str
    func: Callable[..., Any]
    description: str
    params: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    writes: bool = False
    #: "all" -> every configured account; otherwise a config key listing allowed accounts.
    accounts: str = "all"


def _p(kind: str, description: str, **extra: Any) -> dict[str, Any]:
    """Shorthand for a JSON-schema property."""
    return {"type": kind, "description": description, **extra}


GOOGLE_SKILL_SPECS: list[GoogleFunctionSpec] = [
    # ------------------------------------------------------------- Gmail
    GoogleFunctionSpec(
        "gmail_read_inbox", gmail.read_inbox,
        "Get the latest emails in the inbox (sender, subject, snippet, date, id). Use for "
        "'check my email', 'any new mail?', 'what's in my inbox'.",
        {"max_results": _p("integer", "How many emails (default 10)")},
    ),
    GoogleFunctionSpec(
        "gmail_search_emails", gmail.search_emails,
        "Search emails with Gmail search syntax, e.g. 'from:ali', 'subject:invoice', 'is:unread', "
        "'newer_than:3d', 'has:attachment'. Use when the user asks for specific emails.",
        {"query": _p("string", "Gmail search query"),
         "max_results": _p("integer", "Maximum results (default 10)")},
        ("query",),
    ),
    GoogleFunctionSpec(
        "gmail_get_email", gmail.get_email,
        "Read the full body of one email by its email_id (from read_inbox/search). Use before "
        "summarising or answering questions about an email's content.",
        {"email_id": _p("string", "Gmail message id")},
        ("email_id",),
    ),
    GoogleFunctionSpec(
        "gmail_send_email", gmail.send_email,
        "Send a plain-text email. ONLY call after the user has explicitly confirmed the recipient, "
        "subject and body in this conversation. Look up addresses with contacts_search first if needed.",
        {"to": _p("string", "Recipient email address(es), comma-separated"),
         "subject": _p("string", "Subject line"),
         "body": _p("string", "Plain-text body, signed appropriately")},
        ("to", "subject", "body"), writes=True,
    ),
    GoogleFunctionSpec(
        "gmail_label_email", gmail.label_email,
        "Apply a label to an email (the label is created if missing).",
        {"email_id": _p("string", "Gmail message id"), "label_name": _p("string", "Label name")},
        ("email_id", "label_name"), writes=True,
    ),
    GoogleFunctionSpec(
        "gmail_mark_read", gmail.mark_read,
        "Mark an email as read.",
        {"email_id": _p("string", "Gmail message id")},
        ("email_id",), writes=True,
    ),
    GoogleFunctionSpec(
        "gmail_get_unread_count", gmail.get_unread_count,
        "Get the number of unread emails in the inbox.",
    ),
    # ---------------------------------------------------------- Calendar
    GoogleFunctionSpec(
        "calendar_get_events", calendar.get_events,
        "List upcoming calendar events for the next N days (title, start, end, location, id). "
        "Use for 'what's on this week', 'when is my next meeting'.",
        {"days_ahead": _p("integer", "Days to look ahead (default 7)")},
    ),
    GoogleFunctionSpec(
        "calendar_get_todays_events", calendar.get_todays_events,
        "List all of today's calendar events.",
    ),
    GoogleFunctionSpec(
        "calendar_create_event", calendar.create_event,
        "Create a calendar event. Times are local ISO 8601 ('2026-10-17T15:00'); a date alone "
        "('2026-10-17') makes an all-day event. If the user gives no end time, assume 1 hour.",
        {"title": _p("string", "Event title"),
         "start_datetime": _p("string", "Start, ISO 8601 local time or date"),
         "end_datetime": _p("string", "End, ISO 8601 local time or date"),
         "description": _p("string", "Optional notes")},
        ("title", "start_datetime", "end_datetime"), writes=True,
    ),
    GoogleFunctionSpec(
        "calendar_delete_event", calendar.delete_event,
        "Delete a calendar event by event_id. ONLY call after the user explicitly confirmed which event.",
        {"event_id": _p("string", "Event id from calendar_get_events")},
        ("event_id",), writes=True,
    ),
    GoogleFunctionSpec(
        "calendar_find_free_slots", calendar.find_free_slots,
        "Find free time windows on a given day that fit a meeting of the given length.",
        {"date": _p("string", "Day as YYYY-MM-DD, or 'today' / 'tomorrow'"),
         "duration_minutes": _p("integer", "Required length in minutes")},
        ("date", "duration_minutes"),
    ),
    # ------------------------------------------------------------- Drive
    GoogleFunctionSpec(
        "drive_search_files", drive.search_files,
        "Search Google Drive by name, content or type (e.g. 'budget', 'pdf invoice', 'sheets', 'folders').",
        {"query": _p("string", "What to search for"),
         "max_results": _p("integer", "Maximum results (default 10)")},
        ("query",),
    ),
    GoogleFunctionSpec(
        "drive_get_file_content", drive.get_file_content,
        "Read the text of a Google Doc/Sheet/Slides or text file by file_id (from drive_search_files).",
        {"file_id": _p("string", "Drive file id")},
        ("file_id",),
    ),
    GoogleFunctionSpec(
        "drive_list_recent_files", drive.list_recent_files,
        "List the most recently modified Drive files.",
        {"max_results": _p("integer", "How many (default 10)")},
    ),
    GoogleFunctionSpec(
        "drive_upload_file", drive.upload_file,
        "Upload a file from this laptop to Google Drive.",
        {"local_path": _p("string", "Full path of the local file"),
         "folder_id": _p("string", "Optional destination folder id")},
        ("local_path",), writes=True,
    ),
    GoogleFunctionSpec(
        "drive_create_folder", drive.create_folder,
        "Create a folder in Google Drive.",
        {"name": _p("string", "Folder name"),
         "parent_id": _p("string", "Optional parent folder id")},
        ("name",), writes=True,
    ),
    # ------------------------------------------------------------ Photos
    GoogleFunctionSpec(
        "photos_list_albums", photos.list_albums,
        "List Google Photos albums. Note: Google only exposes albums created by JARVIS itself.",
        accounts="google.photos_accounts",
    ),
    GoogleFunctionSpec(
        "photos_search", photos.search_photos,
        "Search Google Photos by date ('2024-07'), category ('food', 'pets', 'selfies') or filename text. "
        "Only app-created photos are visible (Google API policy).",
        {"query": _p("string", "Date, category or text")},
        ("query",), accounts="google.photos_accounts",
    ),
    GoogleFunctionSpec(
        "photos_get_recent", photos.get_recent_photos,
        "Get metadata (URL, date, filename) of the most recent photos visible to JARVIS.",
        {"max_results": _p("integer", "How many (default 10)")},
        accounts="google.photos_accounts",
    ),
    # ---------------------------------------------------------- Contacts
    GoogleFunctionSpec(
        "contacts_search", contacts.search_contacts,
        "Find a contact's email/phone by name. Use before emailing someone by name.",
        {"name": _p("string", "Name (or part of an email/phone) to search")},
        ("name",),
    ),
    GoogleFunctionSpec(
        "contacts_list", contacts.list_contacts,
        "List contacts (most recently changed first).",
        {"max_results": _p("integer", "How many (default 20)")},
    ),
    GoogleFunctionSpec(
        "contacts_get", contacts.get_contact,
        "Get full details of one contact (addresses, birthday, organisation, notes) by contact_id.",
        {"contact_id": _p("string", "Contact id such as people/c123")},
        ("contact_id",),
    ),
    # ------------------------------------------------------------- Tasks
    GoogleFunctionSpec(
        "tasks_get", tasks.get_tasks,
        "List pending tasks (to-dos) from the default or a given task list.",
        {"tasklist_id": _p("string", "Optional task list id from tasks_list_tasklists")},
    ),
    GoogleFunctionSpec(
        "tasks_create", tasks.create_task,
        "Create a task / to-do / reminder item.",
        {"title": _p("string", "Task title"),
         "notes": _p("string", "Optional details"),
         "due_date": _p("string", "Optional due date YYYY-MM-DD, 'today' or 'tomorrow'"),
         "tasklist_id": _p("string", "Optional task list id")},
        ("title",), writes=True,
    ),
    GoogleFunctionSpec(
        "tasks_complete", tasks.complete_task,
        "Mark a task as done by task_id (from tasks_get).",
        {"task_id": _p("string", "Task id"), "tasklist_id": _p("string", "Optional task list id")},
        ("task_id",), writes=True,
    ),
    GoogleFunctionSpec(
        "tasks_delete", tasks.delete_task,
        "Delete a task by task_id. ONLY call after the user explicitly confirmed which task.",
        {"task_id": _p("string", "Task id"), "tasklist_id": _p("string", "Optional task list id")},
        ("task_id",), writes=True,
    ),
    GoogleFunctionSpec(
        "tasks_list_tasklists", tasks.list_tasklists,
        "List the user's task lists.",
    ),
]

#: {tool_name: function} — every Google function, for brain.py / scripts to call dynamically.
GOOGLE_SKILLS: dict[str, Callable[..., Any]] = {spec.name: spec.func for spec in GOOGLE_SKILL_SPECS}

#: {tool_name: description} — when the brain should call each function.
GOOGLE_SKILL_DESCRIPTIONS: dict[str, str] = {spec.name: spec.description for spec in GOOGLE_SKILL_SPECS}

#: {tool_name: "all" | config key} — which accounts each function supports.
GOOGLE_ACCOUNT_SUPPORT: dict[str, str] = {spec.name: spec.accounts for spec in GOOGLE_SKILL_SPECS}

# DONE Phase 3 — iCloud counterparts live in skills/icloud (ICLOUD_SKILLS).
# Both providers sit side by side in the brain's dispatch table; core/brain.py
# asks "Google or iCloud?" when the user doesn't say. Tasks, Drive and Photos
# have no iCloud counterpart (Apple exposes no third-party protocol for them).
ICLOUD_COUNTERPARTS: dict[str, str] = {
    "gmail_get_unread_count": "icloud_mail_get_unread_count",
    "gmail_read_inbox": "icloud_mail_read_inbox",
    "gmail_search_emails": "icloud_mail_search",
    "gmail_get_email": "icloud_mail_get_email",
    "gmail_send_email": "icloud_mail_send",
    "gmail_mark_read": "icloud_mail_mark_read",
    "calendar_get_events": "icloud_calendar_get_events",
    "calendar_get_todays_events": "icloud_calendar_get_todays_events",
    "calendar_create_event": "icloud_calendar_create_event",
    "calendar_delete_event": "icloud_calendar_delete_event",
    "calendar_find_free_slots": "icloud_calendar_find_free_slots",
    "contacts_search": "icloud_contacts_search",
    "contacts_list": "icloud_contacts_list",
    "contacts_get": "icloud_contacts_get",
}


# ======================================================================
# Dispatch helpers
# ======================================================================
def _coerce(value: Any, schema: dict[str, Any]) -> Any:
    """Coerce an LLM-supplied argument to the schema type (models often send "10" for 10)."""
    kind = schema.get("type")
    try:
        if kind == "integer" and not isinstance(value, bool):
            return int(float(value))
        if kind == "string" and value is not None and not isinstance(value, str):
            return str(value)
    except (TypeError, ValueError):
        pass
    return value


def invoke(spec: GoogleFunctionSpec, arguments: dict[str, Any]) -> dict[str, Any]:
    """
    Run one Google function synchronously and wrap its outcome for the LLM.

    Unknown argument names are dropped, numbers are coerced, empty strings are
    treated as "not given". Returns {"ok", "account", "result", "error"}.
    Must run in a worker thread (it does blocking HTTP).
    """
    accepted = set(inspect.signature(spec.func).parameters)
    kwargs: dict[str, Any] = {}
    for key, value in (arguments or {}).items():
        if key not in accepted or value is None or (isinstance(value, str) and not value.strip()):
            continue
        kwargs[key] = _coerce(value, spec.params.get(key, {}))
    try:
        account = auth.resolve_account(kwargs.get("account"))
    except auth.GoogleAuthError as exc:
        return {"ok": False, "account": kwargs.get("account"), "result": None, "error": str(exc)}

    auth.clear_error()
    result = spec.func(**kwargs)
    error = auth.last_error()
    ok = error is None
    return {"ok": ok, "account": account, "result": result, "error": error}


def _quiet_call(func: Callable[..., Any], *args: Any, **kwargs: Any) -> tuple[Any, str | None]:
    """Call a Google function without ever opening a browser; return (result, error)."""
    with auth.non_interactive():
        result = func(*args, **kwargs)
        return result, auth.last_error()


def _short_time(value: str) -> str:
    """'2026-10-17T15:00:00+05:00' -> '15:00' (all-day dates are returned unchanged)."""
    if "T" not in value:
        return "all day"
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except ValueError:
        return value


# ======================================================================
# The Skill registered with JARVIS
# ======================================================================
class GoogleSkill(Skill):
    """Gmail, Calendar, Drive, Photos, Contacts and Tasks for every configured Google account."""

    name = "google"
    description = "Gmail, Calendar, Drive, Photos, Contacts and Tasks across main/work/uni accounts"
    phase = 2

    def __init__(self, config: Config) -> None:
        """Point the auth module at the JARVIS config and prepare the status cache."""
        super().__init__(config)
        auth.configure(config)
        self._status_text: str | None = None
        self._status_at = 0.0
        self._refresh_task: asyncio.Task | None = None

    # ---------------------------------------------------------- lifecycle
    async def setup(self) -> None:
        """Check (without opening a browser) which accounts are already logged in."""
        if not auth.credentials_file().exists():
            logger.error("Google credentials file missing: {} — Google features will fail",
                         auth.credentials_file())
        for account in auth.get_all_accounts():
            ok = await asyncio.to_thread(auth.is_logged_in, account)
            if ok:
                logger.info("Google account '{}' ({}) ready", account, auth.account_email(account))
            else:
                logger.warning("Google account '{}' not logged in — run: python main.py login google {}",
                               account, account)
        log_action("google", "Google skill ready", accounts=auth.get_all_accounts())

    # -------------------------------------------------------------- tools
    def _accounts_for(self, spec: GoogleFunctionSpec) -> list[str]:
        """Return the account labels a spec supports."""
        if spec.accounts == "all":
            return auth.get_all_accounts()
        allowed = [str(a) for a in (self.config.get(spec.accounts) or [])]
        return [a for a in auth.get_all_accounts() if a in allowed]

    def _make_handler(self, spec: GoogleFunctionSpec) -> Callable[..., Any]:
        """Build the async tool handler for one spec (runs the blocking call in a thread)."""

        async def handler(**arguments: Any) -> dict[str, Any]:
            """Execute the Google function off the event loop and return its wrapped outcome."""
            outcome = await asyncio.to_thread(invoke, spec, arguments)
            if spec.writes and outcome.get("ok"):
                self._status_at = 0.0  # data changed -> refresh the status line next turn
            return outcome

        return handler

    def tools(self) -> list[Tool]:
        """Expose every Google function as an LLM tool with an `account` argument."""
        default = auth.default_account()
        result: list[Tool] = []
        for spec in GOOGLE_SKILL_SPECS:
            accounts = self._accounts_for(spec)
            properties = dict(spec.params)
            properties["account"] = {
                "type": "string",
                "enum": accounts,
                "description": f"Google account to use (default '{default}'). Only set it when the "
                               f"user names an account: {', '.join(accounts)}.",
            }
            result.append(Tool(
                name=spec.name,
                description=spec.description,
                parameters={"type": "object", "properties": properties, "required": list(spec.required)},
                handler=self._make_handler(spec),
                writes=spec.writes,
                account_param="account",
                meta={"accounts": accounts},
            ))
        return result

    # --------------------------------------------------- account detection
    def detect_account(self, text: str) -> str | None:
        """
        Return the account label the user's words point to, e.g. "check my WORK email" -> "work".

        Matches labels, aliases and email addresses as whole words. If words for
        more than one account appear, returns None and lets the model decide.
        """
        lowered = text.lower()
        found: set[str] = set()
        for label in auth.get_all_accounts():
            settings = auth.account_settings(label)
            words = {label.lower(), *(str(a).lower() for a in settings.get("aliases", []) or [])}
            email = str(settings.get("email", "")).lower()
            if email and email in lowered:
                found.add(label)
                continue
            if any(re.search(rf"\b{re.escape(w)}\b", lowered) for w in words if w):
                found.add(label)
        return found.pop() if len(found) == 1 else None

    # ------------------------------------------------------ status context
    def _accounts_line(self) -> str:
        """One line naming every account and the default, plus the local timezone."""
        default = auth.default_account()
        parts = [f"{a} ({auth.account_email(a)}){' [default]' if a == default else ''}"
                 for a in auth.get_all_accounts()]
        offset = datetime.now().astimezone().strftime("%z")
        return f"Google accounts: {', '.join(parts)}. Local timezone UTC{offset[:3]}:{offset[3:]}."

    async def _refresh_status(self) -> str:
        """Fetch unread count, today's events and pending tasks for the status account."""
        account = str(self.config.get("google.context.account") or auth.default_account())
        max_events = int(self.config.get("google.context.max_events", 5))
        max_tasks = int(self.config.get("google.context.max_tasks", 5))

        (unread, unread_err), (events, events_err), (pending, tasks_err) = await asyncio.gather(
            asyncio.to_thread(_quiet_call, gmail.get_unread_count, account=account),
            asyncio.to_thread(_quiet_call, calendar.get_todays_events, account=account),
            asyncio.to_thread(_quiet_call, tasks.get_tasks, account=account),
        )

        pending = [t for t in (pending or []) if not t.get("completed")]
        lines = [self._accounts_line()]
        if unread_err and events_err and tasks_err:
            lines.append(f"{account} account status unavailable: {unread_err}")
        else:
            lines.append(f"{account}: {unread} unread email{'s' if unread != 1 else ''}"
                         if not unread_err else f"{account} email: unavailable")
            if events_err:
                lines.append("Today's events: unavailable")
            elif events:
                shown = "; ".join(f"{_short_time(e['start'])} {e['title']}" for e in events[:max_events])
                more = f" (+{len(events) - max_events} more)" if len(events) > max_events else ""
                lines.append(f"Today's events: {shown}{more}")
            else:
                lines.append("Today's events: none")
            if tasks_err:
                lines.append("Pending tasks: unavailable")
            elif pending:
                shown = "; ".join(t["title"] + (f" (due {t['due']})" if t.get("due") else "")
                                  for t in pending[:max_tasks])
                more = f" (+{len(pending) - max_tasks} more)" if len(pending) > max_tasks else ""
                lines.append(f"Pending tasks ({len(pending)}): {shown}{more}")
            else:
                lines.append("Pending tasks: none")
        text = "\n".join(lines)
        self._status_text, self._status_at = text, time.monotonic()
        return text

    async def prompt_hook(self) -> str | None:
        """
        Status block injected at the start of every prompt (main account by default).

        Cached for google.context.cache_seconds; a refresh runs in the background
        and is shared by concurrent turns, so a slow Google API never blocks a reply
        for longer than tools.prompt_hook_timeout_seconds.
        """
        if not self.config.get("google.context.enabled", True):
            return self._accounts_line()
        ttl = float(self.config.get("google.context.cache_seconds", 120))
        if self._status_text and time.monotonic() - self._status_at < ttl:
            return self._status_text
        if self._refresh_task is None or self._refresh_task.done():
            self._refresh_task = asyncio.create_task(self._refresh_status())
        if self._status_text:  # stale-while-revalidate: answer now, refresh in the background
            return self._status_text
        try:
            return await asyncio.shield(self._refresh_task)
        except Exception as exc:
            logger.warning("Google status refresh failed: {}", exc)
            return self._status_text or self._accounts_line()


__all__ = [
    "GOOGLE_SKILLS",
    "GOOGLE_SKILL_SPECS",
    "GOOGLE_SKILL_DESCRIPTIONS",
    "GOOGLE_ACCOUNT_SUPPORT",
    "ICLOUD_COUNTERPARTS",
    "GoogleFunctionSpec",
    "GoogleSkill",
    "invoke",
]
