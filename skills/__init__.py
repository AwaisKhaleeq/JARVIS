"""
skills — the plugin folder for JARVIS integrations (Phase 2 onwards).

This package does two things:

* `skills/base.py` defines the `Skill` interface (read its docstring for the
  full "how to write a skill" guide).
* `SkillRegistry` (below) auto-discovers every `Skill` subclass in this
  folder, instantiates the ones listed in config.yaml `skills.enabled`, and
  gives the brain/context builder a single object to talk to.

Implemented skill packages: `skills/google/` (Phase 2), `skills/icloud/`
(Phase 3), `skills/spotify/`, `skills/github/`, `skills/slack/`,
`skills/microsoft/` (Phase 4; shared helpers in `skills/_common.py`).
Phase 5-6 stubs (screen_vision.py, automation.py) are disabled until you
implement them and add their names to `skills.enabled`.

Packages are discovered just like modules: `skills/google/__init__.py`
defines the GoogleSkill class.

Tools: skills may expose `Tool`s (see base.py). The registry indexes them by
name so the brain can offer them to the LLM (`tool_schemas()`) and execute
the calls it makes (`call_tool()`), with timeouts and error isolation.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import pkgutil
import re
import time
from typing import Any

from loguru import logger

from core import guard
from core.config import Config
from core.logger import log_action
from skills.base import Skill, Tool

__all__ = ["Skill", "SkillRegistry", "Tool"]


class SkillRegistry:
    """Discovers, loads and fans out calls to enabled skills, isolating their failures."""

    def __init__(self, config: Config) -> None:
        """Create an empty registry; call `load()` then `setup_all()` at startup."""
        self.config = config
        self.available: dict[str, type[Skill]] = {}
        self.skills: list[Skill] = []
        self._tools: dict[str, Tool] = {}
        self._tool_owner: dict[str, Skill] = {}
        self.events = None  # set by main.py: tool activity is shown live on the HUD
        self.last_tool_at: dict[str, float] = {}  # tool -> when it last ran (the HUD's visual feed follows screen tools)
        self.gate = guard.ConfirmationGate(config)  # risky tools wait for the user's yes (core/guard.py)
        self._recently_done: dict[str, float] = {}

    def discover(self) -> dict[str, type[Skill]]:
        """Import every module in this package and collect named Skill subclasses."""
        found: dict[str, type[Skill]] = {}
        for module_info in pkgutil.iter_modules(__path__):
            if module_info.name.startswith("_") or module_info.name == "base":
                continue
            try:
                module = importlib.import_module(f"{__name__}.{module_info.name}")
            except Exception as exc:
                logger.error("Could not import skill module '{}': {}", module_info.name, exc)
                continue
            for _, obj in inspect.getmembers(module, inspect.isclass):
                if issubclass(obj, Skill) and obj is not Skill and obj.name:
                    found[obj.name] = obj
        self.available = found
        return found

    def load(self) -> None:
        """Instantiate the skills listed in `skills.enabled`."""
        self.discover()
        enabled = self.config.get("skills.enabled", []) or []
        for name in enabled:
            cls = self.available.get(name)
            if cls is None:
                logger.warning("Skill '{}' is enabled in config.yaml but was not found", name)
                continue
            try:
                self.skills.append(cls(self.config))
            except Exception as exc:
                logger.error("Skill '{}' failed to initialise: {}", name, exc)
        logger.info(
            "Skills: {} available, {} enabled ({})",
            len(self.available), len(self.skills), ", ".join(s.name for s in self.skills) or "none",
        )

    async def setup_all(self) -> None:
        """Run every enabled skill's async setup(); failing skills are disabled."""
        healthy: list[Skill] = []
        for skill in self.skills:
            try:
                await skill.setup()
                healthy.append(skill)
                log_action("skill", "Skill ready", skill=skill.name)
            except Exception as exc:
                logger.error("Skill '{}' setup failed and was disabled: {}", skill.name, exc)
        self.skills = healthy
        self._index_tools()

    # ------------------------------------------------------------------ tools
    def _index_tools(self) -> None:
        """Collect every enabled skill's tools into a name -> Tool map."""
        self._tools.clear()
        self._tool_owner.clear()
        disabled = {str(n) for n in (self.config.get("tools.disabled") or [])}  # switched off entirely
        for skill in self.skills:
            try:
                for tool in skill.tools():
                    if tool.name in disabled:
                        continue
                    if tool.name in self._tools:
                        logger.warning("Duplicate tool name '{}' (skill '{}'); keeping the first", tool.name, skill.name)
                        continue
                    tool.skill = skill.name
                    self._tools[tool.name] = tool
                    self._tool_owner[tool.name] = skill
            except Exception as exc:
                logger.error("Skill '{}' tools() failed: {}", skill.name, exc)
        if self._tools:
            logger.info("Tools available to the brain: {}", len(self._tools))

    def get_tool(self, name: str) -> Tool | None:
        """Return a tool by name, or None."""
        return self._tools.get(name)

    def tool_skill_names(self) -> set[str]:
        """Names of enabled skills that currently expose at least one tool."""
        return {tool.skill for tool in self._tools.values()}

    def tool_schemas(self) -> list[dict[str, Any]]:
        """Return all tools in the OpenAI/Groq `tools` format (empty list = no tools)."""
        if not self.config.get("tools.enabled", True):
            return []
        return [t.schema() for t in self._tools.values()]

    @staticmethod
    def tool_group(name: str) -> str:
        """A tool's group is its name prefix: gmail_send_email -> gmail, laptop_set_volume -> laptop."""
        return name.split("_", 1)[0]

    def select_tools(self, text: str, extra_groups: set[str] | None = None) -> list[dict[str, Any]]:
        """
        Only the tools this message needs (tools.selection): groups whose keywords appear in
        `text`, plus `extra_groups` (used in the last few minutes, for follow-ups like "and the
        next one") and any group with an action waiting for confirmation. Sending ~2k tokens of
        tools instead of ~10k makes every reply faster and the model picks the right tool more often.
        An empty list means "no tools matched" (the brain then offers an escape hatch).
        """
        schemas = self.tool_schemas()
        selection = self.config.get("tools.selection") or {}
        if not schemas or not selection.get("enabled", True):
            return schemas
        low = (text or "").lower()
        groups = set(extra_groups or ())
        for group, words in (selection.get("groups") or {}).items():
            for word in words or []:
                word = str(word).lower()
                hit = re.search(rf"(?<!\w){re.escape(word)}(?!\w)", low) if word.isascii() else word in low
                if hit:
                    groups.add(str(group))
                    break
        groups |= {self.tool_group(name) for name in self.gate.pending_names()}
        return [s for s in schemas if self.tool_group(s["function"]["name"]) in groups]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """
        Execute a tool the LLM asked for and return its result as a JSON string.

        Never raises: unknown tools, bad arguments, timeouts and exceptions are
        returned to the model as {"ok": false, "error": "..."} so it can explain.
        """
        tool = self._tools.get(name)
        if tool is None:
            return json.dumps({"ok": False, "error": f"Unknown tool '{name}'"})
        arguments = dict(arguments or {})
        turn = guard.CURRENT_TURN.get()

        # Repeat guard: the same call twice in one request is answered from the first result.
        key = guard.call_key(name, arguments)
        if turn is not None and key in turn.calls and self.config.get("tools.repeat_guard", True):
            logger.info("Tool '{}' repeated with the same arguments; reusing the first result", name)
            return json.dumps({"ok": True, "already_done": True, "note": self.config.get("tools.repeat_note"),
                               "previous_result": turn.calls[key][:1500]}, ensure_ascii=False)

        # Done a moment ago? A confirmed action never runs twice (a re-asked call + a second "yes" sent a
        # WhatsApp message twice). The same call within tools.recently_done_seconds is answered, not repeated.
        recent = self._recently_done.get(key)
        # Clicks / key presses are often MEANT to repeat ("try again", a missed click): tools.repeatable_tools.
        repeatable = name in (self.config.get("tools.repeatable_tools") or [])
        if (self.gate.gated(name) and recent and not repeatable
                and time.monotonic() - recent < float(self.config.get("tools.recently_done_seconds", 120))):
            logger.info("Tool '{}' was just done with the same details; not repeating it", name)
            return json.dumps({"ok": True, "done": True, "already_done": True,
                               "note": self.config.get("tools.recently_done_note")}, ensure_ascii=False)

        # Laptop locked (e.g. you're away, talking over Discord): screen tools can't see or touch anything,
        # so say so plainly instead of asking for a yes and then failing (or claiming it worked).
        if name in (self.config.get("automation.needs_unlocked_screen") or []):
            from automation.system import session_locked

            if session_locked():
                logger.info("Tool '{}' skipped: the laptop is locked", name)
                return json.dumps({"ok": False, "done": False, "error": self.config.message("laptop_locked")},
                                  ensure_ascii=False)

        # Real confirmation: the model can't approve its own risky actions.
        has_confirm_flag = "confirmed" in ((tool.schema()["function"].get("parameters") or {}).get("properties") or {})
        if self.gate.gated(name):
            approved = self.gate.approved(name)
            if approved is not None:
                arguments = approved
                if has_confirm_flag:
                    arguments["confirmed"] = True
                log_action("tool", "User confirmed action", tool=name)
            else:
                arguments.pop("confirmed", None)  # a yes the model gave itself doesn't count
                if not has_confirm_flag:
                    self.gate.hold(name, arguments)
                    log_action("tool", "Held for confirmation", tool=name)
                    self._hud(name, "waiting")
                    return json.dumps(guard.not_done(self.config, name, self.gate.ask(name, arguments)),
                                      default=str, ensure_ascii=False)

        # Per-tool limits (tools.timeouts): POWER_tool works through a whole task and needs minutes.
        timeout = float((self.config.get("tools.timeouts") or {}).get(name) or self.config.get("tools.timeout_seconds", 120))
        max_chars = int(self.config.get("tools.result_max_chars", 6000))
        try:
            result = await asyncio.wait_for(tool.handler(**arguments), timeout=timeout)
        except asyncio.TimeoutError:
            logger.error("Tool '{}' timed out after {}s", name, timeout)
            result = {"ok": False, "error": f"Tool timed out after {timeout:.0f} seconds"}
        except TypeError as exc:
            logger.error("Tool '{}' got bad arguments {}: {}", name, arguments, exc)
            result = {"ok": False, "error": f"Bad arguments: {exc}"}
        except Exception as exc:
            logger.exception("Tool '{}' failed: {}", name, exc)
            result = {"ok": False, "error": str(exc)}
        log_action("tool", "Called tool", tool=name, skill=tool.skill, writes=tool.writes,
                   ok=not (isinstance(result, dict) and result.get("ok") is False))
        if self.gate.gated(name) and not guard.needs_confirmation(result) and not (
                isinstance(result, dict) and (result.get("ok") is False or result.get("result") is None)):
            self._recently_done[key] = time.monotonic()  # it really ran: identical repeats are refused for a while
        failed = isinstance(result, dict) and result.get("ok") is False
        self._hud(name, "waiting" if guard.needs_confirmation(result) else "failed" if failed else "ok",
                  str(result.get("error") or "")[:160] if failed else "")
        if guard.needs_confirmation(result):
            if self.gate.gated(name):
                # The tool asked itself (close app, delete file...): wait for the yes. A tool that found the
                # real target only now ("Sarah", not "Sara") holds the corrected details (hold_args), so
                # the next yes approves exactly what was read back; they're not shown to the model.
                inner = result.get("result") if isinstance(result.get("result"), dict) else result
                corrected = inner.pop("hold_args", None) if isinstance(inner, dict) else None
                self.gate.hold(name, {**arguments, **corrected} if isinstance(corrected, dict) else arguments)
            # Unmistakably NOT done: wrapped as {"ok": true, "result": {"needs_confirmation": ...}} the model
            # read it as success and told the user "I've clicked it" when nothing had happened.
            result = guard.not_done(self.config, name, result)
        text = json.dumps(result, default=str, ensure_ascii=False)
        if len(text) > max_chars:
            text = text[:max_chars] + " ...[truncated]"
        if turn is not None and not guard.needs_confirmation(result):
            turn.calls[key] = text
        # Other people's words are marked as data. Write tools too when they return content (a browser
        # click returns the next web page); only a "waiting for your yes" result stays unmarked.
        waiting = isinstance(result, dict) and result.get("status") == "WAITING_FOR_USER_CONFIRMATION"
        if turn is not None and guard.is_untrusted(self.config, name) and not waiting:
            turn.untrusted_seen = True  # e.g. saving a "fact" after reading an email now asks first
        if (guard.is_untrusted(self.config, name) and not waiting
                and (not tool.writes or name.startswith(tuple(self.config.get("tools.untrusted_write_prefixes") or [])))
                and self.config.get("tools.untrusted_boundary", True)):
            text = guard.wrap_untrusted(name, text)
        return text

    def _hud(self, name: str, status: str, detail: str = "") -> None:
        """Tell the HUD a tool ran (name + ok / failed / waiting; never its arguments or data)."""
        self.last_tool_at[name] = time.monotonic()
        if self.events is not None:
            self.events.publish_threadsafe({"type": "tool_activity", "name": name, "status": status,
                                            "detail": detail, "at": time.time()})

    # ------------------------------------------------------- per-turn hooks
    async def prompt_hooks(self, timeout: float) -> dict[str, str]:
        """Run every skill's prompt_hook() concurrently; slow or failing hooks are skipped."""
        if not self.skills:
            return {}

        async def _one(skill: Skill) -> tuple[str, str | None]:
            try:
                return skill.name, await asyncio.wait_for(asyncio.shield(skill.prompt_hook()), timeout=timeout)
            except asyncio.TimeoutError:
                logger.debug("Skill '{}' prompt_hook exceeded {}s; skipped this turn", skill.name, timeout)
            except Exception as exc:
                logger.warning("Skill '{}' prompt_hook failed: {}", skill.name, exc)
            return skill.name, None

        results = await asyncio.gather(*(_one(s) for s in self.skills))
        return {name: text for name, text in results if text}

    def account_hints(self, text: str) -> dict[str, str]:
        """Return {skill_name: account_label} for skills whose accounts the user named."""
        hints: dict[str, str] = {}
        for skill in self.skills:
            try:
                label = skill.detect_account(text)
                if label:
                    hints[skill.name] = label
            except Exception as exc:
                logger.debug("Skill '{}' detect_account failed: {}", skill.name, exc)
        return hints

    async def teardown_all(self) -> None:
        """Run every skill's teardown(), ignoring errors."""
        for skill in self.skills:
            try:
                await skill.teardown()
            except Exception as exc:
                logger.warning("Skill '{}' teardown failed: {}", skill.name, exc)

    async def gather_context(self, text: str, timeout: float = 5.0) -> dict[str, str]:
        """Collect get_context() from all skills concurrently. Returns {skill_name: context}."""
        if not self.skills:
            return {}

        async def _one(skill: Skill) -> tuple[str, str | None]:
            try:
                return skill.name, await asyncio.wait_for(skill.get_context(text), timeout=timeout)
            except Exception as exc:
                logger.warning("Skill '{}' get_context failed: {}", skill.name, exc)
                return skill.name, None

        results = await asyncio.gather(*(_one(s) for s in self.skills))
        return {name: ctx for name, ctx in results if ctx}

    async def try_handle(self, text: str, ctx: dict[str, Any]) -> tuple[str, str] | None:
        """Give each skill a chance to answer directly. Returns (skill_name, reply) or None."""
        for skill in self.skills:
            try:
                if skill.can_handle(text):
                    reply = await skill.handle(text, ctx)
                    if reply:
                        log_action("skill", "Skill handled request", skill=skill.name)
                        return skill.name, reply
            except Exception as exc:
                logger.error("Skill '{}' failed to handle request: {}", skill.name, exc)
        return None

    def info(self) -> dict[str, Any]:
        """Describe available and enabled skills (for /api/skills)."""
        enabled = {s.name for s in self.skills}
        return {
            "enabled": [s.info() for s in self.skills],
            "available": [
                {"name": n, "description": c.description, "phase": c.phase, "enabled": n in enabled}
                for n, c in sorted(self.available.items(), key=lambda kv: (kv[1].phase, kv[0]))
            ],
        }
