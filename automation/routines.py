"""
automation/routines.py — named routines from config.yaml (automation.routines).

A routine is a dict of steps, run in this order:
  close_apps:        [chrome, code]         close apps (needs confirmation — see below)
  apps:              [chrome, code]         launch apps
  urls:              [https://github.com]   open as tabs in the configured browser
  spotify_playlist:  focus                  play a Spotify playlist (by name)
  say:               "text"                 speak via TTS (laptop speakers / headset)
  discord:           "text"                 send a Discord message (via the cloud bot if configured)
  announce:          true                   spoken + Discord summary (see below)
  stop_jarvis:       true                   stop JARVIS cleanly afterwards (implied by "shutdown")

Built-in behaviour of `announce` by routine name:
  work      today's calendar + pending tasks
  morning   today's calendar, pending tasks, unread email count, weather (weather.city)
  shutdown  "JARVIS going offline, sir." — and JARVIS stops cleanly

Routines that close apps return {"needs_confirmation": True, ...} until called with
confirmed=True. add_routine_step() changes a routine for this session only (edit
config.yaml to make it permanent).

Spoken output and Discord messages use automation.runtime (set by main.py):
voice pipeline, notifier, event loop, shutdown callback, cloud link.
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from automation import CFG, ERRORS, apps, browser, confirmation_required, msg, needs_confirmation, runtime
from core.logger import log_action
from skills._common import safe_api

STEP_ORDER = ("close_apps", "apps", "urls", "spotify_playlist", "say", "discord", "announce", "stop_jarvis")
STEP_TYPES = STEP_ORDER


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("Routines", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _routines() -> dict[str, dict[str, Any]]:
    """automation.routines from config.yaml."""
    return {str(k).lower(): (v or {}) for k, v in (CFG.get("routines") or {}).items()}


def resolve_routine_name(name: str) -> str | None:
    """Map 'setup for work', 'the morning routine', 'Work' ... to a configured routine name."""
    text = str(name or "").strip().lower()
    for prefix in ("the ", "my ", "setup for ", "set up for ", "for "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = text.removesuffix(" routine").strip()
    return text if text in _routines() else None


# ------------------------------------------------------------- side effects
def _speak(text: str) -> bool:
    """Speak via the voice pipeline if it's running. True if queued."""
    voice = runtime.get("voice")
    if voice is not None and getattr(voice, "ready", False):
        voice.say(text)
        return True
    return False


def _discord(text: str, announce: bool = False) -> bool:
    """Send a Discord message via the cloud link (preferred) or the laptop notifier."""
    link = runtime.get("cloud_link")
    if link is not None and link.configured():
        return link.notify(text, urgent=False, announce=announce)
    notifier, loop = runtime.get("notifier"), runtime.get("loop")
    if notifier is None or loop is None:
        return False
    try:
        return bool(asyncio.run_coroutine_threadsafe(notifier.notify(text, urgent=announce), loop).result(timeout=20))
    except Exception as exc:
        logger.warning("Routine Discord message failed: {}", exc)
        return False


def voice_call(message: str) -> dict[str, Any]:
    """
    Ring the owner on Discord and speak `message` in JARVIS's voice when they join
    a voice channel (interfaces/discord/voice_call.py). Returns at once; the call
    rings in the background.
    """
    import re

    from core.guard import CURRENT_TURN

    turn = CURRENT_TURN.get()
    pattern = str(CFG.get("voice_call_ask_pattern") or "")
    if turn is not None and pattern and not re.search(pattern, turn.text or "", re.IGNORECASE):
        # A misheard "click the call button" once rang the user on Discord and paused the laptop mic.
        logger.info("Discord call not placed: the request didn't ask for one ({!r})", (turn.text or "")[:80])
        return {"ok": False, "done": False, "error": msg("voice_call_not_asked")}
    notifier, loop = runtime.get("notifier"), runtime.get("loop")
    if not hasattr(notifier, "start_voice_call"):
        # Cloud mode: chat goes through the cloud, but the laptop's own voice-only Discord session rings you.
        notifier = runtime.get("voice_notifier")
    if notifier is None or loop is None or not hasattr(notifier, "start_voice_call"):
        return {"ok": False, "error": msg("voice_call_unavailable")}

    async def _start() -> bool:
        """Schedule the call on the event loop (start_voice_call needs the running loop)."""
        return notifier.start_voice_call(message)

    try:
        started = bool(asyncio.run_coroutine_threadsafe(_start(), loop).result(timeout=10))
    except Exception as exc:
        logger.warning("Voice call could not start: {}", exc)
        started = False
    log_action("automation", "Voice call requested", started=started)
    return {"ok": started, "status": msg("voice_call_ringing") if started else msg("voice_call_unavailable")}


