"""
skills/microsoft — PHASE 4 (OPTIONAL): Outlook mail and calendar via Microsoft Graph.

  microsoft.py  mail:     get_unread_count, read_inbox, search_emails, get_email,
                          send_email, move_email
                calendar: get_events, get_todays_events, create_event, delete_event

Registration (same pattern as Phase 2/3):
  * SKILLS          {tool_name: function}
  * SKILL_SPECS     descriptions + argument schemas shown to the LLM
  * MicrosoftSkill  the Skill (name "microsoft"). OPTIONAL: with no credentials
                    it exposes no tools and shows "not configured (optional)".
                    Detects "Outlook"/"Microsoft"/"Hotmail" so the brain's
                    "Google, iCloud or Outlook?" disambiguation works.

First login: python main.py login microsoft (device code — no browser popup).

TODO (future expansion):
  * confidential-client flow using MICROSOFT_CLIENT_SECRET (app-only access to a
    work tenant, e.g. for a background mail watcher)
  * OneDrive files, Microsoft To Do tasks, Teams chats (more Graph scopes)
  * free/busy via /me/calendar/getSchedule
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills._common import call_capturing_error, FunctionSpec, build_tools, p
from skills.base import Skill, Tool
from skills.microsoft import microsoft

_ID = p("string", "Email id from outlook_read_inbox / outlook_search_emails")

SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("outlook_get_unread_count", microsoft.get_unread_count,
                 "Number of unread emails in the Outlook (Microsoft 365) inbox."),
    FunctionSpec("outlook_read_inbox", microsoft.read_inbox, "Latest Outlook inbox emails.",
                 {"max_results": p("integer", "How many (default 10)")}),
    FunctionSpec("outlook_search_emails", microsoft.search_emails, "Search Outlook mail by keyword.",
                 {"query": p("string", "Keyword(s)"), "max_results": p("integer", "How many (default 10)")},
                 ("query",)),
    FunctionSpec("outlook_get_email", microsoft.get_email, "Full body of one Outlook email.",
                 {"email_id": _ID}, ("email_id",)),
    FunctionSpec("outlook_send_email", microsoft.send_email,
                 "Send an email from Outlook. ONLY call after reading the recipient, subject and body back "
                 "to the user and getting an explicit 'yes'.",
                 {"to": p("string", "Recipient address(es), comma-separated"),
                  "subject": p("string", "Subject"), "body": p("string", "Plain-text body")},
                 ("to", "subject", "body"), writes=True),
    FunctionSpec("outlook_move_email", microsoft.move_email,
                 "Move an Outlook email to a folder (name, or archive / trash / junk).",
                 {"email_id": _ID, "folder_name": p("string", "Destination folder")},
                 ("email_id", "folder_name"), writes=True),
    FunctionSpec("outlook_get_events", microsoft.get_events, "Upcoming Outlook calendar events.",
                 {"days_ahead": p("integer", "Days ahead (default 7)")}),
    FunctionSpec("outlook_get_todays_events", microsoft.get_todays_events, "Today's Outlook calendar events."),
    FunctionSpec("outlook_create_event", microsoft.create_event,
                 "Create an Outlook calendar event (local ISO 8601 times; a date alone = all-day; "
                 "assume 1 hour if no end is given).",
                 {"title": p("string", "Title"), "start_datetime": p("string", "Start, ISO 8601 local"),
                  "end_datetime": p("string", "End, ISO 8601 local"), "description": p("string", "Optional notes")},
                 ("title", "start_datetime", "end_datetime"), writes=True),
    FunctionSpec("outlook_delete_event", microsoft.delete_event,
                 "Delete an Outlook calendar event. ONLY call after reading the event back to the user and "
                 "getting an explicit 'yes'.",
                 {"event_id": p("string", "Event id from outlook_get_events")}, ("event_id",), writes=True),
]

#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}
#: {tool_name: description}
SKILL_DESCRIPTIONS: dict[str, str] = {s.name: s.description for s in SKILL_SPECS}

PROMPT_GUIDE = ("Outlook tools (outlook_*): Microsoft 365 / Outlook mail (unread, inbox, search, read, send, "
                "move) and Outlook calendar (events, create, delete).")


class MicrosoftSkill(Skill):
    """Outlook mail + calendar through Microsoft Graph. Optional."""

    name = "microsoft"
    description = "Outlook mail and calendar via Microsoft Graph (optional)"
    phase = 4

    def __init__(self, config: Config) -> None:
        """Configure the microsoft module."""
        super().__init__(config)
        microsoft.CFG.configure(config)
        self._status: tuple[str, bool, str] = ("Microsoft", False, "not checked")

    async def setup(self) -> None:
        """Check the cached login; stays quietly disabled when not configured."""
        if not microsoft.is_configured():
            self._status = ("Microsoft", False, "not configured (optional)")
            logger.info(microsoft.msg("microsoft_not_configured"))
            return
        me, reason = await asyncio.to_thread(call_capturing_error, microsoft.get_me, microsoft.ERRORS)
        if me:
            self._status = ("Microsoft", True, f"connected ({me['display_name']}, {me['email']})")
            log_action("microsoft", "Microsoft connected", email=me["email"])
        else:
            reason = reason or "unknown error"
            self._status = ("Microsoft", False, f"{reason} (optional)")
            logger.warning("Microsoft unavailable: {}", reason)

    def tools(self) -> list[Tool]:
        """All Outlook tools — none without credentials."""
        if not microsoft.is_configured():
            return []
        return build_tools(SKILL_SPECS, microsoft.ERRORS, "microsoft")

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        return PROMPT_GUIDE if microsoft.is_configured() else None

    def detect_account(self, text: str) -> str | None:
        """Return "microsoft" when the user names Outlook/Microsoft/Hotmail (microsoft.aliases)."""
        lowered = text.lower()
        for alias in self.config.get("microsoft.aliases") or []:
            if re.search(rf"(?<![\w.]){re.escape(str(alias).lower())}(?![\w])", lowered):
                return "microsoft"
        return None

    def status_row(self) -> tuple[str, bool, str]:
        """Startup table row."""
        return self._status


__all__ = ["SKILLS", "SKILL_SPECS", "SKILL_DESCRIPTIONS", "MicrosoftSkill"]
