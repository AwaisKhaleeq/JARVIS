"""
automation/system.py — volume, brightness, power, battery, system info, screenshots, typing.

Libraries (all imported lazily, Windows only):
  pycaw + comtypes            master volume / mute (Windows Core Audio)
  screen_brightness_control   built-in display brightness (WMI) — external monitors may refuse
  psutil                      battery, CPU, RAM, disk
  mss                         screenshots (already used by Phase 5)
  pyautogui                   typing text and pressing keys
  ctypes                      LockWorkStation / SetSuspendState

Confirmation (returns {"needs_confirmation": True, ...} until confirmed=True):
  lock_screen, sleep_laptop, type_text, press_key — because they act on whatever is
  in front of the user. Screenshots go to automation.screenshots_dir (logs/screenshots),
  never the project root.

COM note: pycaw uses COM, which must be initialised in every thread that calls it;
_audio() does that because tools run in worker threads.
"""

from __future__ import annotations

import ctypes
import os
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from automation import CFG, ERRORS, msg, needs_confirmation
from core.logger import log_action
from skills._common import safe_api


def _api(default: Any):
    """safe_api for this module."""
    return safe_api("System", ERRORS, lambda exc: None, default if callable(default) else (lambda: default))


# ----------------------------------------------------------------- audio
def _audio() -> Any:
    """IAudioEndpointVolume of the default speakers (initialises COM for this thread)."""
    import comtypes

    try:
        comtypes.CoInitialize()
    except OSError:
        pass  # already initialised in this thread
    from pycaw.pycaw import AudioUtilities

    speakers = AudioUtilities.GetSpeakers()
    endpoint = getattr(speakers, "EndpointVolume", None)  # pycaw >= 2024: AudioDevice wrapper
    if endpoint is not None:
        return endpoint
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IAudioEndpointVolume

    interface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return ctypes.cast(interface, ctypes.POINTER(IAudioEndpointVolume))


@_api(default=None)
def get_volume() -> int | None:
    """Current master volume 0–100 (None on error)."""
    return int(round(_audio().GetMasterVolumeLevelScalar() * 100))


@_api(default=False)
def set_volume(percent: int) -> bool:
    """Set master volume 0–100 (clamped); also unmutes. True on success."""
    level = max(0, min(100, int(percent)))
    endpoint = _audio()
    endpoint.SetMasterVolumeLevelScalar(level / 100.0, None)
    if level > 0:
        endpoint.SetMute(0, None)
    log_action("automation", "Set volume", percent=level)
    return True


@_api(default=False)
def mute() -> bool:
    """Mute the speakers. True on success."""
    _audio().SetMute(1, None)
    log_action("automation", "Muted")
    return True


@_api(default=False)
def unmute() -> bool:
    """Unmute the speakers. True on success."""
    _audio().SetMute(0, None)
    log_action("automation", "Unmuted")
    return True


@_api(default=None)
def is_muted() -> bool | None:
    """True if muted (None on error)."""
    return bool(_audio().GetMute())


# ------------------------------------------------------------ brightness
def _quiet_sbc() -> None:
    """screen_brightness_control logs a harmless EDID-parse warning on some laptop panels; hide it."""
    import logging

    logging.getLogger("screen_brightness_control").setLevel(logging.ERROR)


@_api(default=None)
def get_brightness() -> int | None:
    """Brightness 0–100 of the primary (built-in) display (None if it can't be read)."""
    _quiet_sbc()
    import screen_brightness_control as sbc

    values = sbc.get_brightness(display=0)
    return int(values[0]) if values else None


@_api(default=False)
def set_brightness(percent: int) -> bool:
    """Set the built-in display's brightness 0–100. True on success."""
    _quiet_sbc()
    import screen_brightness_control as sbc

    level = max(0, min(100, int(percent)))
    sbc.set_brightness(level, display=0)
    log_action("automation", "Set brightness", percent=level)
    return True


# ---------------------------------------------------------------- power
@_api(default=None)
def lock_screen(confirmed: bool = False) -> dict[str, Any] | None:
    """Lock the Windows session (asks first). Returns {"locked": True} or a needs-confirmation dict."""
    if not confirmed:
        return needs_confirmation(msg("confirm_system", action="lock the laptop"))
    if not ctypes.windll.user32.LockWorkStation():
        ERRORS.record("Windows refused to lock the session.")
        return None
    log_action("automation", "Locked screen")
    return {"locked": True}


def session_locked() -> bool:
    """
    True while Windows is locked (or on the sign-in / UAC secure screen): nothing on the desktop
    can be seen, clicked or typed into then. The input desktop can't be switched to while locked.
    """
    try:
        user32 = ctypes.windll.user32
        desk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
        if not desk:
            return True
        try:
            return not user32.SwitchDesktop(desk)
        finally:
            user32.CloseDesktop(desk)
    except Exception:
        return False  # can't tell: don't block anything


