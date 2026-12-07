"""
interfaces/web_ui/hud.py — data for the HUD (http://localhost:8080/).

GET /api/hud               everything the panels show, in one JSON object (polled every 2 s)
GET /api/hud/screen.jpg    the live "visual feed" in the HUD's centre while JARVIS is looking
                           at your screen (Live screen watching, or a screen / vision tool
                           in the last hud.screen_hold_seconds); 204 otherwise

Hardware (CPU per core, RAM, SSD, Wi-Fi, GPU, network and disk throughput) is sampled by
one background thread that only runs while a HUD is open (it stops a minute after the last
request). GPU usage is the Windows "GPU Engine" counter (what Task Manager shows), Wi-Fi
comes from `netsh wlan show interfaces`.

Widgets call the same skill handlers the AI uses, but directly (not through the tool registry,
so they don't show in the console or count as requests), and are cached (hud.*_seconds).
Nothing here sends message text or email content: counts, titles, times and states only.
"""

from __future__ import annotations

import asyncio
import collections
import io
import re
import subprocess
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response
from loguru import logger

router = APIRouter()
_CACHE: dict[str, tuple[float, Any]] = {}
_STARTED = time.time()
_NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW: no console flashes for netsh / powershell


# ------------------------------------------------------------------ hardware sampler
class _Sampler:
    """Background readings for the HUD; runs only while it's being asked for data."""

    def __init__(self) -> None:
        """Nothing runs until the first request."""
        self.data: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._asked = 0.0
        self._thread: threading.Thread | None = None
        self._gpu_name: str | None = None

    def get(self) -> dict[str, Any]:
        """Latest readings (starts the sampler if needed)."""
        self._asked = time.monotonic()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="jarvis-hud-sampler", daemon=True)
            self._thread.start()
        with self._lock:
            return dict(self.data)

    def _set(self, **values: Any) -> None:
        with self._lock:
            self.data.update(values)

    def _run(self) -> None:
        """Every second: CPU / network / disk; every 3 s GPU; every 5 s Wi-Fi. Stops when nobody asks."""
        import psutil

        psutil.cpu_percent(percpu=True)
        net, disk, at = psutil.net_io_counters(), psutil.disk_io_counters(), time.monotonic()
        tick = 0
        while time.monotonic() - self._asked < 60:
            time.sleep(1.0)
            tick += 1
            try:
                now = time.monotonic()
                dt = max(0.001, now - at)
                net2, disk2 = psutil.net_io_counters(), psutil.disk_io_counters()
                self._set(
                    cores=psutil.cpu_percent(percpu=True),
                    net_down_kbs=round((net2.bytes_recv - net.bytes_recv) / dt / 1024, 1),
                    net_up_kbs=round((net2.bytes_sent - net.bytes_sent) / dt / 1024, 1),
                    disk_read_mbs=round((disk2.read_bytes - disk.read_bytes) / dt / 2 ** 20, 2) if disk2 and disk else 0,
                    disk_write_mbs=round((disk2.write_bytes - disk.write_bytes) / dt / 2 ** 20, 2) if disk2 and disk else 0,
                )
                net, disk, at = net2, disk2, now
                if tick % 3 == 1:
                    self._set(gpu=self._gpu_percent(), gpu_name=self._name_of_gpu())
                if tick % 5 == 1:
                    self._set(wifi=self._wifi())
            except Exception as exc:
                logger.debug("HUD sampler: {}", exc)
        self._thread = None

    @staticmethod
    def _gpu_percent() -> float | None:
        """GPU use like Task Manager: per engine type, the sum over processes; the busiest type wins."""
        try:
            import win32pdh

            _, instances = win32pdh.EnumObjectItems(None, None, "GPU Engine", win32pdh.PERF_DETAIL_WIZARD)
            query = win32pdh.OpenQuery()
            try:
                counters = {i: win32pdh.AddCounter(query, rf"\GPU Engine({i})\Utilization Percentage") for i in instances}
                win32pdh.CollectQueryData(query)
                time.sleep(0.5)
                win32pdh.CollectQueryData(query)
                by_type: dict[str, float] = collections.defaultdict(float)
                for inst, counter in counters.items():
                    try:
                        _, value = win32pdh.GetFormattedCounterValue(counter, win32pdh.PDH_FMT_DOUBLE)
                    except Exception:
                        continue
                    m = re.search(r"engtype_(\w+)", inst)
                    by_type[m.group(1) if m else "other"] += value
            finally:
                win32pdh.CloseQuery(query)
            return round(min(100.0, max(by_type.values() or [0.0])), 1)
        except Exception as exc:
            logger.debug("GPU reading failed: {}", exc)
            return None

    def _name_of_gpu(self) -> str:
        """The graphics adapter's name (read once)."""
        if self._gpu_name is None:
            try:
                out = subprocess.run(["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_VideoController).Name"],
                                     capture_output=True, text=True, timeout=10, creationflags=_NO_WINDOW).stdout
                self._gpu_name = (out.strip().splitlines() or ["GPU"])[0].replace("(R)", "").strip()
            except Exception:
                self._gpu_name = "GPU"
        return self._gpu_name

    @staticmethod
    def _wifi() -> dict[str, Any]:
        """Connected Wi-Fi: name, signal %, link speed (Mbps), band."""
        try:
            out = subprocess.run(["netsh", "wlan", "show", "interfaces"], capture_output=True, text=True,
                                 timeout=5, creationflags=_NO_WINDOW).stdout
        except Exception:
            return {"connected": False}
        keys = {k.strip().lower(): v.strip() for k, v in (line.split(":", 1) for line in out.splitlines() if ":" in line)}
        if keys.get("state", "").lower() != "connected":
            return {"connected": False}
        signal = re.sub(r"\D", "", keys.get("signal", "")) or "0"
        return {"connected": True, "ssid": keys.get("ssid", ""), "signal": int(signal),
                "rate_mbps": keys.get("receive rate (mbps)", ""), "radio": keys.get("radio type", "")}


