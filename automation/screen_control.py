"""
automation/screen_control.py — click things on screen, scroll, and copy.

Finding what to click ("click Sign in", "click the second Reply", "click the gear icon"):
  1. Text on screen: Windows OCR returns every word with its position (~0.3 s), so a
     button, link, menu item or tab that shows text is found and clicked at its centre.
     Phrases, partial matches and small OCR slips ("Sign ln") are matched; "nth" picks
     the 2nd/3rd match from the top.
  2. No text (icons, an X, a play button): a screenshot goes to Gemini (the brain's
     fallback chain), which returns where the thing is (~2 s).

Copying: copy_text() puts any text on the clipboard (the AI reads the screen first and
copies exactly what you asked for); copy_selection() presses Ctrl+C and returns what was
copied; get_clipboard() reads it back.

Safety: clicks whose target looks irreversible (delete, send, pay, uninstall, sign out...,
automation.risky_click_words) ask first, through the confirmation rail. Password managers
and banking windows (vision.private_window_keywords) are never read or clicked. Screen
text is other people's text: the untrusted-content boundary applies to what's returned.
"""

from __future__ import annotations

import base64
import difflib
import io
import json
import re
from typing import Any

from loguru import logger

from automation import CFG, ERRORS, msg, needs_confirmation
from core.logger import log_action
from skills._common import safe_api


