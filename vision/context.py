"""
vision/context.py — packages screen understanding into a short prompt block.

Output format (each line only if available):
    [Screen] <moondream2 description>
    [Visible text] <OCR text, truncated to vision.max_ocr_chars>

How it stays fast and safe:
  * update_screen_context(frame) is the capture-loop callback (worker thread).
    OCR runs at most every vision.ocr_min_interval_seconds; the describer runs
    in the background only if vision.describer_background is true (it is slow
    on a CPU) — on-demand questions always work through the screen_vision tools.
  * get_screen_context(wait=False) — used for every prompt — NEVER waits: it
    returns the cache, and if the cache is stale it starts a refresh in the
    background. Cached context counts as fresh while it's younger than
    vision.max_context_age_seconds OR the screen hasn't changed since it was
    computed; nothing older than vision.stale_context_limit_seconds is injected.
  * Privacy: if the focused window's title contains a vision.private_window_keywords
    entry, no context is produced at all. Text matching vision.redact_patterns
    (API keys, tokens, passwords, card numbers) is masked before caching.
    Screenshots themselves never leave this machine.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any

import numpy as np
from loguru import logger

from vision import CFG, is_enabled

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_cache: dict[str, Any] = {
    "text": "", "at": 0.0, "wall_time": 0.0,
    "ocr": "", "ocr_at": 0.0, "description": "", "description_at": 0.0, "private": False,
}
_patterns: list[re.Pattern] | None = None


# ----------------------------------------------------------------- helpers
def _redact(text: str) -> str:
    """Mask secrets matching vision.redact_patterns."""
    global _patterns
    if _patterns is None:
        compiled = []
        for pattern in CFG.get("redact_patterns") or []:
            try:
                compiled.append(re.compile(str(pattern)))
            except re.error as exc:
                logger.warning("Ignoring invalid vision.redact_patterns entry {!r}: {}", pattern, exc)
        _patterns = compiled
    for pattern in _patterns:
        text = pattern.sub("[redacted]", text)
    return text


def is_private_window() -> bool:
    """True if the focused window title contains any vision.private_window_keywords entry."""
    from vision.capture import foreground_window_title

    title = foreground_window_title().lower()
    return bool(title) and any(str(k).lower() in title for k in (CFG.get("private_window_keywords") or []))


def _truncate(text: str, limit: int) -> str:
    """Collapse whitespace and cut to `limit` characters on a word boundary."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    cut = flat[:limit].rsplit(" ", 1)[0]
    return (cut or flat[:limit]) + "…"


def _format(description: str, ocr_text: str) -> str:
    """Build the '[Screen] ... / [Visible text] ...' block (empty parts omitted)."""
    lines = []
    if description:
        lines.append(f"[Screen] {_truncate(description, int(CFG.get('max_description_chars', 250)))}")
    if ocr_text:
        lines.append(f"[Visible text] {_truncate(ocr_text, int(CFG.get('max_ocr_chars', 300)))}")
    return "\n".join(lines)


def _is_fresh(now: float) -> bool:
    """Cache is fresh if young enough, or if the screen hasn't changed since it was computed."""
    from vision.capture import last_change_time

    at = _cache["at"]
    if not at:
        return False
    if now - at <= float(CFG.get("max_context_age_seconds", 10)):
        return True
    return last_change_time() <= at


# ---------------------------------------------------------------- public API
def update_screen_context(frame: np.ndarray, include_description: bool | None = None,
                          force_ocr: bool = False) -> str:
    """
    Analyse a frame and refresh the cache (called by the capture loop on screen changes).

    Parameters:
        frame:               BGR array.
        include_description: True = run the describer now; None = only if
                             vision.describer_background is on and its interval passed.
        force_ocr:           ignore vision.ocr_min_interval_seconds.

    Returns: the new context string ("" when private, disabled, or nothing found).
    """
    if not is_enabled() or frame is None:
        return ""
    now = time.monotonic()
    if is_private_window():
        with _lock:
            _cache.update(text="", at=now, wall_time=time.time(), ocr="", description="", private=True)
        logger.debug("Private window in focus — screen context suppressed")
        return ""

    with _lock:
        ocr_text, ocr_at = _cache["ocr"], _cache["ocr_at"]
        description, description_at = _cache["description"], _cache["description_at"]
        was_private = _cache["private"]

    if CFG.get("ocr_enabled", True):
        interval = float(CFG.get("ocr_min_interval_seconds", 8))
        if force_ocr or was_private or not ocr_at or now - ocr_at >= interval:
            from vision import ocr

            ocr_text, ocr_at = _redact(ocr.extract_text(frame)), time.monotonic()
    else:
        ocr_text = ""

    if CFG.get("describer_enabled", True):
        if include_description is None:
            interval = float(CFG.get("describer_min_interval_seconds", 120))
            include_description = bool(CFG.get("describer_background", False)) and \
                (not description_at or now - description_at >= interval)
        if include_description:
            from vision import describer

            fresh = describer.describe_screen(frame)
            if fresh:
                description, description_at = _redact(fresh), time.monotonic()
    else:
        description = ""

    text = _format(description, ocr_text)
    with _lock:
        _cache.update(text=text, at=time.monotonic(), wall_time=time.time(), ocr=ocr_text, ocr_at=ocr_at,
                      description=description, description_at=description_at, private=False)
    return text


