"""
skills/screen_vision.py — PHASE 5: screen vision tools for the brain.

The vision engine lives in the top-level `vision/` package (capture, OCR,
moondream2 describer, prompt context). This skill is the thin adapter that
lets the LLM use it on demand:

  vision_describe_screen   "What am I looking at?"       -> moondream2 (+ OCR text)
  vision_read_screen_text  "What does that error say?"   -> easyocr on the screen / a part of it
  vision_ask_about_screen  "Is there an error dialog?"   -> moondream2 visual Q&A

The automatic "[Screen] ... [Visible text] ..." block in every prompt is
added by core/context.py, not by this skill.

With vision.enabled: false this skill exposes no tools and imports nothing
from `vision/`. Every result passes the same privacy guard as the prompt
context (private-window check + secret redaction). Screenshots are never
sent anywhere; only the text answers reach the conversation.

TODO (Phase 6): proactive alerts (e.g. "a build failed" spotted on screen)
via the Discord notify() hook.
"""

from __future__ import annotations

from typing import Any, Callable

from loguru import logger

from core.config import Config
from core.logger import log_action
from skills._common import ErrorState, FunctionSpec, build_tools, p, safe_api
from skills.base import Skill, Tool

ERRORS = ErrorState()
_CONFIG: Config | None = None
_AREAS = ("full", "top", "bottom", "left", "right", "center")


def _cfg(key: str, default: Any = None) -> Any:
    """Read vision.<key> from the config given to the skill."""
    return _CONFIG.get(f"vision.{key}", default) if _CONFIG else default


def _msg(key: str, **values: Any) -> str:
    """Render messages.<key>."""
    template = _CONFIG.message(key) if _CONFIG else key
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template


