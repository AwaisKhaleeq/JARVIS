"""
cloud/brain.py — the cloud's Groq brain.

Thin wrapper around the SAME core/brain.py the laptop uses (so persona, tool
calling, account hints and "Google or iCloud?" disambiguation behave
identically), with three differences:

  * CloudMemory: no ChromaDB (too heavy for a free container). Only the
    short-term window is kept, in the cloud state folder; long-term memory
    lives on the laptop.
  * Only cloud-safe tools (cloud/skills/cloud_skills.py) are offered.
  * A short system note tells the model the laptop may be offline, so it
    never pretends to open apps or look at the screen.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from core.brain import Brain
from core.config import Config
from core.context import ContextBuilder
from core.events import EventBus
from core.memory import Memory


class CloudMemory(Memory):
    """Short-term memory only — skips ChromaDB entirely."""

    def _init_chroma(self) -> None:
        """
        Do not load ChromaDB in the cloud (long-term memory stays on the laptop), and keep the
        short-term window in its OWN file: run on the laptop (tests, `python main.py test cloud`)
        it used to share memory/short_term.json with the real JARVIS and overwrote its recent history.
        """
        self._short_term_file = self.memory_dir / str(self.config.get("cloud.short_term_file") or "cloud_short_term.json")
        self._client = self._conversations = self._knowledge = None
        logger.info("Cloud memory: short-term window only (long-term memory lives on the laptop)")


class CloudBrain:
    """Groq brain for messages the cloud answers itself."""

    def __init__(self, config: Config, registry: Any, events: EventBus | None = None) -> None:
        """Build memory, context builder and the shared Brain around the cloud skill registry."""
        self.config = config
        note = str(config.get("cloud.brain_note") or "").strip()
        if note:  # appended to the system prompt's tool guidance (not to user messages)
            config.set("persona.tool_guidance", f"{config.get('persona.tool_guidance') or ''}\n{note}".strip())
        self.events = events or EventBus()
        self.memory = CloudMemory(config)
        self.context = ContextBuilder(config, self.memory, registry)
        self.brain = Brain(config, self.memory, self.context, registry, self.events)
        self.registry = registry

    @property
    def connected(self) -> bool:
        """True if the brain provider API key is configured."""
        return self.brain.client is not None

    async def respond(self, text: str, source: str = "discord") -> str:
        """Answer one message with the cloud tools (never raises)."""
        try:
            return await self.brain.respond(text, source=source)
        except Exception as exc:
            logger.exception("Cloud brain failed: {}", exc)
            return self.config.message("error_reply")
