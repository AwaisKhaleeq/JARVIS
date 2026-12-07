"""
skills/slack — PHASE 4 (OPTIONAL): Slack channels, messages, DMs, search and files.

  slack.py  list_channels, get_messages, send_message, send_dm, search_messages,
            upload_file, get_user_info, list_dms, get_unread_count

Registration (same pattern as Phase 2/3):
  * SKILLS       {tool_name: function}
  * SKILL_SPECS  descriptions + argument schemas shown to the LLM
  * SlackSkill   the Skill (name "slack"). OPTIONAL: with no tokens it exposes no
                 tools and shows "not configured (optional)" in the startup table.

Note: this package is named `slack`; the SDK is imported as `slack_sdk`, so
there is no clash.

TODO (future expansion):
  * reply in threads, add reactions
  * Slack events (Socket Mode) so JARVIS can be @mentioned in Slack like on Discord
  * daily digest of unread channels via the Phase 6 scheduler
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills._common import call_capturing_error, FunctionSpec, build_tools, p
from skills.base import Skill, Tool
from skills.slack import slack

_CHANNEL = p("string", "Channel name like 'dev' or '#dev' (default: the configured default channel)")

SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("slack_list_channels", slack.list_channels, "Slack channels the user is in.",
                 {"max_results": p("integer", "How many (default 20)")}),
    FunctionSpec("slack_get_messages", slack.get_messages,
                 "Recent messages in a Slack channel ('any messages in #dev?').",
                 {"channel_name": _CHANNEL, "max_results": p("integer", "How many (default 10)")},
                 ("channel_name",)),
    FunctionSpec("slack_send_message", slack.send_message,
                 "Post a message to a Slack channel. ONLY call after reading the channel and text back to "
                 "the user and getting an explicit 'yes'.",
                 {"channel_name": _CHANNEL, "text": p("string", "Message text")},
                 ("channel_name", "text"), writes=True),
    FunctionSpec("slack_send_dm", slack.send_dm,
                 "Send a Slack direct message to a person. ONLY call after reading the recipient and text "
                 "back to the user and getting an explicit 'yes'.",
                 {"username_or_email": p("string", "Person's name, @handle or email"),
                  "text": p("string", "Message text")},
                 ("username_or_email", "text"), writes=True),
    FunctionSpec("slack_search_messages", slack.search_messages, "Search Slack messages across the workspace.",
                 {"query": p("string", "Search text (Slack syntax like in:#dev from:@ali allowed)"),
                  "max_results": p("integer", "How many (default 10)")}, ("query",)),
    FunctionSpec("slack_upload_file", slack.upload_file,
                 "Upload a file from this laptop to a Slack channel (confirm with the user first).",
                 {"channel_name": _CHANNEL, "file_path": p("string", "Full local path"),
                  "title": p("string", "Optional title")},
                 ("channel_name", "file_path"), writes=True),
    FunctionSpec("slack_get_user_info", slack.get_user_info, "Look up a Slack user by name or email.",
                 {"username": p("string", "Name, @handle or email")}, ("username",)),
    FunctionSpec("slack_list_dms", slack.list_dms, "Recent Slack direct-message conversations.",
                 {"max_results": p("integer", "How many (default 10)")}),
    FunctionSpec("slack_get_unread_count", slack.get_unread_count, "Number of unread Slack messages."),
]

#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}
#: {tool_name: description}
SKILL_DESCRIPTIONS: dict[str, str] = {s.name: s.description for s in SKILL_SPECS}

PROMPT_GUIDE = ("Slack tools (slack_*): read channel messages and DMs, search, send messages/DMs, "
                "upload files, unread count.")


class SlackSkill(Skill):
    """Slack via bot and/or user token. Optional."""

    name = "slack"
    description = "Slack channels, messages, DMs, search and files (optional)"
    phase = 4

    def __init__(self, config: Config) -> None:
        """Configure the slack module."""
        super().__init__(config)
        slack.CFG.configure(config)
        self._status: tuple[str, bool, str] = ("Slack", False, "not checked")

    async def setup(self) -> None:
        """Verify the token(s); stays quietly disabled when not configured."""
        if not slack.is_configured():
            self._status = ("Slack", False, "not configured (optional)")
            logger.info(slack.msg("slack_not_configured"))
            return
        who, reason = await asyncio.to_thread(call_capturing_error, slack.whoami, slack.ERRORS)
        if who:
            tokens = " + ".join(n for n, t in (("bot", slack.bot_token()), ("user", slack.user_token())) if t)
            self._status = ("Slack", True, f"connected ({who['team']}, {tokens} token)")
            log_action("slack", "Slack connected", team=who["team"])
        else:
            reason = reason or "unknown error"
            self._status = ("Slack", False, f"{reason} (optional)")
            logger.warning("Slack unavailable: {}", reason)

    def tools(self) -> list[Tool]:
        """All Slack tools — none without tokens."""
        if not slack.is_configured():
            return []
        return build_tools(SKILL_SPECS, slack.ERRORS, "slack")

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        return PROMPT_GUIDE if slack.is_configured() else None

    def status_row(self) -> tuple[str, bool, str]:
        """Startup table row."""
        return self._status


__all__ = ["SKILLS", "SKILL_SPECS", "SKILL_DESCRIPTIONS", "SlackSkill"]
