"""
vision/ocr.py — read text from screen frames with easyocr (local, lazy-loaded).

The easyocr reader (detection + recognition networks, ~100 MB on disk,
~500 MB RAM) is created the FIRST time a function here is called — never at
JARVIS startup — and cached for the rest of the session. Models download
once into <paths.models_dir>/easyocr.

Frames are BGR numpy arrays (as produced by vision/capture.py). Before OCR
the frame is scaled by vision.ocr_scale_factor; returned bounding boxes are
mapped back to the original frame's pixel coordinates.

If easyocr/torch is missing or the model fails to load, OCR is disabled for
the session (the reason is available from `load_error()`), every function
returns an empty result, and JARVIS keeps running.
"""

from __future__ import annotations

import importlib.util
import re
import threading
import warnings
from typing import Any

import numpy as np
from loguru import logger

from core.logger import log_action
from vision import CFG

_readers: dict[tuple[str, ...], Any] = {}
_reader_lock = threading.Lock()   # guards loading
_run_lock = threading.Lock()      # easyocr is not thread-safe: one OCR at a time
_load_error: str | None = None
_SPACES = re.compile(r"[ \t]+")
_MIN_CONFIDENCE = 0.3             # easyocr results below this are mostly noise

# Harmless warnings easyocr triggers on CPU-only PyTorch builds; keep the console clean.
warnings.filterwarnings("ignore", message=".*pin_memory.*")
warnings.filterwarnings("ignore", message=".*quantize_per_tensor.*")


def is_installed() -> bool:
    """True if the easyocr package can be imported (does not load any model)."""
    return importlib.util.find_spec("easyocr") is not None


def is_loaded() -> bool:
    """True if an OCR reader is already in memory."""
    return bool(_readers)


def load_error() -> str | None:
    """Why OCR is unavailable this session (None if fine or not tried yet)."""
    return _load_error


def _languages(languages: list[str] | None) -> tuple[str, ...]:
    """Normalise a language list (default vision.ocr_languages)."""
    langs = languages or CFG.get("ocr_languages") or ["en"]
    return tuple(str(l) for l in langs)


def _get_reader(languages: list[str] | None = None) -> Any | None:
    """Return the cached easyocr.Reader for these languages, creating it on first use."""
    global _load_error
    key = _languages(languages)
    if key in _readers:
        return _readers[key]
    if _load_error:
        return None
    with _reader_lock:
        if key in _readers:
            return _readers[key]
        try:
            import torch

            torch.set_num_threads(max(1, int(CFG.get("torch_threads", 2))))
            import easyocr

            models_dir = CFG.config.path("paths.models_dir") / "easyocr"
            models_dir.mkdir(parents=True, exist_ok=True)
            logger.info("Loading OCR model ({}) — first run downloads it...", ", ".join(key))
            reader = easyocr.Reader(list(key), gpu=torch.cuda.is_available(),
                                    model_storage_directory=str(models_dir),
                                    user_network_directory=str(models_dir), verbose=False)
            _readers[key] = reader
            log_action("vision", "OCR model loaded", languages=",".join(key))
            return reader
        except Exception as exc:
            _load_error = f"{type(exc).__name__}: {exc}"
            logger.error("OCR disabled for this session — easyocr failed to load: {}", _load_error)
            return None


def _scaled(frame: np.ndarray) -> tuple[np.ndarray, float]:
    """Frame scaled by vision.ocr_scale_factor, plus the factor used."""
    from vision.capture import resize_frame

    factor = float(CFG.get("ocr_scale_factor", 1.0))
    return (resize_frame(frame, factor), factor) if factor != 1.0 else (frame, 1.0)


def _clean(text: str) -> str:
    """Collapse whitespace in one OCR fragment."""
    return _SPACES.sub(" ", text).strip()


