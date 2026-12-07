"""
core/monitor.py — watches the laptop and raises alerts (core/alerts.py) when something is wrong.

A daemon thread started by main.py checks every alerts.check_interval_seconds:

  battery      below alerts.battery_low_percent and not charging        -> warning
               below alerts.battery_critical_percent and not charging   -> critical (phone call)
  disk         free space on the JARVIS drive below alerts.disk_free_min_gb -> warning
  memory       RAM above alerts.memory_percent_max for alerts.memory_sustain_checks checks -> warning
  JARVIS       Groq brain not connected, or the voice pipeline failed    -> warning (once)

When a problem clears (charger plugged in, space freed...) its cooldown resets
and a short "resolved" note is sent, so a recurrence alerts again.

If the laptop dies or loses its connection it can't alert anyone itself —
that case is caught by the CLOUD (cloud/main.py: heartbeat stopped without a
proper "going offline"), which uses the same AlertManager to call you.
"""

from __future__ import annotations

import shutil
import threading
from typing import Any

from loguru import logger

from core.alerts import Alert, AlertManager
from core.config import Config


class LaptopMonitor(threading.Thread):
    """Background health checks for the laptop."""

    def __init__(self, config: Config, alerts: AlertManager, app_state: Any = None) -> None:
        """`app_state` (FastAPI app.state) lets the monitor check JARVIS's own subsystems."""
        super().__init__(name="jarvis-monitor", daemon=True)
        self.config = config
        self.alerts = alerts
        self.app_state = app_state
        self._stop_event = threading.Event()
        self._active: set[str] = set()
        self._memory_strikes = 0

    def stop(self) -> None:
        """Ask the thread to exit."""
        self._stop_event.set()

    def _raise(self, key: str, title: str, message: str, severity: str) -> None:
        """Send an alert and remember the problem is active."""
        self._active.add(key)
        self.alerts.send(Alert(key, title, message, severity))

    def _resolve(self, key: str, message: str | None = None) -> None:
        """Mark a problem as fixed (and say so once, if it had been reported)."""
        if key in self._active:
            self._active.discard(key)
            self.alerts.clear(key)
            if message:
                self.alerts.send(Alert(f"{key}_resolved", "Resolved", message, "info"), force=True)

    def check_once(self) -> list[str]:
        """Run every check once; returns the keys of active problems (also used by tests)."""
        cfg = self.config.get
        try:
            import psutil

            battery = psutil.sensors_battery()
            if battery is not None:
                pct, plugged = float(battery.percent), bool(battery.power_plugged)
                if not plugged and pct <= float(cfg("alerts.battery_critical_percent", 7)):
                    self._raise("battery_critical", "Laptop battery critical",
                                f"The laptop battery is at {pct:.0f} percent and not charging. "
                                "It will shut down soon.", "critical")
                elif not plugged and pct <= float(cfg("alerts.battery_low_percent", 15)):
                    self._raise("battery_low", "Laptop battery low",
                                f"The laptop battery is at {pct:.0f} percent and not charging.", "warning")
                if plugged:
                    self._resolve("battery_critical", "The laptop is charging again.")
                    self._resolve("battery_low")

            free_gb = shutil.disk_usage(str(self.config.root.anchor or self.config.root)).free / 1024 ** 3
            if free_gb < float(cfg("alerts.disk_free_min_gb", 5)):
                self._raise("disk_low", "Laptop disk almost full",
                            f"Only {free_gb:.1f} GB free on drive {self.config.root.anchor}.", "warning")
            else:
                self._resolve("disk_low")

            memory = psutil.virtual_memory().percent
            self._memory_strikes = self._memory_strikes + 1 if memory >= float(cfg("alerts.memory_percent_max", 95)) else 0
            if self._memory_strikes >= int(cfg("alerts.memory_sustain_checks", 5)):
                self._raise("memory_high", "Laptop memory full",
                            f"RAM has been above {memory:.0f} percent for several minutes; the laptop may freeze.",
                            "warning")
            elif self._memory_strikes == 0:
                self._resolve("memory_high")
        except Exception as exc:
            logger.debug("System health check failed: {}", exc)

        state = self.app_state
        if state is not None:
            # These two are reported ONCE (they don't fix themselves; repeating them rang a Discord call every
            # 30 minutes) and cleared when they're fixed.
            brain = getattr(state, "brain", None)
            if brain is not None and brain.client is None:
                if "brain_offline" not in self._active:
                    key = self.config.get("groq.api_key_env")
                    self._raise("brain_offline", "JARVIS can't think",
                                f"No AI brain key is configured ({key} is empty in .env), so JARVIS can't answer.",
                                "warning")
            elif brain is not None:
                self._resolve("brain_offline", "JARVIS's brain is connected again.")
            voice = getattr(state, "voice", None)
            if voice is not None and getattr(voice, "error", None):
                if "voice_failed" not in self._active:
                    self._raise("voice_failed", "JARVIS voice stopped", f"The voice pipeline failed: {voice.error}",
                                "warning")
            elif voice is not None:
                self._resolve("voice_failed", "JARVIS's voice is working again.")
        return sorted(self._active)

    def run(self) -> None:
        """Thread body: check, sleep, repeat. Never raises."""
        interval = float(self.config.get("alerts.check_interval_seconds", 60))
        self._stop_event.wait(min(interval, 30))  # let JARVIS finish starting first
        while not self._stop_event.is_set():
            try:
                self.check_once()
            except Exception as exc:
                logger.warning("Laptop monitor error: {}", exc)
            self._stop_event.wait(interval)
