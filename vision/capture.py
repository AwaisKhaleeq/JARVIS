"""
vision/capture.py — screen capture (mss) and change detection (OpenCV).

Frames are numpy arrays in OpenCV's BGR order, shape (height, width, 3), uint8.

Monitors: vision.monitor_index 0 = primary monitor, 1 = second monitor, ...,
-1 = all monitors stitched together (mss numbers them 1.., with 0 = "all";
this module hides that difference).

The capture loop runs in a daemon thread. Each tick it grabs the screen,
downscales it (vision.scale_factor) and compares it with the last frame that
was *processed*. Only a real change (mean absolute difference above
vision.change_threshold) triggers the callback, and only if the previous
callback has finished — otherwise the change is picked up on a later tick.
The callback runs in its own worker thread so slow OCR never delays capture.
Capture errors (e.g. the Windows lock screen or a UAC prompt, which cannot
be captured) are logged at most once a minute and never stop the loop.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np
from loguru import logger

from core.logger import log_action
from vision import CFG

_state_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop = threading.Event()
_busy = threading.Event()
_latest_frame: np.ndarray | None = None
_latest_at = 0.0
_last_change_at = 0.0
_last_success_at = 0.0
_CHANGE_SAMPLE_WIDTH = 320  # frames are compared at this width — fast and noise-tolerant


# ----------------------------------------------------------------- capture
def _monitor_bounds(sct: Any, monitor_index: int) -> dict[str, int]:
    """Translate JARVIS's monitor index (0 = primary, -1 = all) into an mss monitor dict."""
    monitors = sct.monitors  # [all, primary, second, ...]
    if monitor_index == -1:
        return monitors[0]
    idx = monitor_index + 1
    if idx >= len(monitors):
        logger.warning("Monitor {} not found ({} available); using the primary monitor",
                       monitor_index, len(monitors) - 1)
        idx = 1
    return monitors[idx]


def _grab(sct: Any, region: dict[str, int]) -> np.ndarray:
    """Grab a region with an open mss instance and return a contiguous BGR array."""
    shot = sct.grab(region)
    return np.ascontiguousarray(np.asarray(shot)[:, :, :3])  # BGRA -> BGR


def capture_screen(monitor_index: int | None = None) -> np.ndarray:
    """
    Capture a whole monitor.

    Parameters:
        monitor_index: 0 = primary (default: vision.monitor_index), 1 = second, -1 = all.

    Returns: BGR numpy array (height, width, 3). Raises on capture failure
    (callers in the loop catch it).
    """
    import mss

    index = int(CFG.get("monitor_index", 0) if monitor_index is None else monitor_index)
    with mss.mss() as sct:
        return _grab(sct, _monitor_bounds(sct, index))


def capture_region(x: int, y: int, width: int, height: int) -> np.ndarray:
    """
    Capture a rectangle of the desktop.

    Parameters:
        x, y:          top-left corner in desktop pixels (the primary monitor starts at 0,0;
                       monitors to the left/top have negative coordinates).
        width, height: size in pixels (must be > 0).

    Returns: BGR numpy array (height, width, 3).
    """
    import mss

    if width <= 0 or height <= 0:
        raise ValueError("width and height must be positive")
    with mss.mss() as sct:
        return _grab(sct, {"left": int(x), "top": int(y), "width": int(width), "height": int(height)})


def screen_size(monitor_index: int | None = None) -> tuple[int, int]:
    """Return (width, height) of a monitor without capturing it."""
    import mss

    index = int(CFG.get("monitor_index", 0) if monitor_index is None else monitor_index)
    with mss.mss() as sct:
        bounds = _monitor_bounds(sct, index)
        return int(bounds["width"]), int(bounds["height"])