def _summary(name: str) -> str:
    """Build the spoken summary for a routine (calendar, tasks, email, weather as applicable)."""
    parts: list[str] = []
    want_extra = name == "morning"
    try:
        from skills.google import auth, calendar, gmail, tasks

        with auth.non_interactive():
            events = calendar.get_todays_events()
            if not auth.last_error():
                if events:
                    listed = "; ".join(f"{e['start'][11:16] or 'all day'} {e['title']}" for e in events[:5])
                    parts.append(f"Today you have {len(events)} event{'s' if len(events) != 1 else ''}: {listed}.")
                else:
                    parts.append("Your calendar is clear today.")
            pending = [t for t in tasks.get_tasks() or [] if not t.get("completed")]
            if not auth.last_error():
                if pending:
                    parts.append(f"{len(pending)} task{'s' if len(pending) != 1 else ''} on your list, "
                                 f"starting with {pending[0]['title']}.")
                else:
                    parts.append("Your to-do list is empty.")
            if want_extra:
                unread = gmail.get_unread_count()
                if not auth.last_error():
                    parts.append(f"{unread} unread email{'s' if unread != 1 else ''}.")
    except Exception as exc:
        logger.warning("Routine summary (Google) failed: {}", exc)
    if want_extra:
        try:
            from skills import weather

            line = weather.summary()
            if line:
                parts.append(line)
        except Exception as exc:
            logger.warning("Routine summary (weather) failed: {}", exc)
    return " ".join(parts) or "No calendar, task or email data is available right now."


# ---------------------------------------------------------------- public API
@_api(default=list)
def list_routines() -> list[dict[str, Any]]:
    """Names of all configured routines with a short description of their steps."""
    result = []
    for name, routine in _routines().items():
        steps = [f"{k}: {v}" if not isinstance(v, bool) else k for k, v in routine.items() if k in STEP_TYPES and v]
        result.append({"name": name, "steps": steps, "closes_apps": bool(routine.get("close_apps"))})
    return result


