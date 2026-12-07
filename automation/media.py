"""
automation/media.py — play / pause / skip whatever is playing on the laptop.

YouTube, Netflix and other videos in Chrome or Edge, Spotify, VLC, the Windows media
player: they all register with Windows' media controls (the same ones the keyboard
media keys and the volume flyout use). This module talks to those controls
(Windows.Media.Control via winrt), so JARVIS can pick the right player by name
("pause Netflix", "play the YouTube video", "next track on Spotify") instead of
pressing a key and hoping the right app reacts.

Falls back to the keyboard media keys when the Windows API isn't available.
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from automation import ERRORS, msg
from core.logger import log_action
from skills._common import safe_api

_BROWSERS = ("chrome", "msedge", "edge", "firefox", "opera", "brave")
_WEB_WORDS = ("youtube", "netflix", "video", "browser", "chrome", "edge", "firefox", "tab", "prime", "twitch", "web")


def _api(default: Any):
    """Shorthand for this module's safe_api decorator."""
    return safe_api("Media", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _run(coro: Any) -> Any:
    """Run a winrt coroutine from a worker thread (tools run in threads, never on the event loop)."""
    return asyncio.run(coro)


async def _sessions() -> list[dict[str, Any]]:
    """Every media session Windows knows about, with its controls object."""
    from winrt.windows.media.control import GlobalSystemMediaTransportControlsSessionManager as Manager

    manager = await Manager.request_async()
    current = manager.get_current_session()
    out = []
    for session in manager.get_sessions():
        try:
            props = await session.try_get_media_properties_async()
            title, artist = str(props.title or ""), str(props.artist or "")
        except Exception:
            title, artist = "", ""
        app = str(session.source_app_user_model_id or "")
        status = session.get_playback_info().playback_status.name.lower()
        out.append({"session": session, "app": app, "title": title, "artist": artist, "status": status,
                    "current": current is not None and current.source_app_user_model_id == app,
                    "browser": any(b in app.lower() for b in _BROWSERS)})
    return out


def _pick(sessions: list[dict[str, Any]], target: str, action: str) -> dict[str, Any] | None:
    """The session `target` means ("netflix", "youtube", "spotify", a title...), else the sensible default."""
    if not sessions:
        return None
    t = (target or "").strip().lower()
    if t:
        named = [s for s in sessions if t in s["title"].lower() or t in s["artist"].lower() or t in s["app"].lower()]
        if named:
            return named[0]
        if any(w in t for w in _WEB_WORDS):  # "pause youtube": YouTube's session is titled by the video, owned by Chrome
            web = [s for s in sessions if s["browser"]]
            if web:
                return next((s for s in web if s["status"] == "playing"), web[0])
    if action in ("pause", "stop"):
        playing = [s for s in sessions if s["status"] == "playing"]
        if playing:
            return playing[0]
    if action == "play":
        paused = [s for s in sessions if s["status"] == "paused"]
        if paused:
            return next((s for s in paused if s["current"]), paused[0])
    return next((s for s in sessions if s["current"]), sessions[0])


def _media_key(action: str) -> bool:
    """Fallback: the keyboard media keys (whatever app Windows considers current reacts)."""
    import pyautogui

    key = {"play": "playpause", "pause": "playpause", "toggle": "playpause", "next": "nexttrack",
           "previous": "prevtrack", "stop": "stop"}.get(action, "playpause")
    pyautogui.press(key)
    return True


@_api(default=None)
def media_control(action: str = "toggle", target: str = "") -> dict[str, Any] | None:
    """
    Control a media player on the laptop.

    Parameters:
        action: "play", "pause", "toggle", "next", "previous" or "stop".
        target: which player: "youtube", "netflix", "chrome", "spotify", "vlc", or words from the
                title. Empty = the one that's playing (pause) or was paused last (play).

    Returns: {"app", "title", "action", "status_before"}; None if nothing is playing (reason recorded).
    """
    action = str(action or "toggle").lower().strip()
    if action not in ("play", "pause", "toggle", "next", "previous", "stop"):
        action = "toggle"
    try:
        sessions = _run(_sessions())
    except Exception as exc:
        logger.debug("Windows media controls unavailable ({}); using media keys", exc)
        _media_key(action)
        log_action("automation", "Media key", action=action)
        return {"app": "unknown", "title": "", "action": action, "via": "media key"}
    chosen = _pick(sessions, target, action)
    if chosen is None:
        ERRORS.record(msg("media_nothing_playing"))
        return None
    session = chosen["session"]
    calls = {"play": session.try_play_async, "pause": session.try_pause_async,
             "toggle": session.try_toggle_play_pause_async, "next": session.try_skip_next_async,
             "previous": session.try_skip_previous_async, "stop": session.try_stop_async}

    async def act() -> bool:
        return bool(await calls[action]())

    ok = _run(act())
    log_action("automation", "Media control", action=action, app=chosen["app"], title=chosen["title"][:60], ok=ok)
    if not ok:
        ERRORS.record(msg("media_refused", app=chosen["app"], action=action))
        return None
    return {"app": chosen["app"], "title": chosen["title"], "action": action, "status_before": chosen["status"]}


@_api(default=list)
def media_status() -> list[dict[str, Any]]:
    """What's playing on the laptop: every player Windows sees, with title and playing/paused."""
    sessions = _run(_sessions())
    return [{k: s[k] for k in ("app", "title", "artist", "status", "current")} for s in sessions]
