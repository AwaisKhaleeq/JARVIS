"""
core/context.py — builds the full prompt sent to the LLM for each message.

For every user message the ContextBuilder assembles, in order:

  0. Status hooks    — (Phase 2) run at the START of every prompt: each skill's
                       prompt_hook(), e.g. the Google skill's "N unread emails,
                       today's events, pending tasks" for the main account.
                       Cached by the skill and time-boxed by
                       tools.prompt_hook_timeout_seconds so it stays lightweight.
                       (Phase 3) the iCloud skill's hook adds iCloud unread
                       count + today's iCloud events right after the Google
                       block (refreshed every icloud.context_refresh_minutes,
                       in the background, so it never blocks a reply).
                       (Phase 4) Spotify adds the currently playing track
                       (only while something plays) and GitHub adds the
                       unread-notification count (only if > 0), each
                       refreshed every <skill>.context_refresh_minutes (2).
  0b. Screen context  — (Phase 5) "[Screen] ... / [Visible text] ..." from the
                       local vision pipeline, when vision.enabled and
                       vision.inject_into_prompt are true (never blocks).
  1. System prompt   — the JARVIS persona from config.yaml (`persona.system_prompt`),
                       plus `persona.tool_guidance` when skills expose tools
  2. Memory block    — known facts about the user (ChromaDB "knowledge") and the
                       top relevant past messages (ChromaDB "conversations")
  3. Live context    — whatever enabled skills return from get_context()
                       (calendar, screen contents, ... from Phase 2+)
  4. Short-term      — the last N messages verbatim (sliding window)
  5. The new message

It returns both the message list for the API and a `debug` dict describing
exactly which memories/context were used — the web UI shows this in its
collapsible debug panel.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from loguru import logger

from core.config import Config
from core.memory import Memory, MemoryItem
from skills import SkillRegistry


class _SafeDict(dict):
    """dict for str.format_map that leaves unknown {placeholders} untouched."""

    def __missing__(self, key: str) -> str:
        """Return the placeholder unchanged instead of raising KeyError."""
        return "{" + key + "}"


@dataclass
class BuiltContext:
    """The result of building a prompt: API messages + debug info."""

    messages: list[dict[str, str]]
    debug: dict[str, Any] = field(default_factory=dict)


class ContextBuilder:
    """Combines persona, memory, skill context and history into chat messages."""

    def __init__(self, config: Config, memory: Memory, skills: SkillRegistry) -> None:
        """Keep references to the config, memory store and skill registry."""
        self.config = config
        self.memory = memory
        self.skills = skills

    # ---------------------------------------------------------- persona
    def system_prompt(self) -> str:
        """Render the persona system prompt with name, user name and current time."""
        template = str(self.config.get("persona.system_prompt", ""))
        user_name = str(self.config.get("jarvis.user_name", ""))
        values = _SafeDict(
            name=self.config.get("jarvis.name", ""),
            user_name=user_name,
            user_name_lower=user_name.lower(),
            now=datetime.now().strftime("%A %d %B %Y, %H:%M"),
        )
        prompt = template.format_map(values).strip()
        guidance = str(self.config.get("persona.tool_guidance") or "").strip()
        if guidance and self.skills.tool_schemas():
            prompt += "\n\n" + guidance
        # Phase 4: each skill may describe its tools in one line (Skill.prompt_guide()).
        guides = []
        for skill in self.skills.skills:
            try:
                line = skill.prompt_guide()
            except Exception as exc:
                logger.debug("prompt_guide() of '{}' failed: {}", skill.name, exc)
                line = None
            if line:
                guides.append(f"- {line}")
        if guides:
            prompt += "\n" + "\n".join(guides)
        return prompt

    # ------------------------------------------------- start-of-turn hooks
    async def start_of_turn_hooks(self) -> dict[str, str]:
        """
        Run every enabled skill's prompt_hook() at the start of a prompt.

        Phase 2: the Google skill returns the main account's unread email count,
        today's events and pending tasks (cached, never opens a browser).
        Phase 3: the iCloud skill returns iCloud unread count + today's iCloud
        events (cached for icloud.context_refresh_minutes).
        Blocks appear in skills.enabled order (Google first, then iCloud).
        Returns {skill_name: status_text}; slow or failing hooks are skipped.
        """
        try:
            timeout = float(self.config.get("tools.prompt_hook_timeout_seconds", 4))
            return await self.skills.prompt_hooks(timeout)
        except Exception as exc:
            logger.error("Start-of-turn hooks failed: {}", exc)
            return {}

    # ------------------------------------------------- Phase 5: screen
    async def screen_context(self) -> str:
        """
        Short screen-context block from vision.context (Phase 5), or "".

        Only when vision.enabled and vision.inject_into_prompt are both true —
        otherwise the vision package is never imported. Uses the non-blocking
        mode: the cached OCR/description is returned instantly and a refresh,
        if needed, happens in the background, so a prompt never waits for OCR.
        """
        if not (self.config.get("vision.enabled", False) and self.config.get("vision.inject_into_prompt", False)):
            return ""
        try:
            from vision.context import get_screen_context

            return await asyncio.to_thread(get_screen_context, False, False)
        except Exception as exc:
            logger.debug("Screen context unavailable: {}", exc)
            return ""

    # ---------------------------------------------------- integration stubs
    async def integration_context(self, text: str) -> dict[str, str]:
        """
        Collect live context from enabled skills.

        All Phase 2-6 integrations feed the prompt through here via
        Skill.get_context(). Examples of what will appear once implemented:
          DONE Phase 2: Google status comes from start_of_turn_hooks(); live
                        Gmail/Calendar/Drive/... data is fetched on demand via tools
          TODO Phase 3: iCloud reminders due today
          TODO Phase 4: currently playing Spotify track, open GitHub issues
          TODO Phase 5: description + OCR text of the current screen
          TODO Phase 6: recently modified indexed files
        """
        try:
            return await self.skills.gather_context(text)
        except Exception as exc:
            logger.error("Gathering skill context failed: {}", exc)
            return {}

    # ------------------------------------------------------------- format
    @staticmethod
    def _format_memory(item: MemoryItem) -> str:
        """Render one retrieved memory as a single bullet line."""
        meta = item.metadata or {}
        when = str(meta.get("timestamp", ""))[:16].replace("T", " ")
        who = meta.get("speaker", "")
        prefix = f"[{when}{' ' + who if who else ''}] " if when or who else ""
        return f"- {prefix}{item.content}"

    # -------------------------------------------------------------- build
    async def build(self, text: str, notes: list[str] | None = None) -> BuiltContext:
        """
        Build the message list for `text`.

        `notes` are extra system notes for this turn only (e.g. "a fact was
        just saved"). Never raises: if memory or skills fail, the prompt is
        built with whatever is available.
        """
        notes = notes or []
        # Status hooks start first and run concurrently with memory recall.
        hooks_task = asyncio.create_task(self.start_of_turn_hooks())
        try:
            recalled = await self.memory.arecall(text)
        except Exception as exc:
            logger.error("Memory recall failed: {}", exc)
            recalled = {"conversations": [], "knowledge": []}
        integrations = await self.integration_context(text)
        status = await hooks_task
        screen = await self.screen_context()
        history = self.memory.short_term()

        # Email subjects, invites, notifications and screen text are other people's words: mark them as data.
        from core.guard import wrap_untrusted

        blocks: list[str] = []
        if status:
            blocks.append(str(self.config.get("persona.status_header")) + "\n" +
                          wrap_untrusted("status", "\n".join(status.values())))
        if screen:
            blocks.append(str(self.config.message("vision_header")) + "\n" + wrap_untrusted("screen", screen))
        if recalled["knowledge"]:
            blocks.append(str(self.config.get("persona.knowledge_header")) + "\n" +
                          "\n".join(f"- {k.content}" for k in recalled["knowledge"]))
        if recalled["conversations"]:
            blocks.append(str(self.config.get("persona.memory_header")) + "\n" +
                          "\n".join(self._format_memory(m) for m in recalled["conversations"]))
        if integrations:
            blocks.append(str(self.config.get("persona.integrations_header")) + "\n" +
                          "\n".join(f"[{name}] {ctx}" for name, ctx in integrations.items()))
        blocks.extend(notes)

        messages: list[dict[str, str]] = [{"role": "system", "content": self.system_prompt()}]
        if blocks:
            messages.append({"role": "system", "content": "\n\n".join(blocks)})
        messages.extend(m.to_openai() for m in history)
        # The clock right next to your message: the AI otherwise repeated times from old answers in
        # the history ("12:44 AM") instead of the one in the instructions at the top.
        # It rides along with your message in the prompt only (memory keeps your words unchanged).
        clock = str(self.config.get("persona.clock_note") or "")
        stamp = clock.format(now=datetime.now().strftime("%A %d %B %Y, %H:%M")) if clock else ""
        messages.append({"role": "user", "content": f"{text}\n\n[{stamp}]" if stamp else text})

        debug = {
            "knowledge": [k.to_dict() for k in recalled["knowledge"]],
            "conversations": [m.to_dict() for m in recalled["conversations"]],
            "integrations": integrations,
            "status": status,
            "screen": screen,
            "notes": notes,
            "short_term_count": len(history),
            "message_count": len(messages),
        }
        return BuiltContext(messages=messages, debug=debug)