SAMPLER = _Sampler()


def _system() -> dict[str, Any]:
    """CPU, RAM, SSD, Wi-Fi, GPU, battery, throughput and lock state."""
    import psutil

    from automation.system import session_locked

    mem, swap = psutil.virtual_memory(), psutil.swap_memory()
    disk = psutil.disk_usage("C:\\")
    battery = psutil.sensors_battery()
    live = SAMPLER.get()
    cores = live.get("cores") or []
    return {
        "cpu": round(sum(cores) / len(cores), 1) if cores else psutil.cpu_percent(interval=None),
        "cores": cores,
        "ram": mem.percent, "ram_used_gb": round(mem.used / 2 ** 30, 1), "ram_total_gb": round(mem.total / 2 ** 30, 1),
        "swap": swap.percent,
        "jarvis_ram_mb": round(psutil.Process().memory_info().rss / 2 ** 20),
        "ssd": disk.percent, "ssd_free_gb": round(disk.free / 2 ** 30), "ssd_total_gb": round(disk.total / 2 ** 30),
        "ssd_read_mbs": live.get("disk_read_mbs", 0), "ssd_write_mbs": live.get("disk_write_mbs", 0),
        "wifi": live.get("wifi") or {"connected": None},
        "net_down_kbs": live.get("net_down_kbs", 0), "net_up_kbs": live.get("net_up_kbs", 0),
        "gpu": live.get("gpu"), "gpu_name": live.get("gpu_name") or "GPU",
        "battery": round(battery.percent) if battery else None,
        "plugged_in": bool(battery.power_plugged) if battery else True,
        "locked": session_locked(),
        "uptime_seconds": round(time.time() - _STARTED),
    }


# ------------------------------------------------------------------ connections
def _connections(state: Any) -> list[dict[str, Any]]:
    """Each service: name + up/down (+ a short note)."""
    out: list[dict[str, Any]] = []
    names = {s.name for s in state.skills.skills}
    if "google" in names:
        try:
            from skills.google import auth

            for label in auth.get_all_accounts():
                out.append({"name": f"Google {label}", "up": True})
        except Exception:
            out.append({"name": "Google", "up": True})
    for skill in state.skills.skills:
        try:
            row = skill.status_row()
        except Exception:
            row = None
        if row and "not configured" not in row[2]:
            out.append({"name": row[0], "up": bool(row[1]), "note": row[2]})
    if "icloud" in names:
        out.append({"name": "iCloud", "up": True})
    out.append({"name": "Discord", "up": bool(state.discord and state.discord.status().get("connected"))})
    voice = state.voice.status() if state.voice else {}
    out.append({"name": "Voice", "up": bool(voice.get("ready")), "note": voice.get("mode") or ""})
    try:
        from automation.apps import _first_window

        out.append({"name": "WhatsApp", "up": _first_window("whatsapp") is not None, "note": "desktop app"})
    except Exception:
        pass
    return out


# ------------------------------------------------------------------ widgets
_INFLIGHT: dict[str, asyncio.Task] = {}


