"""
voice/call_detect.py — is another app using the microphone right now (a WhatsApp / Zoom / Meet /
Teams / Discord call)? While it is, the laptop voice pipeline stops listening (voice.pause_during_calls).

Windows keeps an audio session per process on each microphone; an ACTIVE one means that app is
capturing at this moment (what the taskbar's mic icon reflects). JARVIS's own session is ignored,
as are apps in voice.call_ignore_apps (e.g. something that holds the mic all the time).
Checked at most every voice.call_check_seconds; never raises.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Any

from loguru import logger

_ACTIVE = 1  # AudioSessionStateActive
_cache: dict[str, Any] = {"at": 0.0, "apps": []}
_com = threading.local()


def _scan(ignore: set[str]) -> list[str]:
    """Names of other processes capturing from any microphone now."""
    import comtypes
    import psutil
    from comtypes import CLSCTX_ALL
    from pycaw.constants import CLSID_MMDeviceEnumerator, DEVICE_STATE, EDataFlow
    from pycaw.pycaw import IAudioSessionControl2, IAudioSessionManager2, IMMDeviceEnumerator

    if not getattr(_com, "ready", False):
        comtypes.CoInitialize()
        _com.ready = True
    me = os.getpid()
    enum = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_INPROC_SERVER)
    devices = enum.EnumAudioEndpoints(EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value)
    found: list[str] = []
    for i in range(devices.GetCount()):
        manager = devices.Item(i).Activate(IAudioSessionManager2._iid_, CLSCTX_ALL, None).QueryInterface(IAudioSessionManager2)
        sessions = manager.GetSessionEnumerator()
        for j in range(sessions.GetCount()):
            control = sessions.GetSession(j).QueryInterface(IAudioSessionControl2)
            pid = control.GetProcessId()
            if not pid or pid == me or control.GetState() != _ACTIVE:
                continue
            try:
                name = psutil.Process(pid).name()
            except Exception:
                continue
            if name.lower() not in ignore and name not in found:
                found.append(name)
    return found


def mic_apps(config: Any) -> list[str]:
    """Other apps using the microphone right now (cached for voice.call_check_seconds)."""
    now = time.monotonic()
    if now - _cache["at"] < float(config.get("voice.call_check_seconds", 1.0)):
        return _cache["apps"]
    _cache["at"] = now
    ignore = {str(a).lower() for a in (config.get("voice.call_ignore_apps") or [])}
    try:
        _cache["apps"] = _scan(ignore)
    except Exception as exc:
        logger.debug("Microphone session check failed: {}", exc)
        _cache["apps"] = []
    return _cache["apps"]
