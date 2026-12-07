"""
automation/apps.py — find, launch, close, focus and minimise Windows applications.

Name resolution (config.yaml automation.apps; nothing hardcoded here):
  "vs code" / "vscode" / "code"  ->  the `code` entry (via its aliases)
  then, for that entry's exe (e.g. Code.exe):
    1. PATH (shutil.which)
    2. the Windows "App Paths" registry (HKCU, HKLM) — where Chrome, Edge etc. register
    3. the entry's `paths` (environment variables and * globs, newest match first)
    4. `fallback_exe` (e.g. powershell.exe when pwsh.exe isn't installed)
  launching additionally tries:
    5. the entry's `protocol` (e.g. "spotify:")
    6. a Microsoft Store app with `store_name` (shell:AppsFolder\\<AppID>)
Unknown names are tried as an executable (e.g. "mspaint") via PATH / App Paths.

Closing is graceful: each of the app's top-level windows receives WM_CLOSE (like
clicking X, so apps can ask to save). Only with force=True are processes still
running afterwards terminated. Closing requires confirmed=True when
automation.confirm_before_closing_apps is on, and apps in automation.never_close
(explorer — the Windows shell) are never closed.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from loguru import logger

from automation import CFG, ERRORS, confirmation_required, msg, needs_confirmation
from core.logger import log_action
from skills._common import safe_api

_store_cache: dict[str, str | None] = {}


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("Apps", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


# ---------------------------------------------------------------- lookup
def _specs() -> dict[str, dict[str, Any]]:
    """automation.apps from config.yaml."""
    return {str(k).lower(): (v or {}) for k, v in (CFG.get("apps") or {}).items()}


def canonical_name(app_name: str) -> str | None:
    """Map a spoken name ('VS Code', 'the chrome app') to an automation.apps key, or None."""
    cleaned = re.sub(r"^(the|my)\s+", "", str(app_name or "").strip().lower())
    cleaned = re.sub(r"\s+(app|application|program)$", "", cleaned).strip()
    cleaned = cleaned[:-4] if cleaned.endswith(".exe") else cleaned
    for name, spec in _specs().items():
        exe = str(spec.get("exe", "")).lower().removesuffix(".exe")
        if cleaned in (name, exe) or cleaned in [str(a).lower() for a in spec.get("aliases", []) or []]:
            return name
    return None


def _registry_app_path(exe: str) -> str | None:
    """Look an exe up under ...\\CurrentVersion\\App Paths (HKCU then HKLM)."""
    if sys.platform != "win32":
        return None
    import winreg

    key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_path) as key:
                value, _ = winreg.QueryValueEx(key, "")
                value = os.path.expandvars(str(value).strip('"'))
                if value and os.path.isfile(value):
                    return value
        except OSError:
            continue
    return None


def _candidate_paths(patterns: list[str]) -> list[str]:
    """Expand env vars and globs in configured paths; newest match first."""
    found: list[str] = []
    for pattern in patterns or []:
        expanded = os.path.expandvars(str(pattern))
        matches = sorted(glob.glob(expanded), key=lambda p: os.path.getmtime(p), reverse=True) if "*" in expanded \
            else ([expanded] if os.path.isfile(expanded) else [])
        found.extend(m for m in matches if os.path.isfile(m))
    return found


def _resolve_exe(exe: str) -> str | None:
    """PATH, then App Paths registry."""
    return shutil.which(exe) or _registry_app_path(exe)


@_api(default=None)
def get_app_path(app_name: str) -> str | None:
    """
    Return the resolved executable path for an app, or None if it isn't installed.

    Parameters:
        app_name: a name or alias from automation.apps ("chrome", "vs code"), or any exe name.
    """
    name = canonical_name(app_name)
    if name is None:
        raw = str(app_name).strip()
        exe = raw if raw.lower().endswith(".exe") else f"{raw}.exe"
        return _resolve_exe(exe)
    spec = _specs()[name]
    exe = str(spec.get("exe") or f"{name}.exe")
    path = _resolve_exe(exe)
    if path:
        return path
    candidates = _candidate_paths(spec.get("paths") or [])
    if candidates:
        return candidates[0]
    if spec.get("fallback_exe"):
        return _resolve_exe(str(spec["fallback_exe"]))
    return None


def _store_app_id(store_name: str) -> str | None:
    """AppUserModelID of a Microsoft Store app by its Start-menu name (cached; '' -> None)."""
    if store_name in _store_cache:
        return _store_cache[store_name]
    app_id = None
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-StartApps | Where-Object {{ $_.Name -eq '{store_name.replace(chr(39), '')}' }} | "
             "Select-Object -First 1).AppID"],
            capture_output=True, text=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        app_id = out.stdout.strip() or None
    except Exception as exc:
        logger.debug("Get-StartApps lookup for {} failed: {}", store_name, exc)
    _store_cache[store_name] = app_id
    return app_id


def _process_names(app_name: str) -> set[str]:
    """Lower-case process names that belong to an app."""
    name = canonical_name(app_name)
    if name is None:
        raw = str(app_name).strip().lower()
        return {raw if raw.endswith(".exe") else f"{raw}.exe"}
    spec = _specs()[name]
    names = {str(spec.get("exe") or f"{name}.exe").lower()}
    if spec.get("fallback_exe"):
        names.add(str(spec["fallback_exe"]).lower())
    return names


def _processes(app_name: str) -> list[Any]:
    """Running psutil.Process objects for an app."""
    import psutil

    wanted = _process_names(app_name)
    result = []
    for proc in psutil.process_iter(["name", "pid"]):
        try:
            if (proc.info.get("name") or "").lower() in wanted:
                result.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return result


def _windows(pids: set[int] | None = None) -> list[tuple[int, int, str]]:
    """Visible, titled top-level windows as (hwnd, pid, title); optionally only for `pids`."""
    import win32con
    import win32gui
    import win32process

    found: list[tuple[int, int, str]] = []

    def callback(hwnd: int, _: Any) -> bool:
        """Collect app windows (skip tool windows and owned popups)."""
        if not win32gui.IsWindowVisible(hwnd) or win32gui.GetWindow(hwnd, win32con.GW_OWNER):
            return True
        title = win32gui.GetWindowText(hwnd)
        if not title or win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
            return True
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pids is None or pid in pids:
            found.append((hwnd, pid, title))
        return True

    win32gui.EnumWindows(callback, None)
    return found


# ---------------------------------------------------------------- actions
def _find_shortcut(app_name: str) -> str | None:
    """
    A .lnk / .url shortcut named like `app_name` on your desktop (OneDrive and Public too) or in
    the Start menu (yours and all users'), best match first; None if there's none.
    """
    import difflib
    from pathlib import Path

    want = re.sub(r"[^a-z0-9 ]", "", str(app_name).lower()).strip()
    if len(want) < 3:
        return None
    env = os.environ
    desktops = [Path(env.get("USERPROFILE", "")) / "Desktop", Path(env.get("USERPROFILE", "")) / "OneDrive" / "Desktop",
                Path(env.get("PUBLIC", r"C:\Users\Public")) / "Desktop"]
    menus = [Path(env.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
             Path(env.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft/Windows/Start Menu/Programs"]
    best, best_score = None, 0.0
    for folder, recursive in [*((d, False) for d in desktops), *((m, True) for m in menus)]:
        if not folder.is_dir():
            continue
        for item in (folder.rglob("*") if recursive else folder.iterdir()):
            if item.suffix.lower() not in (".lnk", ".url"):
                continue
            stem = re.sub(r"[^a-z0-9 ]", "", item.stem.lower()).strip()
            if "uninstall" in stem:
                continue
            score = 1.0 if stem == want else (0.9 if want in stem.split(" - ")[0] or stem.startswith(want)
                                               else difflib.SequenceMatcher(None, stem, want).ratio())
            if score > best_score:
                best, best_score = str(item), score
    return best if best_score >= 0.85 else None


def _is_console_program(path: str) -> bool:
    """True for console-subsystem .exe files (cmd, powershell, python ...), read from the PE header."""
    try:
        with open(path, "rb") as f:
            header = f.read(4096)
        if header[:2] != b"MZ":
            return False
        pe = int.from_bytes(header[0x3C:0x40], "little")
        if header[pe:pe + 4] != b"PE\0\0":
            return False
        subsystem = int.from_bytes(header[pe + 24 + 68:pe + 24 + 70], "little")
        return subsystem == 3  # IMAGE_SUBSYSTEM_WINDOWS_CUI
    except Exception:
        return False


@_api(default=None)
def launch_app(app_name: str) -> dict[str, Any] | None:
    """
    Launch an application.

    Parameters:
        app_name: "chrome", "vs code", "spotify", "discord", "slack", "notepad", "explorer",
                  "terminal"/"powershell", any alias from config, or an exe name.

    Returns: {"app", "launched_via": "exe" | "protocol" | "store", "target", "already_running"}
    or None if the app can't be found (reason recorded).
    """
    name = canonical_name(app_name) or str(app_name).strip()
    spec = _specs().get(name, {})
    already = bool(_processes(name))
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    path = get_app_path(name)
    if path:
        if _is_console_program(path):
            # Command Prompt / PowerShell: a detached console program has NO window. Give it its own.
            subprocess.Popen([path], creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10),
                             close_fds=True, cwd=os.path.expanduser("~"))
        else:
            subprocess.Popen([path], creationflags=flags, close_fds=True, cwd=os.path.dirname(path) or None,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        via, target = "exe", path
    elif spec.get("protocol"):
        os.startfile(str(spec["protocol"]))  # e.g. "spotify:" — opens the Store/desktop app
        via, target = "protocol", str(spec["protocol"])
    elif spec.get("store_name") and _store_app_id(str(spec["store_name"])):
        app_id = _store_app_id(str(spec["store_name"]))
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{app_id}"], creationflags=flags)
        via, target = "store", app_id
    elif spec.get("url"):
        # A website rather than an installed app (Netflix, YouTube...): open it in the browser.
        from automation import browser

        opened = browser.open_url(str(spec["url"]))
        if opened is None:
            return None
        via, target = "url", str(spec["url"])
    elif (shortcut := _find_shortcut(str(app_name))) is not None:
        # Desktop / Start-menu shortcut: also how Chrome web apps (Google Classroom...) are installed,
        # and the shortcut opens them in the right Chrome profile.
        os.startfile(shortcut)  # noqa: S606 — a shortcut the user installed
        via, target = "shortcut", shortcut
    else:
        ERRORS.record(msg("app_not_found", app=app_name))
        return None
    log_action("automation", "Launched app", app=name, via=via)
    return {"app": name, "launched_via": via, "target": target, "already_running": already}


@_api(default=None)
def close_app(app_name: str, confirmed: bool = False, force: bool = False) -> dict[str, Any] | None:
    """
    Close an application gracefully (WM_CLOSE to its windows, like clicking X).

    Parameters:
        app_name:  app name/alias.
        confirmed: must be True when automation.confirm_before_closing_apps is on — otherwise a
                   {"needs_confirmation": True, "message": ...} result is returned and nothing closes.
        force:     terminate processes that are still running after the grace period.

    Returns: {"app", "closed_windows", "still_running", "forced"} or a needs-confirmation dict;
    None on error.
    """
    name = canonical_name(app_name) or str(app_name).strip().lower()
    if name in [str(n).lower() for n in (CFG.get("never_close") or [])]:
        ERRORS.record(f"'{name}' is protected (automation.never_close) and will not be closed.")
        return None
    procs = _processes(name)
    if not procs:
        return {"app": name, "closed_windows": 0, "still_running": 0, "forced": False, "note": "not running"}
    if confirmation_required("apps") and not confirmed:
        return needs_confirmation(msg("confirm_close_apps", apps=name), app=name)
    import win32con
    import win32gui

    pids = {p.pid for p in procs}
    windows = _windows(pids)
    for hwnd, _pid, _title in windows:
        try:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        except Exception as exc:
            logger.debug("WM_CLOSE failed for {}: {}", hwnd, exc)
    deadline = time.monotonic() + float(CFG.get("close_timeout_seconds", 8))
    while time.monotonic() < deadline and _processes(name):
        time.sleep(0.25)
    remaining = _processes(name)
    forced = False
    if remaining and force:
        for proc in remaining:
            try:
                proc.terminate()
            except Exception:
                pass
        forced = True
        time.sleep(1)
        remaining = _processes(name)
    log_action("automation", "Closed app", app=name, windows=len(windows), remaining=len(remaining), forced=forced)
    return {"app": name, "closed_windows": len(windows), "still_running": len(remaining), "forced": forced}


@_api(default=False)
def is_app_running(app_name: str) -> bool:
    """True if any process of the app is running."""
    return bool(_processes(app_name))


@_api(default=list)
def list_running_apps() -> list[dict[str, Any]]:
    """
    User-visible running applications (processes that own a visible, titled window).

    Returns: list of {name (process), pid, title (first window)}, one per process, sorted by name.
    """
    import psutil

    hidden = {str(h).lower() for h in (CFG.get("hidden_processes") or [])}
    seen: dict[int, dict[str, Any]] = {}
    for _hwnd, pid, title in _windows():
        if pid in seen:
            continue
        try:
            name = psutil.Process(pid).name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if name.lower() in hidden:
            continue
        seen[pid] = {"name": name, "pid": pid, "title": title}
    return sorted(seen.values(), key=lambda a: a["name"].lower())


def _first_window(app_name: str, title_fallback: bool = True) -> int | None:
    """
    Handle of the app's first visible window, or None (reason recorded). title_fallback=False:
    only the app's own process (WhatsApp Desktop, never a browser tab titled "WhatsApp").
    """
    procs = _processes(app_name)
    windows = _windows({p.pid for p in procs}) if procs else []
    if not windows and title_fallback and len(str(app_name).strip()) >= 3:
        # No app by that name: match the window TITLE instead ("claude" -> "New chat - Claude - Google Chrome").
        needle = str(app_name).strip().lower()
        windows = [w for w in _windows() if needle in w[2].lower()]
    if not windows:
        ERRORS.record(f"{app_name} has no open window.")
        return None
    return windows[0][0]


@_api(default=False)
def focus_app(app_name: str, title_fallback: bool = True) -> bool:
    """Bring the app's window to the foreground (restoring it if minimised). True on success."""
    import win32api
    import win32con
    import win32gui

    hwnd = _first_window(app_name, title_fallback=title_fallback)
    if hwnd is None:
        return False
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    if win32gui.GetForegroundWindow() == hwnd:
        return True  # already in front: touch nothing (keys would move focus inside the app)
    import time

    # Windows only lets the process that had the last input switch windows, so escalate gently.
    # (The old ALT tap opened Chrome's menu, and the next paste went into the menu.)
    attempts = [
        lambda: None,                                                             # 1. input-attach alone
        lambda: win32api.mouse_event(win32con.MOUSEEVENTF_MOVE, 0, 0, 0, 0),      # 2. a zero mouse move = input
        lambda: (win32api.keybd_event(win32con.VK_SHIFT, 0, 0, 0),                # 3. a SHIFT tap (no menus)
                 win32api.keybd_event(win32con.VK_SHIFT, 0, win32con.KEYEVENTF_KEYUP, 0)),
        lambda: (win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE),                 # 4. minimise + restore
                 win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)),
    ]
    for nudge in attempts:
        nudge()
        _bring_to_front(hwnd)
        time.sleep(0.05)
        if win32gui.GetForegroundWindow() == hwnd:
            log_action("automation", "Focused app", app=app_name)
            return True
    ERRORS.record(f"Windows didn't let me bring {app_name} to the front.")
    return False


