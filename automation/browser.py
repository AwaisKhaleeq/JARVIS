"""
automation/browser.py — open URLs, web searches and tabs in the configured browser.

The browser is automation.browser in config.yaml ("chrome" by default) and is
resolved like any app (automation/apps.py). If it isn't installed, the Windows
default browser is used instead (os.startfile). Several URLs passed to one
browser launch open as tabs of the same window.
"""

from __future__ import annotations

import os
import subprocess
from typing import Any
from urllib.parse import quote_plus, urlparse

from automation import CFG, ERRORS, apps
from core.logger import log_action
from skills._common import safe_api


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("Browser", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


def _normalise(url: str) -> str:
    """Add https:// to bare domains ("github.com" -> "https://github.com")."""
    text = str(url).strip()
    parsed = urlparse(text)
    return text if parsed.scheme in ("http", "https", "file") else f"https://{text}"


def _launch(urls: list[str], browser: str | None) -> dict[str, Any]:
    """Open URLs in `browser` (or automation.browser); fall back to the system default browser."""
    name = browser or str(CFG.get("browser") or "chrome")
    path = apps.get_app_path(name)
    if path:
        subprocess.Popen([path, *urls], close_fds=True,
                         creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"browser": name, "urls": urls}
    for url in urls:
        os.startfile(url)  # Windows default browser
    return {"browser": "system default", "urls": urls}


@_api(default=None)
def open_url(url: str, browser: str | None = None) -> dict[str, Any] | None:
    """
    Open one URL.

    Parameters:
        url:     "https://github.com" or a bare domain like "github.com".
        browser: optional app name ("chrome", "edge"); default automation.browser.

    Returns: {"browser", "urls"} or None on error.
    """
    result = _launch([_normalise(url)], browser)
    log_action("automation", "Opened URL", url=url, browser=result["browser"])
    return result


@_api(default=None)
def search_web(query: str, browser: str | None = None) -> dict[str, Any] | None:
    """
    Open a Google search for `query` in the browser.

    Returns: {"browser", "urls", "query"} or None on error.
    """
    url = f"https://www.google.com/search?q={quote_plus(str(query))}"
    result = _launch([url], browser)
    log_action("automation", "Web search", query=query)
    return {**result, "query": query}


@_api(default=None)
def open_multiple_urls(urls: list[str], browser: str | None = None) -> dict[str, Any] | None:
    """
    Open several URLs as tabs in one browser window.

    Parameters:
        urls:    list of URLs / bare domains.
        browser: optional app name; default automation.browser.

    Returns: {"browser", "urls"} or None on error.
    """
    cleaned = [_normalise(u) for u in urls or [] if str(u).strip()]
    if not cleaned:
        ERRORS.record("No URLs given.")
        return None
    result = _launch(cleaned, browser)
    log_action("automation", "Opened tabs", count=len(cleaned), browser=result["browser"])
    return result


@_api(default=None)
def close_tab(title: str = "", browser: str | None = None) -> dict[str, Any] | None:
    """
    Close ONE browser tab with Ctrl+W (reliable, unlike clicking a tab's tiny x). Ctrl+Shift+T
    reopens it, so no confirmation is needed.

    Parameters:
        title:   words from the tab's title ("Tasks", "Netflix"); empty = the tab in front.
                 A tab that isn't in front is found with the browser's tab search (Ctrl+Shift+A).
        browser: optional app name; default automation.browser.

    Returns: {"closed", "now_showing"} (window titles before/after), or None (reason recorded).
    """
    import time

    import pyautogui
    import win32gui

    from automation import msg
    from automation.system import _paste

    name = browser or str(CFG.get("browser") or "chrome")
    if not apps.is_app_running(name) or not apps.focus_app(name):
        ERRORS.record(msg("browser_not_open", browser=name))
        return None
    time.sleep(0.4)

    def front() -> str:
        return win32gui.GetWindowText(win32gui.GetForegroundWindow())

    want = str(title or "").strip().lower()
    if want and want not in front().lower():
        pyautogui.hotkey("ctrl", "shift", "a")  # tab search (Chrome and Edge)
        time.sleep(0.7)
        _paste(str(title))
        time.sleep(0.7)
        pyautogui.press("enter")
        time.sleep(0.7)
        if want not in front().lower():
            pyautogui.press("esc")
            ERRORS.record(msg("tab_not_found", title=title, browser=name))
            return None
    closing = front()
    pyautogui.hotkey("ctrl", "w")
    time.sleep(0.6)
    log_action("automation", "Closed tab", title=closing[:80])
    return {"closed": closing, "now_showing": front()}


@_api(default=None)
def close_browser(browser: str | None = None, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Close the browser gracefully (asks for confirmation first — tabs may hold unsaved work).

    Parameters:
        browser:   optional app name; default automation.browser.
        confirmed: must be True to actually close (see automation/apps.py close_app).
    """
    return apps.close_app(browser or str(CFG.get("browser") or "chrome"), confirmed=confirmed)
