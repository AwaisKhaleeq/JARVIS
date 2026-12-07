"""
vision — PHASE 5: screen vision, fully local.

  capture.py    mss screen capture + OpenCV change detection + background capture loop
  ocr.py        easyocr text extraction (lazy-loaded, cached reader)
  describer.py  moondream2 scene description / visual Q&A via transformers (lazy-loaded)
  context.py    glue: turns OCR + description into a short "[Screen] ... [Visible text] ..."
                block for the JARVIS prompt, with caching, redaction and a private-window guard

Data flow
---------
  capture loop (daemon thread, every vision.capture_interval_seconds)
      -> detect_change() on a downscaled frame
      -> only on a real change, and only if the previous frame is done:
         context.update_screen_context(frame)   (worker thread)
             -> OCR (throttled)  -> describer (on demand / optional background)
             -> redact secrets   -> cache
  core/context.py reads context.get_screen_context(wait=False) for every prompt —
  it never waits for OCR or the model.

Cost when off: with vision.enabled: false nothing in this package is imported
(main.py, core/context.py and skills/screen_vision.py check the flag first).

Importing this package is cheap: heavy libraries (mss, cv2, easyocr, torch,
transformers) are imported inside the functions that need them.
"""

from __future__ import annotations

from skills._common import ConfigHolder

#: Shared access to the `vision:` section of config.yaml for every vision module.
CFG = ConfigHolder("vision")


def is_enabled() -> bool:
    """True if vision.enabled is true in config.yaml."""
    return bool(CFG.get("enabled", False))
