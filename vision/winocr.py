"""
vision/winocr.py — Windows' built-in OCR (Windows.Media.Ocr), the fast text reader.

On this laptop EasyOCR needs ~13 s of CPU per full screen; the OCR engine that
ships with Windows reads the same screen in well under a second and is used
first (vision.ocr_engine: windows). EasyOCR stays as the fallback when the
Windows engine or its language pack is missing.

Needs the winrt packages: winrt-runtime, winrt-Windows.Media.Ocr,
winrt-Windows.Graphics.Imaging, winrt-Windows.Storage.Streams,
winrt-Windows.Globalization, winrt-Windows.Foundation(.Collections).
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import numpy as np
from loguru import logger

# Load Python's onnxruntime BEFORE Windows OCR runs. Windows OCR loads Windows' own onnxruntime.dll; if
# Python's package (ChromaDB's memory embeddings, the wake word) loads its same-named DLL afterwards, the
# whole process crashes with an access violation (reproduced: OCR, then a ChromaDB add -> 0xC0000005).
try:
    import onnxruntime  # noqa: F401
except Exception:  # not installed: nothing to clash with
    pass

_ENGINE: Any = None
_ERROR: str | None = None
_LOCK = threading.Lock()
_RECOGNIZE = threading.Lock()  # the engine can't run two recognitions at once (background reader + WhatsApp collided)


def _engine() -> Any | None:
    """Create the Windows OCR engine once (user's languages, else English)."""
    global _ENGINE, _ERROR
    with _LOCK:
        if _ENGINE is not None or _ERROR is not None:
            return _ENGINE
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.media.ocr import OcrEngine

            engine = OcrEngine.try_create_from_user_profile_languages()
            if engine is None:
                engine = OcrEngine.try_create_from_language(Language("en-US"))
            if engine is None:
                raise RuntimeError("no OCR language pack installed (Settings > Time & language > Language)")
            _ENGINE = engine
            logger.info("Windows OCR ready ({})", engine.recognizer_language.language_tag)
        except Exception as exc:
            _ERROR = str(exc)
            logger.info("Windows OCR unavailable ({}); using EasyOCR", exc)
        return _ENGINE


def available() -> bool:
    """True if the Windows OCR engine can be used."""
    return _engine() is not None


def _bitmap(frame: np.ndarray) -> Any:
    """BGR/BGRA numpy frame -> Windows SoftwareBitmap (BGRA8)."""
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    if frame.ndim == 2:
        frame = np.stack([frame] * 3, axis=-1)
    if frame.shape[2] == 3:
        frame = np.concatenate([frame, np.full(frame.shape[:2] + (1,), 255, dtype=np.uint8)], axis=2)
    frame = np.ascontiguousarray(frame, dtype=np.uint8)
    writer = DataWriter()
    writer.write_bytes(frame.tobytes())
    height, width = frame.shape[:2]
    return SoftwareBitmap.create_copy_from_buffer(writer.detach_buffer(), BitmapPixelFormat.BGRA8, width, height)


def extract_lines(frame: np.ndarray) -> list[dict[str, Any]]:
    """
    Text lines with positions: [{"text", "x", "y", "w", "h", "words": [{"text", "x", "y", "w", "h"}]}]
    in `frame` pixel coordinates (used to click on text). [] if none or unavailable.
    """
    engine = _engine()
    if engine is None or frame is None:
        return []
    from winrt.windows.media.ocr import OcrEngine

    limit = int(OcrEngine.max_image_dimension)
    height, width = frame.shape[:2]
    step = int(np.ceil(max(height, width) / limit)) if max(height, width) > limit else 1
    small = frame[::step, ::step] if step > 1 else frame
    try:
        bitmap = _bitmap(small)

        async def run() -> Any:
            """recognize_async is a WinRT coroutine."""
            return await engine.recognize_async(bitmap)

        with _RECOGNIZE:  # one read at a time: "Another RecognizeAsync operation is already running"
            result = asyncio.run(run())
    except Exception as exc:
        logger.warning("Windows OCR failed: {}", exc)
        return []
    lines = []
    for line in result.lines:
        words = []
        for word in line.words:
            r = word.bounding_rect
            words.append({"text": word.text, "x": int(r.x * step), "y": int(r.y * step),
                          "w": int(r.width * step), "h": int(r.height * step)})
        if not words:
            continue
        x0, y0 = min(w["x"] for w in words), min(w["y"] for w in words)
        x1 = max(w["x"] + w["w"] for w in words)
        y1 = max(w["y"] + w["h"] for w in words)
        lines.append({"text": line.text, "x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0, "words": words})
    return lines


def extract_text(frame: np.ndarray) -> str:
    """Read all text on a BGR frame, line by line ('' if none or unavailable)."""
    engine = _engine()
    if engine is None or frame is None:
        return ""
    from winrt.windows.media.ocr import OcrEngine

    limit = int(OcrEngine.max_image_dimension)
    height, width = frame.shape[:2]
    if max(height, width) > limit:  # Windows OCR caps the image size
        step = int(np.ceil(max(height, width) / limit))
        frame = frame[::step, ::step]
    try:
        bitmap = _bitmap(frame)

        async def run() -> Any:
            """recognize_async is a WinRT coroutine."""
            return await engine.recognize_async(bitmap)

        with _RECOGNIZE:  # one read at a time: "Another RecognizeAsync operation is already running"
            result = asyncio.run(run())
        return "\n".join(line.text for line in result.lines).strip()
    except Exception as exc:
        logger.warning("Windows OCR failed: {}", exc)
        return ""
