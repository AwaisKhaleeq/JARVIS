"""
automation — PHASE 6B: control the Windows laptop.

  apps.py      launch / close (gracefully) / focus / minimise applications
  browser.py   open URLs, web searches, several tabs, close the browser
  files.py     search, open, move, delete (Recycle Bin), list, recent files, folder watcher
  system.py    volume, mute, brightness, lock, sleep, battery, CPU/RAM/disk, screenshot, typing, keys
  routines.py  named routines from config.yaml (automation.routines): "work", "morning", "shutdown"

How it reaches the brain: skills/automation.py exposes these as LLM tools and as
fast-path phrases ("setup for work", "open chrome", "volume to 40", ...).

Safety: anything that closes apps, moves/deletes files, sleeps/locks the laptop,
types or presses keys, or runs a routine that closes apps first returns
{"needs_confirmation": true, "message": "..."} and only acts when called again with
confirmed=True — the brain must ask the user ("yes") in between.

Windows-only libraries (pywin32, pycaw, pyautogui, screen_brightness_control) are
imported inside the functions, so importing this package is cheap and never
fails; on missing libraries a function returns an empty result with a clear reason.

`runtime` holds references set by main.py (voice pipeline, Discord/cloud notifier,
the main event loop, the brain, a shutdown callback) for routines that speak,
notify or stop JARVIS.
"""

from __future__ import annotations

from typing import Any

from skills._common import ConfigHolder, ErrorState

CFG = ConfigHolder("automation")
ERRORS = ErrorState()

#: Set by main.py: {"voice", "notifier", "loop", "brain", "shutdown", "cloud_link"}.
runtime: dict[str, Any] = {}


def needs_confirmation(message: str, **details: Any) -> dict[str, Any]:
    """Standard 'ask the user first' result (not an error)."""
    return {"needs_confirmation": True, "message": message, **details}


def confirmation_required(kind: str) -> bool:
    """True if config demands confirmation for this kind ("apps" or "files")."""
    key = "confirm_before_closing_apps" if kind == "apps" else "confirm_before_file_operations"
    return bool(CFG.get(key, True))


def msg(key: str, **values: Any) -> str:
    """Render messages.<key> from config.yaml."""
    template = CFG.config.message(key)
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template