def _bring_to_front(hwnd: int) -> None:
    """SetForegroundWindow with the foreground thread's input attached (allowed by Windows)."""
    import ctypes

    import win32api
    import win32gui
    import win32process

    user32 = ctypes.windll.user32
    me = win32api.GetCurrentThreadId()
    fg = win32gui.GetForegroundWindow()
    fg_thread = win32process.GetWindowThreadProcessId(fg)[0] if fg else 0
    attached = bool(fg_thread and fg_thread != me and user32.AttachThreadInput(me, fg_thread, True))
    try:
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
    except Exception as exc:
        logger.debug("SetForegroundWindow failed: {}", exc)
    finally:
        if attached:
            user32.AttachThreadInput(me, fg_thread, False)


@_api(default=False)
def minimize_app(app_name: str) -> bool:
    """Minimise the app's windows. True on success."""
    import win32con
    import win32gui

    procs = _processes(app_name)
    windows = _windows({p.pid for p in procs}) if procs else []
    if not windows and len(str(app_name).strip()) >= 3:  # same title fallback as focusing ("WhatsApp")
        needle = str(app_name).strip().lower()
        windows = [w for w in _windows() if needle in w[2].lower()]
    if not windows:
        ERRORS.record(f"{app_name} has no open window.")
        return False
    for hwnd, _pid, _title in windows:
        win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
    log_action("automation", "Minimised app", app=app_name, windows=len(windows))
    return True