def _background_refresh() -> None:
    """Refresh the cache from the newest frame without blocking the caller (one at a time)."""
    if not _refresh_lock.acquire(blocking=False):
        return

    def work() -> None:
        """Worker: OCR the latest frame (description only per background settings)."""
        try:
            from vision.capture import fresh_frame

            update_screen_context(fresh_frame(), force_ocr=True)
        except Exception as exc:
            logger.debug("Background screen refresh failed: {}", exc)
        finally:
            _refresh_lock.release()

    threading.Thread(target=work, name="jarvis-vision-refresh", daemon=True).start()


def get_screen_context(force: bool = False, wait: bool = True) -> str:
    """
    Return the formatted screen context.

    Parameters:
        force: analyse the screen right now (fresh capture, OCR + description), blocking.
        wait:  if the cache is stale, True = refresh now (blocking, OCR only);
               False = return the cache immediately and refresh in the background
               (the mode used for every prompt — it never blocks chat or voice).

    Returns: the context string, or "" if vision is disabled, the focused window
    is private, nothing is cached yet, or the cache is older than
    vision.stale_context_limit_seconds.
    """
    if not is_enabled():
        return ""
    from vision.capture import fresh_frame

    if force:
        try:
            return update_screen_context(fresh_frame(), include_description=bool(CFG.get("describer_enabled", True)),
                                         force_ocr=True)
        except Exception as exc:
            logger.error("Forced screen analysis failed: {}", exc)
            return ""
    now = time.monotonic()
    with _lock:
        text, at, private = _cache["text"], _cache["at"], _cache["private"]
    if private and is_private_window():
        return ""
    if _is_fresh(now) and not private:
        return text
    if wait:
        try:
            return update_screen_context(fresh_frame(), force_ocr=True)
        except Exception as exc:
            logger.error("Screen refresh failed: {}", exc)
            return ""
    _background_refresh()
    limit = float(CFG.get("stale_context_limit_seconds", 60))
    return text if (at and now - at <= limit and not private) else ""


def recent_ocr(max_age_seconds: float | None = None) -> str | None:
    """
    The cached (redacted) OCR text if it still matches the screen, else None.

    "Still matches" = computed within max_age_seconds (default
    vision.max_context_age_seconds) or no screen change since. Lets on-demand
    tools skip a second ~10 s OCR pass right after the background loop did one.
    """
    from vision.capture import last_change_time

    limit = float(CFG.get("max_context_age_seconds", 10) if max_age_seconds is None else max_age_seconds)
    with _lock:
        text, at, private = _cache["ocr"], _cache["ocr_at"], _cache["private"]
    if not at or private:
        return None
    if time.monotonic() - at <= limit or last_change_time() <= at:
        return text
    return None


def get_cached_context() -> tuple[str, float]:
    """Return (last context string, wall-clock timestamp from time.time(); 0.0 if never computed)."""
    with _lock:
        return _cache["text"], _cache["wall_time"]


def clear_context() -> None:
    """Forget all cached screen context (called when the screen goes idle/locked or vision stops)."""
    with _lock:
        _cache.update(text="", at=0.0, wall_time=0.0, ocr="", ocr_at=0.0, description="",
                      description_at=0.0, private=False)
    logger.debug("Screen context cleared")


def is_vision_active() -> bool:
    """True if vision is enabled and the capture loop is running."""
    if not is_enabled():
        return False
    from vision.capture import is_running

    return is_running()


def start() -> bool:
    """Start the capture loop with update_screen_context as its callback (used by main.py)."""
    from vision.capture import start_capture_loop

    return start_capture_loop(update_screen_context, float(CFG.get("capture_interval_seconds", 2)),
                              on_idle=clear_context)


def stop() -> None:
    """Stop the capture loop and clear the cache (used by main.py at shutdown)."""
    from vision.capture import stop_capture_loop

    stop_capture_loop()
    clear_context()
