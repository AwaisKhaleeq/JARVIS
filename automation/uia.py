"""
automation/uia.py — read and press an app's buttons through Windows UI Automation (accessibility).

Apps describe their controls to screen readers by name ("Voice call", "Video call", the chat
title...). Finding a button that way is instant and exact, needs no OCR or AI vision, and
keeps working when Gemini is overloaded. Used by automation/whatsapp.py; the vision path
stays as the fallback for apps that don't expose a control.
"""

from __future__ import annotations

import threading
from typing import Any

from loguru import logger

_local = threading.local()


def _uia() -> tuple[Any, Any]:
    """(IUIAutomation, the generated UIAutomationClient module) for this thread."""
    if getattr(_local, "uia", None) is None:
        import comtypes
        import comtypes.client

        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as UIA

        _local.uia = (comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation), UIA)
    return _local.uia


def row_after(hwnd: int, anchor: str) -> list[dict[str, Any]]:
    """
    The controls that follow the first button named `anchor` in its row (its next siblings), as
    [{name, element}]. FindFirst + a sibling walk takes a fraction of a second where scanning
    every button of a big app (WhatsApp: ~2,500) took seconds. [] if the anchor isn't there.
    """
    uia, UIA = _uia()
    root = uia.ElementFromHandle(hwnd)
    condition = uia.CreateAndCondition(
        uia.CreatePropertyCondition(UIA.UIA_ControlTypePropertyId, UIA.UIA_ButtonControlTypeId),
        uia.CreatePropertyConditionEx(UIA.UIA_NamePropertyId, anchor, UIA.PropertyConditionFlags_IgnoreCase))
    element = root.FindFirst(UIA.TreeScope_Descendants, condition)
    out: list[dict[str, Any]] = []
    walker = uia.ControlViewWalker
    while element is not None and len(out) < 12:
        try:
            element = walker.GetNextSiblingElement(element)
        except Exception:
            break
        if not element:
            break
        try:
            out.append({"name": str(element.CurrentName or ""), "element": element})
        except Exception:
            continue
    return out


def element_at(x: int, y: int) -> dict[str, Any]:
    """The control at screen point (x, y): {name, type (control type id), password}; {} if unknown."""
    try:
        uia, UIA = _uia()
        element = uia.ElementFromPoint(UIA.tagPOINT(int(x), int(y)))
        if not element:
            return {}
        return {"name": str(element.CurrentName or "")[:120], "type": int(element.CurrentControlType),
                "password": bool(element.CurrentIsPassword)}
    except Exception as exc:
        logger.debug("UI Automation element_at({}, {}) failed: {}", x, y, exc)
        return {}


def focused() -> dict[str, Any]:
    """The control that has keyboard focus: {name, type, password}; {} if unknown."""
    try:
        uia, _UIA = _uia()
        element = uia.GetFocusedElement()
        if not element:
            return {}
        return {"name": str(element.CurrentName or "")[:120], "type": int(element.CurrentControlType),
                "password": bool(element.CurrentIsPassword)}
    except Exception as exc:
        logger.debug("UI Automation focused() failed: {}", exc)
        return {}


def press(button: dict[str, Any]) -> bool:
    """Invoke a button (no mouse needed); falls back to clicking its centre. True if pressed."""
    uia, UIA = _uia()
    try:
        pattern = button["element"].GetCurrentPattern(UIA.UIA_InvokePatternId)
        if pattern:
            pattern.QueryInterface(UIA.IUIAutomationInvokePattern).Invoke()
            return True
    except Exception as exc:
        logger.debug("UIA invoke failed ({}); clicking instead", exc)
    try:
        import pyautogui

        rect = button["element"].CurrentBoundingRectangle
        pyautogui.click((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        return True
    except Exception as exc:
        logger.debug("Click failed: {}", exc)
        return False
