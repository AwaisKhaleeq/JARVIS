"""
skills/situation.py — what the user is doing right now, added silently to every prompt.

One short status line per turn (the date and time are already in the prompt):

    Open apps: Chrome, Spotify, VS Code, WhatsApp. Working on: J.A.R.V.I.S (VS Code), 4 min ago.

* Open apps — programs with a visible window (automation.apps.list_running_apps), by their
  friendly name, without background helpers (automation.hidden_processes).
* Working on — the project in the newest code editor window title ("main.py - J.A.R.V.I.S -
  Visual Studio Code"). The last one seen is saved (memory/situation.json), so "the project
  I was working on" survives restarts.

Window titles can hold other people's words, so the line goes into the prompt's status block,
which is marked as data. Cached for situation.refresh_seconds; never blocks a reply.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import Any

from loguru import logger

from core.config import Config
from skills._common import ConfigHolder
from skills.base import Skill

CFG = ConfigHolder("situation")
_cache: dict[str, Any] = {"at": 0.0, "line": None}


def _friendly(process: str) -> str:
    """'Code.exe' -> 'VS Code' (situation.app_names), else the name without .exe."""
    names = {str(k).lower(): str(v) for k, v in (CFG.get("app_names") or {}).items()}
    return names.get(process.lower(), re.sub(r"\.exe$", "", process, flags=re.IGNORECASE))


def _state_file() -> Any:
    """memory/situation.json (the last project seen)."""
    return CFG.config.path("paths.memory_dir") / "situation.json"


def _load_last() -> dict[str, Any]:
    try:
        return json.loads(_state_file().read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_last(state: dict[str, Any]) -> None:
    try:
        _state_file().write_text(json.dumps(state), encoding="utf-8")
    except Exception as exc:
        logger.debug("Couldn't save situation state: {}", exc)


def _project(apps: list[dict[str, Any]]) -> tuple[str, str] | None:
    """(project, editor) from a code editor's window title, or None."""
    editors = {str(k).lower(): str(v) for k, v in (CFG.get("editors") or {}).items()}
    for app in apps:
        editor = editors.get(app["name"].lower())
        if not editor:
            continue
        parts = [s.strip(" ●•*") for s in re.split(r"\s+[-—–]\s+", app.get("title") or "") if s.strip(" ●•*")]
        # "file - project - Editor" or "project - Editor"; drop the editor's own name.
        parts = [s for s in parts if editor.lower() not in s.lower() and "visual studio" not in s.lower()]
        if parts:
            return parts[-1][:60], editor
    return None


def situation_line() -> str | None:
    """The status line (blocking: enumerates windows), or None."""
    from automation.apps import list_running_apps

    apps = list_running_apps() or []
    skip = {str(s).lower() for s in (CFG.get("skip_apps") or [])}
    names: list[str] = []
    for app in apps:
        if app["name"].lower() in skip:
            continue
        name = _friendly(app["name"])
        if name not in names:
            names.append(name)
    parts = []
    if names:
        parts.append("Open apps: " + ", ".join(names[: int(CFG.get("max_apps", 12))]) + ".")
    last = _load_last()
    found = _project(apps)
    if found:
        project, editor = found
        if last.get("project") != project or time.time() - float(last.get("at", 0)) > 60:
            _save_last({"project": project, "editor": editor, "at": time.time()})
        parts.append(f"Working on: {project} ({editor}).")
    elif last.get("project"):
        minutes = int((time.time() - float(last.get("at", 0))) // 60)
        ago = f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago" if minutes < 2880 else f"{minutes // 1440} days ago"
        parts.append(f"Last worked on: {last['project']} ({last.get('editor', 'editor')}), {ago}.")
    return " ".join(parts) or None


class SituationSkill(Skill):
    """Open apps and current project in every prompt."""

    name = "situation"
    description = "Situational context: open apps and the project being worked on"
    phase = 6

    def __init__(self, config: Config) -> None:
        """Configure the module."""
        super().__init__(config)
        CFG.configure(config)

    async def prompt_hook(self) -> str | None:
        """The cached status line (refreshed in a worker thread every situation.refresh_seconds)."""
        if not CFG.get("enabled", True):
            return None
        if time.monotonic() - _cache["at"] >= float(CFG.get("refresh_seconds", 20)):
            _cache["at"] = time.monotonic()
            try:
                _cache["line"] = await asyncio.wait_for(asyncio.to_thread(situation_line), timeout=3)
            except Exception as exc:
                logger.debug("Situation line failed: {}", exc)
        return _cache["line"]


__all__ = ["SituationSkill", "situation_line"]