@_api(default=None)
def execute_step(step: dict[str, Any]) -> dict[str, Any] | None:
    """
    Execute one routine step.

    Parameters:
        step: {"type": <one of STEP_TYPES>, "value": ..., "routine": optional routine name,
               "confirmed": bool (needed for close_apps)}.

    Returns: {"type", "ok", "detail"} or None on error.
    """
    kind, value = str(step.get("type", "")), step.get("value")
    routine_name = str(step.get("routine") or "")
    if kind == "close_apps":
        names = value if isinstance(value, list) else [value]
        closed = [apps.close_app(n, confirmed=bool(step.get("confirmed"))) for n in names]
        return {"type": kind, "ok": True, "detail": closed}
    if kind == "apps":
        names = value if isinstance(value, list) else [value]
        launched = []
        for name in names:
            result = apps.launch_app(name)
            launched.append(result["app"] if result else f"{name} (not found: {apps.ERRORS.last()})")
        return {"type": kind, "ok": True, "detail": launched}
    if kind == "urls":
        urls = value if isinstance(value, list) else [value]
        return {"type": kind, "ok": bool(browser.open_multiple_urls(urls)), "detail": urls}
    if kind == "spotify_playlist":
        from skills.spotify import spotify

        if not spotify.is_configured():
            return {"type": kind, "ok": False, "detail": "Spotify not configured"}
        result = spotify.play_playlist(str(value))
        return {"type": kind, "ok": bool(result), "detail": result or spotify.ERRORS.last()}
    if kind == "say":
        return {"type": kind, "ok": _speak(str(value)), "detail": str(value)}
    if kind == "discord":
        return {"type": kind, "ok": _discord(str(value)), "detail": str(value)}
    if kind == "announce":
        if not value:
            return {"type": kind, "ok": True, "detail": "skipped"}
        text = msg("offline") if routine_name == "shutdown" else _summary(routine_name)
        spoken = _speak(text)
        sent = _discord(text, announce=routine_name != "shutdown")
        return {"type": kind, "ok": spoken or sent, "detail": text}
    if kind == "stop_jarvis":
        if not value:
            return {"type": kind, "ok": True, "detail": "skipped"}
        link = runtime.get("cloud_link")
        if link is not None and link.configured():
            link.heartbeat({"online": False, "reason": "shutdown routine"})  # cloud queues new tasks at once
        stop = runtime.get("shutdown")
        if stop is None:
            return {"type": kind, "ok": False, "detail": "no shutdown hook (not running inside main.py)"}
        stop()
        return {"type": kind, "ok": True, "detail": "JARVIS is shutting down"}
    ERRORS.record(f"Unknown routine step type '{kind}'. Known: {', '.join(STEP_TYPES)}")
    return None


@_api(default=None)
def run_routine(routine_name: str, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Run a named routine ("work", "setup for work", "morning", "shutdown", ...).

    Parameters:
        routine_name: routine name or phrase.
        confirmed:    required (True) for routines that close apps.

    Returns: {"routine", "steps": [step results], "summary"} or a needs-confirmation dict;
    None if the routine doesn't exist.
    """
    name = resolve_routine_name(routine_name)
    if name is None:
        ERRORS.record(f"No routine called '{routine_name}'. Configured: {', '.join(_routines())}")
        return None
    routine = dict(_routines()[name])
    if name == "shutdown":
        routine.setdefault("stop_jarvis", True)
    closes = routine.get("close_apps") or []
    running = [a for a in closes if apps.is_app_running(a)]
    if running and confirmation_required("apps") and not confirmed:
        return needs_confirmation(msg("confirm_routine", name=name, apps=", ".join(running)), routine=name)
    results = []
    announcement = None
    for kind in STEP_ORDER:
        if kind not in routine or routine[kind] in (None, [], ""):
            continue
        if kind == "close_apps":
            value = running
            if not value:
                continue
        else:
            value = routine[kind]
        result = execute_step({"type": kind, "value": value, "routine": name, "confirmed": True})
        if result:
            results.append(result)
            if kind == "announce":
                announcement = result.get("detail")
    log_action("automation", "Ran routine", routine=name, steps=len(results))
    return {"routine": name, "steps": results, "summary": announcement}


@_api(default=None)
def add_routine_step(routine_name: str, step_type: str, step_value: Any) -> dict[str, Any] | None:
    """
    Add a step to a routine for this session (edit config.yaml to keep it).

    Parameters:
        routine_name: existing or new routine name.
        step_type:    one of STEP_TYPES (apps / urls / close_apps take lists; values are appended).
        step_value:   the value (an app name, URL, playlist, text, or bool).

    Returns: the updated routine dict, or None for an unknown step type.
    """
    if step_type not in STEP_TYPES:
        ERRORS.record(f"Unknown step type '{step_type}'. Known: {', '.join(STEP_TYPES)}")
        return None
    name = str(routine_name).strip().lower()
    routine = dict(_routines().get(name, {}))
    if step_type in ("apps", "urls", "close_apps"):
        items = list(routine.get(step_type) or [])
        items.extend(step_value if isinstance(step_value, list) else [step_value])
        routine[step_type] = items
    else:
        routine[step_type] = step_value
    CFG.config.set(f"automation.routines.{name}", routine)
    log_action("automation", "Changed routine", routine=name, step=step_type)
    return {"routine": name, **routine}