def keep_awake(mode: str) -> None:
    """
    automation.keep_awake: while JARVIS runs, stop Windows from going to sleep on its own, so the
    Discord bot / calls stay reachable. "plugged_in" (only on mains power), "always", or "off".
    The screen may still turn off and lock; asking JARVIS to sleep, the power button and
    closing the lid (if set to sleep) still work. Runs in its own thread (the setting is per thread).
    """
    mode = str(mode or "off").lower()
    if mode in ("off", "false", "no", "0"):
        return
    import threading
    import time

    def run() -> None:
        """Re-check the power source every 30 s and hold / release the 'system required' request."""
        continuous, system = 0x80000000, 0x00000001
        held = None
        while True:
            want = True
            if mode == "plugged_in":
                try:
                    import psutil

                    battery = psutil.sensors_battery()
                    want = battery is None or bool(battery.power_plugged)
                except Exception:
                    want = True
            if want != held:
                ctypes.windll.kernel32.SetThreadExecutionState(continuous | (system if want else 0))
                logger.info("Keep awake {}", "on: Windows won't sleep while JARVIS runs" if want else "paused (on battery)")
                held = want
            time.sleep(30)

    threading.Thread(target=run, name="jarvis-keep-awake", daemon=True).start()


@_api(default=None)
def sleep_laptop(confirmed: bool = False) -> dict[str, Any] | None:
    """
    Put the laptop to sleep (asks first).

    Uses powrprof.SetSuspendState(hibernate=False) directly — unlike the common
    `rundll32 powrprof.dll,SetSuspendState` trick, this does not hibernate when
    hibernation is enabled. JARVIS stops responding until the laptop wakes.
    """
    if not confirmed:
        return needs_confirmation(msg("confirm_system", action="put the laptop to sleep"))
    log_action("automation", "Sleeping laptop")
    if not ctypes.windll.powrprof.SetSuspendState(False, False, False):
        ERRORS.record("Windows refused to sleep (another app may be blocking it).")
        return None
    return {"slept": True}


@_api(default=None)
def get_battery_status() -> dict[str, Any] | None:
    """Battery {percent, charging, plugged_in, minutes_left} (None on desktops / no battery)."""
    import psutil

    battery = psutil.sensors_battery()
    if battery is None:
        ERRORS.record("No battery found (desktop PC?).")
        return None
    seconds = battery.secsleft
    minutes = None if seconds in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) or seconds < 0 else seconds // 60
    return {"percent": int(round(battery.percent)), "charging": bool(battery.power_plugged) and battery.percent < 100,
            "plugged_in": bool(battery.power_plugged), "minutes_left": minutes}


@_api(default=None)
def get_system_info() -> dict[str, Any] | None:
    """CPU %, RAM used/total (GB), disk used/total (GB) for the drive JARVIS runs from, uptime."""
    import psutil

    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(str(CFG.config.root.anchor or CFG.config.root))
    boot = datetime.fromtimestamp(psutil.boot_time())
    gb = 1024 ** 3
    return {
        "cpu_percent": psutil.cpu_percent(interval=0.5),
        "cpu_cores": psutil.cpu_count(logical=True),
        "ram_used_gb": round((vm.total - vm.available) / gb, 1), "ram_total_gb": round(vm.total / gb, 1),
        "ram_percent": vm.percent,
        "disk_drive": CFG.config.root.anchor,
        "disk_used_gb": round(disk.used / gb, 1), "disk_total_gb": round(disk.total / gb, 1),
        "uptime_hours": round((datetime.now() - boot).total_seconds() / 3600, 1),
    }


# ----------------------------------------------------------- screenshots
@_api(default=None)
def take_screenshot(save_path: str | None = None) -> dict[str, Any] | None:
    """
    Save a screenshot of the primary monitor as PNG.

    Parameters:
        save_path: optional file path; default automation.screenshots_dir/screenshot_<time>.png.

    Returns: {"path", "width", "height"} or None on error.
    """
    import mss
    import mss.tools

    folder = CFG.path("screenshots_dir")
    path = folder / f"screenshot_{datetime.now():%Y%m%d_%H%M%S}.png"
    if save_path:
        # Only a NEW .png inside the screenshots folder: a free path could overwrite any file.
        wanted = Path(os.path.expandvars(str(save_path))).expanduser()
        name = wanted.with_suffix(".png").name if wanted.name else path.name
        candidate = folder / name
        path = candidate if not candidate.exists() else candidate.with_name(f"{candidate.stem}_{datetime.now():%H%M%S}.png")
    path.parent.mkdir(parents=True, exist_ok=True)
    with mss.mss() as sct:
        shot = sct.grab(sct.monitors[1])
        mss.tools.to_png(shot.rgb, shot.size, output=str(path))
    log_action("automation", "Screenshot", path=str(path))
    return {"path": str(path), "width": shot.size[0], "height": shot.size[1]}