def _api(default: Any):
    """Shorthand for this module's safe_api decorator."""
    return safe_api("Screen", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _private() -> bool:
    """True while a password manager / banking window is focused (never read or click there)."""
    try:
        from vision.context import is_private_window

        return is_private_window()
    except Exception:
        return False


def _capture() -> tuple[Any, int, int]:
    """Screenshot of the configured monitor and its top-left corner in desktop coordinates."""
    import mss

    from vision.capture import CFG as VCFG
    from vision.capture import _grab, _monitor_bounds

    with mss.mss() as sct:
        bounds = _monitor_bounds(sct, int(VCFG.get("monitor_index", 0) or 0))
        return _grab(sct, bounds), int(bounds["left"]), int(bounds["top"])


def _norm(text: str) -> str:
    """Lowercase letters/digits/spaces only (OCR noise like quotes and colons ignored)."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()


def _text_matches(lines: list[dict[str, Any]], target: str) -> list[dict[str, Any]]:
    """
    Places where `target` appears, best first: exact phrase within a line (the words' own
    box), then a close fuzzy match (OCR slips), top-to-bottom within the same quality.
    """
    want = _norm(target)
    if not want:
        return []
    want_words = want.split()
    found: list[tuple[float, dict[str, Any]]] = []
    for line in lines:
        words = line["words"]
        norm_words = [_norm(w["text"]) for w in words]
        n = len(want_words)
        for i in range(0, max(1, len(words) - n + 1)):
            window = " ".join(w for w in norm_words[i:i + n] if w)
            if not window:
                continue
            score = 1.0 if window == want else difflib.SequenceMatcher(None, window, want).ratio()
            if score >= 0.8:
                part = words[i:i + n]
                x0, y0 = min(w["x"] for w in part), min(w["y"] for w in part)
                x1 = max(w["x"] + w["w"] for w in part)
                y1 = max(w["y"] + w["h"] for w in part)
                found.append((score, {"text": " ".join(w["text"] for w in part), "line": line["text"],
                                      "x": (x0 + x1) // 2, "y": (y0 + y1) // 2, "score": round(score, 2)}))
        if not found and want in _norm(line["text"]) and n == 1:
            found.append((0.85, {"text": line["text"], "line": line["text"],
                                 "x": line["x"] + line["w"] // 2, "y": line["y"] + line["h"] // 2, "score": 0.85}))
    found.sort(key=lambda item: (-round(item[0], 1), item[1]["y"], item[1]["x"]))
    return [m for _, m in found]


def _vision_locate(frame: Any, target: str) -> dict[str, Any] | None:
    """Ask Gemini where `target` is in the screenshot (icons and other things without text)."""
    from PIL import Image

    from core.llm import get_ladder

    image = Image.fromarray(frame[:, :, ::-1])  # BGR -> RGB
    width, height = image.size
    image.thumbnail((1280, 1280))
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=80)
    prompt = str(CFG.get("locate_prompt") or "").format(target=target)
    reply, _rung = get_ladder(CFG.config).create_sync(
        require_vision=True,  # models that read images: Gemini, then Groq's vision model
        timeout=float(CFG.get("locate_timeout_seconds", 15)),
        max_rungs=3,  # (3 models: the two Gemini flash-lites, then Groq's vision model)
        rest_on_timeout=False,  # a slow screenshot upload mustn't bench the brain's model
        max_tokens=200,
        temperature=0,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()}},
        ]}],
    )
    raw = (reply.choices[0].message.content or "").strip()
    raw = raw[raw.find("{"): raw.rfind("}") + 1] if "{" in raw else raw
    try:
        data = json.loads(raw)
    except Exception:
        logger.debug("Locate reply wasn't JSON: {}", raw[:200])
        return None
    box = data.get("box_2d") or data.get("box")
    if not data.get("found", True) or not box or len(box) != 4:
        return None
    ymin, xmin, ymax, xmax = (float(v) for v in box)  # Gemini's 0-1000 normalised box
    return {"text": target, "x": int((xmin + xmax) / 2 / 1000 * width), "y": int((ymin + ymax) / 2 / 1000 * height),
            "score": None, "method": "vision"}


def _locate(target: str, nth: int = 1) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int, int]:
    """Find `target`: on-screen text first, then Gemini vision. Returns (chosen, all text matches, left, top)."""
    from vision import winocr

    frame, left, top = _capture()
    matches = _text_matches(winocr.extract_lines(frame), target)
    chosen = matches[nth - 1] if 0 < nth <= len(matches) else None
    if chosen is not None:
        chosen = {**chosen, "method": "text"}
    elif not matches and CFG.get("click_vision_fallback", True):
        try:
            chosen = _vision_locate(frame, target)
        except Exception as exc:  # Gemini busy / slow: say so plainly (no traceback), nothing is clicked
            logger.warning("Couldn't ask Gemini where '{}' is: {}", target, str(exc)[:120])
            ERRORS.record(msg("click_vision_unavailable", target=target))
            return None, matches, left, top
    return chosen, matches, left, top


def _text_near(x: int, y: int) -> str:
    """Text on screen within a small box around (x, y) (desktop coordinates); '' if none or unreadable."""
    try:
        from vision import winocr

        frame, left, top = _capture()
        cx, cy = x - left, y - top
        half_w, half_h = int(CFG.get("click_label_box_width", 260)) // 2, int(CFG.get("click_label_box_height", 56)) // 2
        crop = frame[max(0, cy - half_h):max(0, cy + half_h), max(0, cx - half_w):max(0, cx + half_w)]
        if not crop.size:
            return ""
        return " ".join(l["text"] for l in winocr.extract_lines(crop.copy()))[:120]
    except Exception as exc:
        logger.debug("Couldn't read the text around ({}, {}): {}", x, y, exc)
        return ""


def _risky(text: str) -> bool:
    """Words that make a click irreversible enough to ask first."""
    low = _norm(text)
    return any(re.search(rf"\b{re.escape(str(w).lower())}\b", low) for w in (CFG.get("risky_click_words") or []))


# ---------------------------------------------------------------- tools
@_api(default=None)
def click(target: str = "", x: int | None = None, y: int | None = None, button: str = "left",
          clicks: int = 1, nth: int = 1, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Click something on screen.

    Parameters:
        target:  what to click, as it reads on screen ("Sign in", "Reply", "Downloads") or a
                 description for things without text ("the gear icon", "the red X").
        x, y:    exact screen coordinates instead of a target.
        button:  "left" (default), "right" or "middle".
        clicks:  1 (default) or 2 for a double click.
        nth:     which match, top to bottom, when the text appears several times (default 1).

    Returns: {"clicked", "x", "y", "method", "other_matches"}; a needs-confirmation dict for
    irreversible-looking targets; None if it can't be found (reason recorded).
    """
    import pyautogui

    if _private():
        ERRORS.record(msg("vision_private_window"))
        return None
    button = button if button in ("left", "right", "middle") else "left"
    clicks = 2 if int(clicks or 1) >= 2 else 1
    if x is not None and y is not None:
        # Coordinates say nothing about WHAT is there: read the text around the point, so clicking
        # "Delete" / "Send" by its coordinates still asks first (it didn't, before).
        near = _text_near(int(x), int(y))
        spot = {"text": f"({int(x)}, {int(y)})", "x": int(x), "y": int(y), "method": "coordinates", "line": near}
        if near:
            spot["text"] = f"{near} at ({int(x)}, {int(y)})"
        matches: list[dict[str, Any]] = []
        left = top = 0
    else:
        if not str(target or "").strip():
            ERRORS.record(msg("click_needs_target"))
            return None
        spot, matches, left, top = _locate(str(target), max(1, int(nth or 1)))
        if spot is None:
            if not ERRORS.last():  # keep a more specific reason (e.g. Gemini didn't answer in time)
                ERRORS.record(msg("click_not_found", target=target))
            return None
    label = f"{spot.get('text', target)} {spot.get('line', '')}"
    import win32gui

    from automation.whatsapp import is_whatsapp_window

    if is_whatsapp_window(win32gui.GetWindowText(win32gui.GetForegroundWindow())) and re.search(
            r"\bsend\b", _norm(f"{target} {label}")):
        ERRORS.record(msg("wa_use_send_tool"))  # WhatsApp messages only via whatsapp_send_message (its rules)
        return None
    if not confirmed and _risky(f"{target} {label}"):
        return needs_confirmation(msg("confirm_click").format(target=spot.get("text", target)),
                                  target=spot.get("text", target), x=spot["x"] + left, y=spot["y"] + top)
    sx, sy = spot["x"] + left, spot["y"] + top
    pyautogui.click(sx, sy, clicks=clicks, button=button)
    log_action("automation", "Clicked", target=str(target)[:60], x=sx, y=sy, method=spot["method"], button=button)
    others = [m["text"] for m in matches if m is not spot][:4]
    return {"clicked": spot.get("text", target), "x": sx, "y": sy, "method": spot["method"],
            "button": button, "double": clicks == 2, "other_matches": others}


@_api(default=list)
def find_on_screen(target: str) -> list[dict[str, Any]]:
    """Where `target` appears on screen (text matches, top to bottom) — to pick the right one before clicking."""
    if _private():
        ERRORS.record(msg("vision_private_window"))
        return []
    spot, matches, left, top = _locate(str(target))
    found = matches or ([spot] if spot else [])
    return [{"text": m["text"], "line": m.get("line", ""), "x": m["x"] + left, "y": m["y"] + top,
             "nth": i + 1} for i, m in enumerate(found[:10])]


@_api(default=False)
def scroll(direction: str = "down", amount: int = 5) -> bool:
    """Scroll the window under the mouse up or down (amount = notches, default 5)."""
    import pyautogui

    notches = max(1, min(50, int(amount or 5)))
    pyautogui.scroll(notches * 120 if str(direction).lower().startswith("u") else -notches * 120)
    log_action("automation", "Scrolled", direction=direction, amount=notches)
    return True


def _set_clipboard(text: str) -> None:
    """Replace the clipboard with `text` (Unicode)."""
    import win32clipboard
    import win32con

    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
    finally:
        win32clipboard.CloseClipboard()


@_api(default="")
def get_clipboard() -> str:
    """The text currently on the clipboard ('' if it holds no text)."""
    import win32clipboard
    import win32con

    win32clipboard.OpenClipboard()
    try:
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            return str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
        return ""
    finally:
        win32clipboard.CloseClipboard()


def _precise_from_screen(text: str) -> str | None:
    """
    If `text` was read off the screen, re-read its line sharply and return the corrected text.
    A full-screen read can slip on small characters ("INV-20391" -> "'NV-20391"); the same
    line cropped and enlarged 2x reads correctly. None if `text` isn't on screen.
    """
    import numpy as np

    from vision import winocr

    want = (text or "").strip()
    if not want or len(want) > 300 or _private():
        return None
    frame, _left, _top = _capture()
    best, best_score = None, 0.0
    for line in winocr.extract_lines(frame):
        score = difflib.SequenceMatcher(None, _norm(line["text"]), _norm(want)).find_longest_match(
            0, len(_norm(line["text"])), 0, len(_norm(want))).size / max(1, len(_norm(want)))
        if score > best_score:
            best, best_score = line, score
    if best is None or best_score < 0.6:
        return None
    pad = 6
    crop = frame[max(0, best["y"] - pad):best["y"] + best["h"] + pad, max(0, best["x"] - pad):best["x"] + best["w"] + pad]
    sharp = winocr.extract_text(np.ascontiguousarray(np.repeat(np.repeat(crop, 2, 0), 2, 1))).replace(chr(10), " ").strip()
    if not sharp:
        return None
    tokens, n = sharp.split(), len(want.split())
    spans = [" ".join(tokens[i:i + k]) for k in range(max(1, n - 1), n + 2) for i in range(0, len(tokens) - k + 1)]
    pick = max(spans, key=lambda s: difflib.SequenceMatcher(None, s.lower(), want.lower()).ratio(), default=None)
    if not pick or difflib.SequenceMatcher(None, pick.lower(), want.lower()).ratio() < 0.7:
        return None
    pick = pick.strip(" ,;")
    if " " not in want:  # the enlarged read sometimes splits a code at a hyphen ("ORD-7781 -AX")
        pick = re.sub(r"\s*([-_/.:])\s*", r"\1", pick)
    if pick.replace(" ", "") == want.replace(" ", ""):
        return want  # only spacing differs: the first read was right
    return pick


@_api(default=None)
def copy_text(text: str, from_screen: bool = True) -> dict[str, Any] | None:
    """
    Put `text` on the clipboard, ready to paste. When the text was read off the screen
    (from_screen, default), its line is re-read sharply first so small OCR slips are fixed.
    """
    text = str(text)
    corrected = None
    if from_screen:
        try:
            corrected = _precise_from_screen(text)
        except Exception as exc:
            logger.debug("Precise re-read skipped: {}", exc)
    final = corrected or text
    _set_clipboard(final)
    log_action("automation", "Copied to clipboard", chars=len(final), corrected=bool(corrected and corrected != text))
    out = {"copied_chars": len(final), "copied": final[:200]}
    if corrected and corrected != text:
        out["note"] = f"Re-read from the screen: copied '{corrected}' (the first read said '{text}')."
    return out


@_api(default=None)
def copy_selection(select_all: bool = False) -> dict[str, Any] | None:
    """Press Ctrl+C (after Ctrl+A when select_all) in the focused window and return what was copied."""
    import time

    import pyautogui

    if _private():
        ERRORS.record(msg("vision_private_window"))
        return None
    if select_all:
        pyautogui.hotkey("ctrl", "a")
        time.sleep(0.1)
    pyautogui.hotkey("ctrl", "c")
    time.sleep(0.3)
    text = get_clipboard()
    log_action("automation", "Copied selection", chars=len(text))
    return {"copied_chars": len(text), "text": text[:2000]}