def _api(default: Any):
    """safe_api for this module (all errors -> logged + recorded + default)."""
    return safe_api("Screen vision", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _frame() -> Any | None:
    """A fresh screen frame, or None (reason recorded) if private / unavailable."""
    from vision.capture import fresh_frame
    from vision.context import is_private_window

    if is_private_window():
        ERRORS.record(_msg("vision_private_window"))
        return None
    try:
        return fresh_frame()
    except Exception as exc:
        ERRORS.record(f"{_msg('vision_no_frame')} ({exc})")
        return None


def _redact(text: str) -> str:
    """Apply the same secret redaction as the prompt context."""
    from vision.context import _redact as redact

    return redact(text)


def _fast_mode() -> bool:
    """
    vision.describe_mode: "text" (default) answers from the screen text read by
    Windows OCR in ~0.3 s; "model" uses moondream2 (~1-2 minutes per look on this CPU).
    """
    return str(_cfg("describe_mode", "text")).lower() != "model"


def _ocr_text(frame: Any, area: str = "full") -> str:
    """OCR the whole frame or one area of it (redacted, truncated)."""
    from vision import ocr

    height, width = frame.shape[:2]
    regions = {
        "full": (0, 0, width, height),
        "top": (0, 0, width, height // 3),
        "bottom": (0, height * 2 // 3, width, height - height * 2 // 3),
        "left": (0, 0, width // 2, height),
        "right": (width // 2, 0, width - width // 2, height),
        "center": (width // 4, height // 4, width // 2, height // 2),
    }
    x, y, w, h = regions.get(area, regions["full"])
    if area == "full" and not ocr._windows_engine():
        # EasyOCR is slow (~13 s): reuse the background read. Windows OCR reads the full-resolution
        # screen in ~0.2 s, so it always reads fresh (the background copy is downscaled: "INV-" became "NV-").
        from vision.context import recent_ocr

        cached = recent_ocr()
        if cached is not None:
            return cached[:max(int(_cfg("max_ocr_chars", 300)) * 6, 1500)]
    text = ocr.extract_from_region(frame, x, y, w, h) if area != "full" else ocr.extract_text(frame)
    if not text and ocr.load_error():
        ERRORS.record(_msg("vision_component_off", component="OCR", reason=ocr.load_error()))
    limit = max(int(_cfg("max_ocr_chars", 300)) * 6, 1500)  # tool answers may be longer than the prompt block
    return _redact(text)[:limit]


# ---------------------------------------------------------------- tool functions
@_api(default=None)
def describe_screen(question: str | None = None) -> dict[str, Any] | None:
    """
    Describe what is on the screen right now ("What am I looking at?").

    Parameters:
        question: optional focus, e.g. "Describe the chart". Default: a brief description.

    Returns: {"description", "visible_text", "note"} — when the model is still
    loading (first use), description is None, visible_text carries the OCR
    result and note explains. None if vision is unavailable (reason recorded).
    """
    from vision import describer

    frame = _frame()
    if frame is None:
        return None
    note = None
    description = None
    if _fast_mode():  # read the screen instead of running the slow image model
        from vision.capture import foreground_window_title

        visible = _ocr_text(frame) if _cfg("ocr_enabled", True) else ""
        log_action("vision", "Described screen", model=False, ocr_chars=len(visible), mode="text")
        return {"description": None, "focused_window": _redact(foreground_window_title()),
                "visible_text": visible, "note": _msg("vision_text_mode")}
    if not _cfg("describer_enabled", True):
        note = _msg("vision_component_off", component="describer", reason="vision.describer_enabled is false")
    elif describer.load_error():
        note = _msg("vision_component_off", component="describer", reason=describer.load_error())
    elif not describer.is_model_loaded():
        describer.load_model_in_background()
        note = _msg("vision_loading_model") + " Here is the visible text meanwhile; ask again in a minute."
    else:
        description = describer.describe_screen(frame, question or describer.DEFAULT_PROMPT) or None
    visible = _ocr_text(frame) if _cfg("ocr_enabled", True) else ""
    log_action("vision", "Described screen", model=bool(description), ocr_chars=len(visible))
    return {"description": _redact(description) if description else None, "visible_text": visible, "note": note}


@_api(default="")
def read_screen_text(area: str = "full") -> str:
    """
    Read the text currently visible on screen with OCR ("What does that error say?").

    Parameters:
        area: "full" (default), "top", "bottom", "left", "right" or "center".

    Returns: the text (secrets redacted), "" if none or unavailable.
    """
    if not _cfg("ocr_enabled", True):
        ERRORS.record(_msg("vision_component_off", component="OCR", reason="vision.ocr_enabled is false"))
        return ""
    frame = _frame()
    if frame is None:
        return ""
    text = _ocr_text(frame, area if area in _AREAS else "full")
    log_action("vision", "Read screen text", area=area, chars=len(text))
    return text


@_api(default="")
def ask_about_screen(question: str) -> str:
    """
    Ask the local vision model a question about the screen ("Is there an error dialog?").

    Parameters:
        question: the question.

    Returns: the model's answer ("" + recorded reason if the model is unavailable or still loading).
    """
    from vision import describer

    frame = _frame()
    if frame is None:
        return ""
    if _fast_mode():  # answer from the screen text (the brain reads it); the image model is too slow on CPU
        from vision.capture import foreground_window_title

        text = _ocr_text(frame)
        log_action("vision", "Answered screen question", chars=len(text), mode="text")
        return (f"Focused window: {_redact(foreground_window_title())}\nScreen text:\n{text}\n"
                f"({_msg('vision_text_mode')} Answer the question '{question}' from this.)")
    if not _cfg("describer_enabled", True):
        ERRORS.record(_msg("vision_component_off", component="describer", reason="vision.describer_enabled is false"))
        return ""
    if describer.load_error():
        ERRORS.record(_msg("vision_component_off", component="describer", reason=describer.load_error()))
        return ""
    if not describer.is_model_loaded():
        describer.load_model_in_background()
        ERRORS.record(_msg("vision_loading_model") + " Try vision_read_screen_text meanwhile, or ask again in a minute.")
        return ""
    answer = _redact(describer.answer_question(frame, question))
    log_action("vision", "Answered screen question", chars=len(answer))
    return answer


SKILL_SPECS: list[FunctionSpec] = [
    FunctionSpec("vision_describe_screen", describe_screen,
                 "Look at the user's screen right now and describe it (local vision model + OCR). Use for "
                 "'what am I looking at?', 'what's on my screen?'.",
                 {"question": p("string", "Optional focus for the description")}),
    FunctionSpec("vision_read_screen_text", read_screen_text,
                 "Read the text visible on the user's screen (OCR). Use for 'what does that error say?', "
                 "'read this to me'.",
                 {"area": p("string", "Part of the screen to read", enum=list(_AREAS))}),
    FunctionSpec("vision_ask_about_screen", ask_about_screen,
                 "Ask the local vision model a specific question about what is on the screen.",
                 {"question": p("string", "Question about the screen")}, ("question",)),
]

#: {tool_name: function}
SKILLS: dict[str, Callable[..., Any]] = {s.name: s.func for s in SKILL_SPECS}

PROMPT_GUIDE = ("Screen vision tools (vision_*): describe the user's screen, read its text (OCR), or answer a "
                "question about it — all processed locally. Any 'Screen context' block below comes from the "
                "same local OCR; use it when the user refers to 'this', 'that error' or 'my screen'.")


class ScreenVisionSkill(Skill):
    """On-demand screen description / OCR / visual Q&A tools."""

    name = "screen_vision"
    description = "Screen vision: describe the screen, read on-screen text, visual Q&A (local)"
    phase = 5

    def __init__(self, config: Config) -> None:
        """Remember the config; configure the vision package only when vision is enabled."""
        super().__init__(config)
        global _CONFIG
        _CONFIG = config
        if config.get("vision.enabled", False):
            from vision import CFG

            CFG.configure(config)

    def _enabled(self) -> bool:
        """True if vision.enabled is set."""
        return bool(self.config.get("vision.enabled", False))

    async def setup(self) -> None:
        """Nothing to load — capture is started by main.py and models load lazily."""
        if not self._enabled():
            logger.info(_msg("vision_disabled"))

    def tools(self) -> list[Tool]:
        """The three vision tools — none when vision is disabled."""
        if not self._enabled():
            return []
        return build_tools(SKILL_SPECS, ERRORS, "screen_vision")

    def prompt_guide(self) -> str | None:
        """One-line description for the system prompt (only when vision is enabled)."""
        return PROMPT_GUIDE if self._enabled() else None


__all__ = ["SKILLS", "SKILL_SPECS", "ScreenVisionSkill"]