# ---------------------------------------------------------------- typing
def _same_app(target: str, window_title: str) -> bool:
    """True if the foreground window belongs to the app `target` names ("chrome" for a Chrome tab title)."""
    try:
        import win32gui
        import win32process

        from automation import apps

        pid = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[1]
        return pid in {p.pid for p in apps._processes(target)}
    except Exception:
        return False


def _paste(text: str) -> None:
    """Put `text` on the clipboard, press Ctrl+V, then restore what was there (any language, fast)."""
    import time

    import pyautogui
    import win32clipboard
    import win32con

    previous = None
    try:
        win32clipboard.OpenClipboard()
        if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
            previous = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
    finally:
        win32clipboard.CloseClipboard()
    pyautogui.hotkey("ctrl", "v")
    time.sleep(0.4)  # let the app read the clipboard before it's restored
    if previous is not None:
        try:
            win32clipboard.OpenClipboard()
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, previous)
        finally:
            win32clipboard.CloseClipboard()


@_api(default=None)
def type_text(text: str, app_name: str = "", press_enter: bool = False,
              confirmed: bool = False) -> dict[str, Any] | None:
    """
    Type text into a window (asks first). `app_name` (an app or part of a window title, e.g.
    "claude", "chrome", "command prompt") is focused first; otherwise the text goes to whatever
    window is focused. Text is pasted, so any language and long text work. `press_enter` sends it.

    Returns: {"typed_chars", "window", "pressed_enter"} or a needs-confirmation dict.
    """
    target = str(app_name or "").strip()
    from automation.whatsapp import is_whatsapp_window

    if is_whatsapp_window(target):
        ERRORS.record(msg("wa_use_send_tool"))  # WhatsApp only through whatsapp_send_message (its rules)
        return None
    if not confirmed:
        where = f" into {target}" if target else " at the cursor"
        return needs_confirmation(msg("confirm_typing").replace(" at the cursor", where), preview=str(text)[:80],
                                  window=target or "focused window", press_enter=bool(press_enter))
    import time

    import pyautogui
    import win32gui

    if target:
        from automation import apps

        if not apps.focus_app(target):
            ERRORS.record(msg("app_window_not_found", app=target))
            return None
        time.sleep(0.35)  # let the window take focus
    window = win32gui.GetWindowText(win32gui.GetForegroundWindow())
    if not window or (target and target.lower() not in window.lower() and not _same_app(target, window)):
        # Never paste blind: the text would land nowhere (or in the wrong app) and look "typed".
        ERRORS.record(msg("typing_no_window", app=target or "the window"))
        return None
    if is_whatsapp_window(window):  # the focused window turned out to be WhatsApp
        ERRORS.record(msg("wa_use_send_tool"))
        return None
    _paste(str(text))
    if press_enter:
        time.sleep(0.15)
        pyautogui.press("enter")
    log_action("automation", "Typed text", chars=len(str(text)), window=window, enter=bool(press_enter))
    return {"typed_chars": len(str(text)), "window": window, "pressed_enter": bool(press_enter)}


@_api(default=None)
def press_key(key: str, confirmed: bool = False) -> dict[str, Any] | None:
    """
    Press a key or combination, e.g. "enter", "ctrl+s", "alt+tab", "win+d" (asks first).

    Returns: {"pressed": key} or a needs-confirmation dict.
    """
    import pyautogui

    keys = [k.strip().lower() for k in str(key).replace(" ", "").split("+") if k.strip()]
    aliases = {"windows": "win", "control": "ctrl", "escape": "esc", "return": "enter"}
    keys = [aliases.get(k, k) for k in keys]
    unknown = [k for k in keys if k not in pyautogui.KEYBOARD_KEYS]
    if not keys or unknown:
        ERRORS.record(f"Unknown key(s): {', '.join(unknown) or key}")
        return None
    import win32gui

    from automation.whatsapp import is_whatsapp_window

    if keys[-1] == "enter" and is_whatsapp_window(win32gui.GetWindowText(win32gui.GetForegroundWindow())):
        ERRORS.record(msg("wa_use_send_tool"))  # Enter in WhatsApp sends a message: only via its own tool
        return None
    if not confirmed:
        return needs_confirmation(msg("confirm_system", action=f"press {'+'.join(keys)}"))
    pyautogui.hotkey(*keys) if len(keys) > 1 else pyautogui.press(keys[0])
    log_action("automation", "Pressed key", key="+".join(keys))
    return {"pressed": "+".join(keys)}
