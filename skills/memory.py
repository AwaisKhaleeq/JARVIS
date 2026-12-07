"""
skills/memory.py — the permanent knowledge base as tools: remember, forget, list.

Facts live in ChromaDB's "knowledge" collection (core/memory.py) forever and are put in
every prompt (all of them while there are few, else the most relevant), so JARVIS
recalls them without being asked: spellings of names, the gym schedule, preferences,
which playlist is "the main one"...

Typed messages starting with "remember that ..." were already saved by the brain, but
voice (Gemini Live) never goes through that path, so spoken "remember ..." and spelling
corrections were lost. These tools work from every path: voice, Discord and the web UI.
main.py binds the Memory instance with bind().
"""

from __future__ import annotations

from typing import Any, Callable

from core.config import Config
from skills._common import ConfigHolder, ErrorState, FunctionSpec, build_tools, p, safe_api
from skills.base import Skill, Tool

CFG = ConfigHolder("memory")
ERRORS = ErrorState()
SERVICE = "Memory"
_STATE: dict[str, Any] = {"memory": None}


def bind(memory: Any) -> None:
    """Give the tools the running Memory (called once by main.py)."""
    _STATE["memory"] = memory


def _memory() -> Any | None:
    """The bound Memory, or None (reason recorded)."""
    memory = _STATE["memory"]
    if memory is None or not getattr(memory, "long_term_available", False):
        ERRORS.record(CFG.config.message("memory_unavailable"))
        return None
    return memory


@safe_api(SERVICE, ERRORS, lambda exc: None, default=lambda: None)
def remember(fact: str, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Save a fact about the user permanently.

    Parameters:
        fact: one self-contained sentence, e.g. "Muneeb Qureshi's name is spelled M-U-N-E-E-B".

    Saved at once when it comes from what you said. If other people's text (an email, a chat, a web
    page, the screen) was read in the same request, it asks first: such text could try to plant
    "facts" that would then be in every prompt.
    """
    from core.guard import CURRENT_TURN
    from automation import needs_confirmation

    fact = str(fact or "").strip()
    if not fact:
        ERRORS.record(CFG.config.message("memory_need_fact"))
        return None
    turn = CURRENT_TURN.get()
    if not confirmed and turn is not None and turn.untrusted_seen:
        return needs_confirmation(CFG.config.message("memory_confirm").format(fact=fact), fact=fact)
    memory = _memory()
    if memory is None:
        return None
    fact_id = memory.add_knowledge(fact, source="assistant")
    if fact_id is None:
        ERRORS.record(CFG.config.message("memory_save_failed"))
        return None
    return {"saved": fact, "id": fact_id}


@safe_api(SERVICE, ERRORS, lambda exc: None, default=lambda: None)
def forget(what: str) -> dict[str, Any] | None:
    """
    Delete the stored fact that best matches `what`.

    Parameters:
        what: words from the fact to forget, e.g. "gym schedule".
    """
    memory = _memory()
    if memory is None:
        return None
    item = memory.forget_knowledge(str(what or ""))
    if item is None:
        ERRORS.record(CFG.config.message("memory_not_found").format(what=what))
        return None
    return {"forgot": item.content}


@safe_api(SERVICE, ERRORS, lambda exc: None, default=list)
def list_facts() -> list[str]:
    """Every fact JARVIS has saved about the user (oldest first)."""
    memory = _memory()
    if memory is None:
        return []
    facts = memory.list_knowledge(int(CFG.get("list_limit", 200)))
    return [f.content for f in sorted(facts, key=lambda f: str((f.metadata or {}).get("timestamp", "")))]


SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("memory_remember", remember,
                 "Save a fact about the user PERMANENTLY. Call it when they say remember / note / don't forget, "
                 "AND whenever they correct you on something that will come up again: how a name is spelled, "
                 "which contact or playlist they mean, a preference, a schedule, a habit. One self-contained "
                 "sentence with the full names (e.g. \"Muneeb Qureshi is spelled M-U-N-E-E-B, not Munib\"). "
                 "An updated version of an existing fact replaces it.",
                 {"fact": p("string", "The fact, as one self-contained sentence"),
                  "confirmed": p("boolean", "Leave false; set only by the confirmation step")}, ("fact",), writes=True),
    FunctionSpec("memory_forget", forget,
                 "Delete a saved fact when the user says to forget it or that it's no longer true.",
                 {"what": p("string", "Words from the fact to forget")}, ("what",), writes=True),
    FunctionSpec("memory_list", list_facts, "List everything saved about the user ('what do you remember about me?')."),
]
#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}


class MemorySkill(Skill):
    """Permanent facts about the user (ChromaDB knowledge collection)."""

    name = "memory"
    description = "Permanent knowledge base: remember / forget / list facts about the user"
    phase = 6

    def __init__(self, config: Config) -> None:
        """Configure the module (the Memory itself is bound by main.py)."""
        super().__init__(config)
        CFG.configure(config)

    def tools(self) -> list[Tool]:
        """remember / forget / list."""
        return build_tools(SKILL_SPECS, ERRORS, "memory")

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt."""
        return ("Memory tools (memory_remember / memory_forget / memory_list): save facts permanently, including "
                "every correction the user makes (spellings, which contact/playlist they mean, preferences).")


__all__ = ["SKILLS", "SKILL_SPECS", "MemorySkill", "bind", "remember", "forget", "list_facts"]