def resize_frame(frame: np.ndarray, scale_factor: float = 0.5) -> np.ndarray:
    """
    Resize a frame by a factor (area interpolation — sharp and fast when shrinking).

    Parameters:
        frame:        BGR array.
        scale_factor: e.g. 0.5 halves width and height; 1.0 returns the frame unchanged.
    """
    import cv2

    if frame is None or scale_factor == 1.0:
        return frame
    height, width = frame.shape[:2]
    size = (max(1, int(width * scale_factor)), max(1, int(height * scale_factor)))
    interpolation = cv2.INTER_AREA if scale_factor < 1.0 else cv2.INTER_LINEAR
    return cv2.resize(frame, size, interpolation=interpolation)


def _change_sample(frame: np.ndarray) -> np.ndarray:
    """Small grayscale copy of a frame used for comparisons."""
    import cv2

    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
    height, width = gray.shape[:2]
    if width > _CHANGE_SAMPLE_WIDTH:
        gray = cv2.resize(gray, (_CHANGE_SAMPLE_WIDTH, max(1, int(height * _CHANGE_SAMPLE_WIDTH / width))),
                          interpolation=cv2.INTER_AREA)
    return gray


def change_score(frame_a: np.ndarray | None, frame_b: np.ndarray | None) -> float:
    """Mean absolute grayscale difference between two frames, 0.0 (identical) .. 1.0."""
    import cv2

    if frame_a is None or frame_b is None:
        return 1.0
    a, b = _change_sample(frame_a), _change_sample(frame_b)
    if a.shape != b.shape:
        return 1.0
    return float(np.mean(cv2.absdiff(a, b))) / 255.0


def detect_change(frame_a: np.ndarray | None, frame_b: np.ndarray | None, threshold: float = 0.02) -> bool:
    """
    True if the screen changed meaningfully between two frames.

    Uses the mean absolute difference of downscaled grayscale copies, so a
    blinking cursor or clock tick stays below the threshold while opening a
    window, scrolling or switching apps exceeds it.
    """
    return change_score(frame_a, frame_b) > float(threshold)


# -------------------------------------------------------------- the loop
def _loop(callback: Callable[[np.ndarray], Any], interval: float,
          on_idle: Callable[[], Any] | None, idle_seconds: float) -> None:
    """Capture-loop thread body (see module docstring)."""
    import mss

    global _latest_frame, _latest_at, _last_change_at, _last_success_at
    threshold = float(CFG.get("change_threshold", 0.02))
    scale = float(CFG.get("scale_factor", 0.5))
    index = int(CFG.get("monitor_index", 0))
    processed_sample: np.ndarray | None = None
    last_error_log = 0.0
    idle_notified = False
    sct = None

    while not _stop.is_set():
        started = time.monotonic()
        try:
            if sct is None:
                sct = mss.mss()  # mss handles are per-thread on Windows: keep one for this thread
            frame = _grab(sct, _monitor_bounds(sct, index))
            now = time.monotonic()
            with _state_lock:
                _latest_frame, _latest_at, _last_success_at = frame, now, now
            idle_notified = False
            small = resize_frame(frame, scale)
            if detect_change(processed_sample, small, threshold):
                with _state_lock:
                    _last_change_at = now
                if not _busy.is_set():
                    _busy.set()
                    processed_sample = small
                    threading.Thread(target=_run_callback, args=(callback, frame), name="jarvis-vision-work",
                                     daemon=True).start()
                # else: still processing the previous frame — this change is caught on a later tick
        except Exception as exc:
            if sct is not None:
                try:
                    sct.close()
                except Exception:
                    pass
                sct = None
            if time.monotonic() - last_error_log > 60:
                logger.warning("Screen capture failed (locked screen / UAC prompt?): {}", exc)
                last_error_log = time.monotonic()
            if (on_idle and not idle_notified and _last_success_at
                    and time.monotonic() - _last_success_at > idle_seconds):
                idle_notified = True
                try:
                    on_idle()
                except Exception as idle_exc:
                    logger.debug("Vision idle callback failed: {}", idle_exc)
        _stop.wait(max(0.05, interval - (time.monotonic() - started)))

    if sct is not None:
        try:
            sct.close()
        except Exception:
            pass


