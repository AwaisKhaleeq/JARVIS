"""
skills/base.py — the plugin interface every JARVIS skill implements.

A *skill* is a self-contained integration (Gmail, Spotify, screen vision...).
Skills plug into JARVIS in up to three ways, all optional:

1. get_context(text)  -> str | None
   Called for EVERY user message. Return a short block of live context
   (e.g. "Next meeting: 14:00 Design review") and it is injected into the
   prompt under "Live context from connected services". Return None to add
   nothing. Keep it fast — it runs before every reply.

2. can_handle(text) / handle(text, ctx) -> str | None
   For direct commands that should bypass the LLM (e.g. "pause music").
   If can_handle() returns True, handle() runs and its string is returned
   to the user as JARVIS's reply (and stored in memory). Return None from
   handle() to fall through to the normal LLM reply.

3. setup() / teardown()
   Async lifecycle hooks: authenticate, open connections, start watchers.

How to add a new skill
----------------------
1. Create skills/my_skill.py
2. Subclass `Skill`, set a unique `name`, override what you need:

       from skills.base import Skill

       class WeatherSkill(Skill):
           name = "weather"
           description = "Current weather for the user's city"
           phase = 4

           async def get_context(self, text):
               if "weather" not in text.lower():
                   return None
               return "Weather: 18°C, light rain"

3. Add "weather" to `skills.enabled` in config.yaml.
4. Put any API keys in .env and any settings under `skills.weather:` in
   config.yaml; read them with `self.settings` / `self.config.secret(...)`.

That is all — the registry in skills/__init__.py discovers the class
automatically. A skill that raises an exception is logged and skipped;
it can never crash JARVIS.

Phase 2 additions (all optional)
--------------------------------
4. tools() -> list[Tool]
   Functions the LLM may decide to call (Groq function calling). Each Tool
   has a name, a description telling the model WHEN to use it, a JSON-schema
   for its arguments and an async handler returning any JSON-serialisable
   result. core/brain.py runs the call and feeds the result back to the
   model, so the final answer is grounded in real data.

5. prompt_hook() -> str | None
   A short "current status" line injected at the start of EVERY prompt
   (e.g. "3 unread emails, 2 events today"). Must be fast — cache it.

6. detect_account(text) -> str | None
   If the user's words name one of this skill's accounts ("my work email"),
   return its label. The brain passes it to this skill's tools whenever the
   model leaves the `account` argument out.

Phase 4 additions (all optional)
--------------------------------
7. prompt_guide() -> str | None
   One static line appended to the system prompt describing what this
   skill's tools do (e.g. "Spotify tools control music playback..."), so the
   model knows when to reach for them.

8. status_row() -> (label, ok, detail) | None
   One row for the startup status table printed by main.py, e.g.
   ("GitHub", True, "connected (octocat)"). Computed during setup().
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from core.config import Config


@dataclass
class Tool:
    """One function a skill exposes to the LLM."""

    #: Unique name the model calls, e.g. "gmail_read_inbox" (letters, digits, underscores).
    name: str
    #: What it does and WHEN the model should call it.
    description: str
    #: JSON-schema object describing the arguments.
    parameters: dict[str, Any]
    #: async def handler(**arguments) -> JSON-serialisable result
    handler: Callable[..., Awaitable[Any]]
    #: Name of the owning skill (filled in by the registry).
    skill: str = ""
    #: True if the tool changes data (send/create/delete) — used for logging and cache invalidation.
    writes: bool = False
    #: Name of the argument that selects an account, if the tool supports accounts.
    account_param: str | None = None
    #: Free-form extras (e.g. which accounts are supported).
    meta: dict[str, Any] = field(default_factory=dict)

    def schema(self) -> dict[str, Any]:
        """Return the OpenAI/Groq `tools` entry for this tool."""
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


class Skill:
    """Base class for all JARVIS skills. Override only what you need."""

    #: Unique identifier, used in config.yaml `skills.enabled`.
    name: str = ""
    #: One-line human description, shown at /api/skills.
    description: str = ""
    #: Roadmap phase this skill belongs to (informational).
    phase: int = 0

    def __init__(self, config: Config) -> None:
        """Store the global config. Do not do slow work here — use setup()."""
        self.config = config

    @property
    def settings(self) -> dict[str, Any]:
        """This skill's own settings block from config.yaml (`skills.<name>:`)."""
        value = self.config.get(f"skills.{self.name}", {})
        return value if isinstance(value, dict) else {}

    async def setup(self) -> None:
        """Async initialisation (auth, connections). Called once at startup."""
        return None

    async def teardown(self) -> None:
        """Async cleanup. Called once at shutdown."""
        return None

    async def get_context(self, text: str) -> str | None:
        """Return live context relevant to `text` for the prompt, or None."""
        return None

    def can_handle(self, text: str) -> bool:
        """Return True if this skill wants to answer `text` directly, bypassing the LLM."""
        return False

    async def handle(self, text: str, ctx: dict[str, Any]) -> str | None:
        """Answer `text` directly. `ctx` contains {"source": ...}. Return None to defer to the LLM."""
        return None

    def tools(self) -> list[Tool]:
        """Return the functions this skill lets the LLM call (empty = none)."""
        return []

    async def prompt_hook(self) -> str | None:
        """Return a short status line for the start of every prompt, or None. Keep it fast/cached."""
        return None

    def detect_account(self, text: str) -> str | None:
        """Return the account label the user's text refers to for this skill, or None."""
        return None

    def prompt_guide(self) -> str | None:
        """Return a one-line description of this skill's tools for the system prompt, or None."""
        return None

    def status_row(self) -> tuple[str, bool, str] | None:
        """Return (label, ok, detail) for the startup status table, or None to skip."""
        return None

    def info(self) -> dict[str, Any]:
        """Return a JSON-serialisable description of the skill."""
        return {
            "name": self.name,
            "description": self.description,
            "phase": self.phase,
            "tools": [t.name for t in self.tools()],
        }