# ---------------------------------------------------------------- public API
def extract_text_with_positions(frame: np.ndarray, languages: list[str] | None = None) -> list[tuple[str, float, list[list[int]]]]:
    """
    Run OCR and return every detected fragment.

    Parameters:
        frame:     BGR numpy array.
        languages: easyocr language codes (default vision.ocr_languages).

    Returns: list of (text, confidence 0..1, bounding_box) in reading order
    (top-to-bottom, then left-to-right), where bounding_box is four [x, y]
    corner points in the ORIGINAL frame's coordinates. Fragments below 0.3
    confidence are dropped. Empty list if there is no text or OCR is unavailable.
    """
    if frame is None or getattr(frame, "size", 0) == 0:
        return []
    reader = _get_reader(languages)
    if reader is None:
        return []
    try:
        image, factor = _scaled(frame)
        with _run_lock:
            raw = reader.readtext(image)
    except Exception as exc:
        logger.error("OCR failed on a frame: {}", exc)
        return []
    results = []
    for box, text, confidence in raw:
        text = _clean(str(text))
        if not text or float(confidence) < _MIN_CONFIDENCE:
            continue
        points = [[int(round(px / factor)), int(round(py / factor))] for px, py in box]
        results.append((text, round(float(confidence), 3), points))
    # Reading order: group into lines by the top edge (within ~1% of frame height), then left to right.
    line_height = max(8, frame.shape[0] // 100)
    results.sort(key=lambda r: (min(p[1] for p in r[2]) // line_height, min(p[0] for p in r[2])))
    return results


def _windows_engine() -> bool:
    """vision.ocr_engine: windows (default, ~0.3 s per screen) when the Windows OCR engine works."""
    if str(CFG.get("ocr_engine", "windows")).lower() != "windows":
        return False
    try:
        from vision import winocr

        return winocr.available()
    except Exception:
        return False


def extract_text(frame: np.ndarray, languages: list[str] | None = None) -> str:
    """
    Run OCR and return all visible text as one cleaned string (lines joined by newlines).
    Uses Windows' built-in OCR when available (fast), else EasyOCR.

    Parameters:
        frame:     BGR numpy array.
        languages: optional language codes (default vision.ocr_languages; EasyOCR only).

    Returns: the text, or "" when there is no text or OCR is unavailable.
    """
    if frame is not None and _windows_engine():
        from vision import winocr

        text = winocr.extract_text(frame)
        if text:
            return "\n".join(_clean(line) for line in text.splitlines() if line.strip())
    fragments = extract_text_with_positions(frame, languages)
    if not fragments:
        return ""
    line_height = max(8, frame.shape[0] // 100)
    lines: list[list[str]] = []
    last_band = None
    for text, _conf, box in fragments:
        band = min(p[1] for p in box) // line_height
        if last_band is None or band != last_band:
            lines.append([])
            last_band = band
        lines[-1].append(text)
    return "\n".join(" ".join(parts) for parts in lines).strip()


def extract_from_region(frame: np.ndarray, x: int, y: int, width: int, height: int) -> str:
    """
    Crop a region of the frame and OCR only that part.

    Parameters:
        frame:              BGR array.
        x, y, width, height: region in frame pixel coordinates (clamped to the frame).

    Returns: the region's text ("" if the region is empty or has no text).
    """
    if frame is None:
        return ""
    frame_h, frame_w = frame.shape[:2]
    x0, y0 = max(0, int(x)), max(0, int(y))
    x1, y1 = min(frame_w, x0 + max(0, int(width))), min(frame_h, y0 + max(0, int(height)))
    if x1 <= x0 or y1 <= y0:
        return ""
    return extract_text(np.ascontiguousarray(frame[y0:y1, x0:x1]))


def is_text_present(frame: np.ndarray, keyword: str) -> bool:
    """True if `keyword` appears (case-insensitive) in the frame's OCR text."""
    needle = str(keyword or "").strip().lower()
    return bool(needle) and needle in extract_text(frame).lower()


def get_focused_window_text(frame: np.ndarray, fraction: float = 0.08) -> str:
    """
    OCR the top strip of the screen (title bar / tabs / address bar area).

    Parameters:
        frame:    BGR array.
        fraction: share of the screen height to read from the top (default 8%).

    Returns: the strip's text ("" if none). For the exact focused-window title on
    Windows, vision.capture.foreground_window_title() is faster and exact.
    """
    if frame is None:
        return ""
    height = max(1, int(frame.shape[0] * max(0.01, min(1.0, fraction))))
    return extract_from_region(frame, 0, 0, frame.shape[1], height)