def _run_callback(callback: Callable[[np.ndarray], Any], frame: np.ndarray) -> None:
    """Run the change callback in a worker thread, always clearing the busy flag."""
    try:
        callback(frame)
    except Exception as exc:
        logger.exception("Vision frame processing failed: {}", exc)
    finally:
        _busy.clear()


def start_capture_loop(callback: Callable[[np.ndarray], Any], interval_seconds: float = 2,
                       on_idle: Callable[[], Any] | None = None) -> bool:
    """
    Start the background capture loop (daemon thread). No-op if already running.

    Parameters:
        callback:         called with the full-resolution BGR frame after a significant change
                          (in a worker thread; never concurrently with itself).
        interval_seconds: time between captures.
        on_idle:          optional; called once when capture has failed for
                          vision.idle_clear_seconds (e.g. screen locked).

    Returns: True if the loop is running after the call.
    """
    global _thread
    with _state_lock:
        if _thread is not None and _thread.is_alive():
            return True
        _stop.clear()
        _busy.clear()
        _thread = threading.Thread(
            target=_loop,
            args=(callback, float(interval_seconds), on_idle, float(CFG.get("idle_clear_seconds", 300))),
            name="jarvis-vision-capture", daemon=True,
        )
        _thread.start()
    log_action("vision", "Capture loop started", interval=interval_seconds)
    return True


def stop_capture_loop(timeout: float = 3.0) -> None:
    """Stop the capture loop and wait (briefly) for the thread to exit."""
    global _thread
    _stop.set()
    thread = _thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    _thread = None
    log_action("vision", "Capture loop stopped")


def is_running() -> bool:
    """True while the capture loop thread is alive."""
    return _thread is not None and _thread.is_alive()


def is_busy() -> bool:
    """True while a frame is being processed (OCR / description)."""
    return _busy.is_set()


def get_latest_frame() -> np.ndarray | None:
    """Return the most recent full-resolution frame from the loop (None if none yet). Do not modify it."""
    with _state_lock:
        return _latest_frame


def get_latest_frame_time() -> float:
    """time.monotonic() of the latest frame (0.0 if none)."""
    with _state_lock:
        return _latest_at


def last_change_time() -> float:
    """time.monotonic() of the last significant screen change (0.0 if none yet)."""
    with _state_lock:
        return _last_change_at


def fresh_frame(max_age_seconds: float = 3.0) -> np.ndarray:
    """Latest loop frame if it's recent, otherwise a new capture (raises if capture fails)."""
    with _state_lock:
        frame, at = _latest_frame, _latest_at
    if frame is not None and time.monotonic() - at <= max_age_seconds:
        return frame
    return capture_screen()


def save_debug_frame(frame: np.ndarray, label: str = "debug", timestamp: bool = True) -> Path:
    """
    Save a frame as PNG under vision.debug_frames_dir (logs/vision/), never the project root.

    Parameters:
        frame:     BGR array.
        label:     file name prefix.
        timestamp: append _YYYYmmdd_HHMMSS to the name (False -> exactly "<label>.png").

    Returns: the written path.
    """
    import cv2

    folder = CFG.path("debug_frames_dir")
    folder.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label) or "debug"
    name = f"{safe}_{datetime.now():%Y%m%d_%H%M%S}.png" if timestamp else f"{safe}.png"
    path = folder / name
    if not cv2.imwrite(str(path), frame):
        raise OSError(f"Could not write {path}")
    return path


# ------------------------------------------------------- privacy helper
def foreground_window_title() -> str:
    """Title of the focused window on Windows ('' elsewhere or on failure). Uses no extra packages."""
    if sys.platform != "win32":
        return ""
    try:
        user32 = ctypes.windll.user32
        hwnd = user32.GetForegroundWindow()
        length = user32.GetWindowTextLengthW(hwnd)
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value
    except Exception:
        return ""