async def _cached(key: str, ttl: float, make: Any) -> Any:
    """
    Return a cached value, refreshing it when older than `ttl` seconds (errors -> None). While a refresh
    is running, other polls reuse it (or get the previous value) instead of starting another: a slow
    calendar fetch used to be restarted every 2 s, piling up worker threads that real tool calls needed.
    """
    hit = _CACHE.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    running = _INFLIGHT.get(key)
    if running is not None and not running.done():
        if hit:
            return hit[1]  # the refresh is on its way: show the last value meanwhile
        try:
            return await asyncio.shield(running)
        except Exception:
            return None

    async def refresh() -> Any:
        try:
            value = await make()
        except Exception as exc:
            logger.debug("HUD widget {} failed: {}", key, exc)
            value = None
        _CACHE[key] = (time.monotonic(), value)
        return value

    task = asyncio.ensure_future(refresh())
    _INFLIGHT[key] = task
    try:
        return await asyncio.shield(task)  # a cancelled poll doesn't cancel the shared refresh
    finally:
        if task.done():
            _INFLIGHT.pop(key, None)


async def _tool(state: Any, name: str, **args: Any) -> Any:
    """A skill handler's `result` (None if missing, failed or slow)."""
    tool = state.skills.get_tool(name)
    if tool is None:
        return None
    out = await asyncio.wait_for(tool.handler(**args), timeout=20)
    if isinstance(out, dict):
        return out.get("result") if out.get("ok", True) is not False else None
    return out


def _start_of(event: dict[str, Any]) -> str:
    """An event's start as an ISO string (Google / iCloud shapes)."""
    start = event.get("start") or event.get("start_time") or event.get("dtstart") or ""
    if isinstance(start, dict):
        start = start.get("dateTime") or start.get("date") or ""
    return str(start)


async def _events(state: Any) -> dict[str, Any]:
    """The next 2 upcoming events from every calendar (3 Google accounts + iCloud), and events per day this week."""
    days = int(state.config.get("hud.event_days", 60))
    sources: list[tuple[str, Any]] = []
    try:
        from skills.google import auth

        for label in auth.get_all_accounts():
            sources.append((label, _tool(state, "calendar_get_events", days_ahead=days, account=label)))
    except Exception:
        sources.append(("main", _tool(state, "calendar_get_events", days_ahead=days)))
    if state.skills.get_tool("icloud_calendar_get_events"):
        sources.append(("icloud", _tool(state, "icloud_calendar_get_events", days_ahead=days, calendar_name="all")))
    results = await asyncio.gather(*(s[1] for s in sources), return_exceptions=True)
    now = datetime.now().astimezone()
    items: list[dict[str, Any]] = []
    for (label, _), res in zip(sources, results):
        if not isinstance(res, list):
            continue
        for ev in res:
            if not isinstance(ev, dict):
                continue
            start = _start_of(ev)
            try:
                when = datetime.fromisoformat(start.replace("Z", "+00:00"))
                when = when if when.tzinfo else when.astimezone()
            except ValueError:
                continue
            end = ev.get("end")
            if isinstance(end, dict):
                end = end.get("dateTime") or end.get("date")
            try:
                ended = end and datetime.fromisoformat(str(end).replace("Z", "+00:00")).astimezone() < now
            except ValueError:
                ended = False
            if ended:
                continue
            items.append({"title": ev.get("title") or ev.get("summary") or "(untitled)", "start": when.isoformat(),
                          "calendar": label, "location": ev.get("location") or ""})
    items.sort(key=lambda e: e["start"])
    week = []
    for d in range(7):
        day = (now + timedelta(days=d)).date()
        week.append({"day": day.strftime("%a").upper(),
                     "count": sum(1 for e in items if datetime.fromisoformat(e["start"]).astimezone().date() == day)})
    return {"next": items[:2], "week": week, "total": len(items)}


async def _widgets(state: Any) -> dict[str, Any]:
    """Next events, unread mail, weather and now playing (cached)."""
    cfg = state.config

    async def weather() -> Any:
        w = await _tool(state, "weather_get")
        if not isinstance(w, dict):
            return None
        return {k: w.get(k) for k in ("city", "country", "temperature", "feels_like", "conditions", "today_high",
                                      "today_low", "humidity", "wind", "precipitation_chance")}

    async def music() -> Any:
        track = await _tool(state, "spotify_get_current_track")
        if not isinstance(track, dict) or not track.get("is_playing"):
            return {"playing": False}
        return {"playing": True, "name": track.get("name"), "artists": track.get("artists")}

    events, unread, wx, now_playing = await asyncio.gather(
        _cached("events", float(cfg.get("hud.widget_seconds", 120)), lambda: _events(state)),
        _cached("unread", float(cfg.get("hud.widget_seconds", 120)), lambda: _tool(state, "gmail_get_unread_count")),
        _cached("weather", float(cfg.get("hud.weather_seconds", 900)), weather),
        _cached("music", float(cfg.get("hud.music_seconds", 10)), music),
    )
    return {"events": events, "unread": unread, "weather": wx, "music": now_playing}


# ------------------------------------------------------------------ the visual feed
_LOOKING_TOOLS = ("vision_describe_screen", "vision_read_screen_text", "vision_ask_about_screen",
                  "laptop_find_on_screen", "laptop_click", "laptop_screenshot", "laptop_focus_app")


def _screen_state(state: Any) -> dict[str, Any]:
    """Is JARVIS looking at the screen right now (and at which app)?"""
    try:
        from voice.live import SCREEN_WATCH

        watching = bool(SCREEN_WATCH["on"])
    except Exception:
        watching = False
    hold = float(state.config.get("hud.screen_hold_seconds", 30))
    recent = {n: t for n, t in getattr(state.skills, "last_tool_at", {}).items() if n in _LOOKING_TOOLS}
    last = max(recent.items(), key=lambda kv: kv[1]) if recent else None
    looking = bool(last and time.monotonic() - last[1] < hold)
    active = watching or looking
    return {"active": active, "reason": "screen watch" if watching else (last[0] if looking else ""),
            "app": _foreground_app() if active else ""}


def _foreground_app() -> str:
    """The app in front, by its program name ('WhatsApp', 'Chrome'), not the window title (which may hold chat names)."""
    try:
        import psutil
        import win32gui
        import win32process

        _, pid = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())
        name = psutil.Process(pid).name().rsplit(".", 1)[0]
        return {"WhatsApp.Root": "WhatsApp", "msedge": "Edge", "chrome": "Chrome", "Code": "VS Code"}.get(name, name)
    except Exception:
        return ""


def _screen_jpeg(max_width: int) -> bytes | None:
    """The primary screen as a JPEG (None while a password manager / banking window is in front)."""
    from PIL import Image

    from automation.system import session_locked
    from vision.capture import capture_screen
    from vision.context import is_private_window

    if is_private_window() or session_locked():
        return None
    frame = capture_screen()
    if frame is None:
        return None
    image = Image.fromarray(frame[:, :, ::-1])
    image.thumbnail((max_width, max_width))
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=70)
    return buf.getvalue()


# ------------------------------------------------------------------ routes
def _health(connections: list[dict[str, Any]], brain: dict[str, Any], system: dict[str, Any]) -> list[str]:
    """What isn't nominal (empty = SYSTEM DIAGNOSTICS: NOMINAL)."""
    issues = [f"{c['name']} offline" for c in connections if not c.get("up")]
    issues += [f"{m} resting" for m in brain.get("resting") or []]
    if system.get("locked"):
        issues.append("laptop locked")
    if system.get("battery") is not None and not system.get("plugged_in") and system["battery"] < 20:
        issues.append("battery low")
    return issues


@router.get("/api/hud")
async def api_hud(request: Request) -> dict[str, Any]:
    """Everything the HUD shows, in one call."""
    state = request.app.state
    status = state.brain.status()
    rungs = (status.get("fallback") or {}).get("rungs") or []
    brain = {"model": status.get("active_model") or status.get("model"),
             "backups": len(rungs) - 1 if rungs else 0,
             "resting": [r["model"] for r in rungs if r.get("resting_seconds")]}
    system = await asyncio.to_thread(_system)
    connections = await asyncio.to_thread(_connections, state)
    voice = state.voice.status() if state.voice else {}
    return {
        "name": state.config.get("jarvis.name"),
        "status": state.events.status,
        "status_source": state.events.status_source,
        "system": system,
        "brain": brain,
        "voice": {"ready": bool(voice.get("ready")), "mode": voice.get("mode"), "wake_word": voice.get("wake_word")},
        "connections": connections,
        "health": _health(connections, brain, system),
        "waiting": state.skills.gate.pending_names(),
        "screen": await asyncio.to_thread(_screen_state, state),
        "widgets": await _widgets(state),
        "time": time.time(),
    }


@router.get("/api/hud/screen.jpg", include_in_schema=False)
async def api_hud_screen(request: Request) -> Response:
    """The live visual feed (only while JARVIS is looking at the screen)."""
    state = request.app.state
    if not (await asyncio.to_thread(_screen_state, state))["active"]:
        return Response(status_code=204)
    jpeg = await asyncio.to_thread(_screen_jpeg, int(state.config.get("hud.screen_width", 960)))
    if jpeg is None:
        return Response(status_code=204)
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/hud.js", include_in_schema=False)
async def hud_js(request: Request) -> FileResponse:
    """The HUD's script."""
    return FileResponse(request.app.state.config.path("paths.web_ui_dir") / "hud.js",
                        media_type="application/javascript")
