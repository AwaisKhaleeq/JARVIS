"""
core/proactive.py — JARVIS tells you things without being asked.

A daemon thread started by main.py (proactive.enabled) checks, each on its own interval:

  calendar  a timed event (Google main account + iCloud) starting within
            proactive.calendar_lead_minutes -> "Sir, 'Standup' starts in 10 minutes."
            Urgent: it skips the Discord rate limit, and is spoken on the laptop.
  github    new unread notifications since the last check (CI failures, reviews, mentions).
            The backlog that's already there when JARVIS starts is not announced.
  weather   once a day, rain/storm likely today (precipitation_chance >= proactive.rain_percent),
            and when it turns rainy/stormy now.

(Battery, disk and memory warnings are core/monitor.py's job.) Pure logic, no models: each
check only calls the skill functions that already exist. Messages go to Discord (rate limited
unless urgent) and, for the kinds in proactive.speak, are spoken on the laptop: never during
proactive.quiet_hours, and held while you're on a call (voice/pipeline.py). Never raises.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from core.config import Config
from core.logger import log_action


class ProactiveWatcher(threading.Thread):
    """Calendar / GitHub / weather checks that notify you on their own."""

    def __init__(self, config: Config) -> None:
        """Read proactive.* settings; nothing runs until start()."""
        super().__init__(name="jarvis-proactive", daemon=True)
        self.config = config
        self._stop_event = threading.Event()
        self._next: dict[str, float] = {}
        self._announced: dict[str, float] = {}   # key -> when (calendar events, weather days)
        self._github_seen: set[str] | None = None  # None until the first check (backlog isn't announced)
        self._was_wet = False

    def cfg(self, key: str, default: Any = None) -> Any:
        """proactive.<key>."""
        return self.config.get(f"proactive.{key}", default)

    def stop(self) -> None:
        """Ask the thread to exit."""
        self._stop_event.set()

    # -------------------------------------------------------------- delivery
    def _quiet(self) -> bool:
        """Inside proactive.quiet_hours ("23:30-07:30")?"""
        span = str(self.cfg("quiet_hours") or "").strip()
        if "-" not in span:
            return False
        try:
            start, end = (datetime.strptime(s.strip(), "%H:%M").time() for s in span.split("-", 1))
        except ValueError:
            return False
        now = datetime.now().time()
        return (start <= now or now < end) if start > end else (start <= now < end)

    def tell(self, kind: str, text: str, urgent: bool = False) -> None:
        """Send `text` to Discord and, for spoken kinds outside quiet hours, say it on the laptop."""
        from automation.routines import _discord, _speak

        spoken = False
        if kind in (self.cfg("speak") or []) and not self._quiet():
            spoken = _speak(text)
        sent = _discord(text, announce=urgent)
        log_action("proactive", "Told you", kind=kind, text=text[:120], discord=sent, spoken=spoken)
        logger.info("Proactive {}: {} (discord={}, spoken={})", kind, text, sent, spoken)

    # ---------------------------------------------------------------- checks
    def check_calendar(self) -> None:
        """Announce timed events starting within calendar_lead_minutes (each once)."""
        lead = float(self.cfg("calendar_lead_minutes", 10))
        now = datetime.now().astimezone()
        events: list[dict[str, Any]] = []
        try:
            from skills.google import calendar as gcal

            events += gcal.get_events(days_ahead=1) or []
        except Exception as exc:
            logger.debug("Proactive: Google calendar unavailable: {}", exc)
        if self.cfg("include_icloud", True):
            try:
                from skills.icloud import calendar as ical

                events += ical.get_events(days_ahead=1) or []
            except Exception as exc:
                logger.debug("Proactive: iCloud calendar unavailable: {}", exc)
        for event in events:
            if event.get("all_day") or not event.get("start"):
                continue
            try:
                start = datetime.fromisoformat(str(event["start"]).replace("Z", "+00:00"))
                if start.tzinfo is None:
                    start = start.astimezone()
            except ValueError:
                continue
            minutes = (start - now).total_seconds() / 60
            key = f"cal:{event.get('title')}:{start.isoformat()}"
            if 0 <= minutes <= lead and key not in self._announced:
                self._announced[key] = time.time()
                where = f" at {event['location']}" if event.get("location") else ""
                when = "now" if minutes < 1 else f"in {round(minutes)} minute{'s' if round(minutes) != 1 else ''}"
                self.tell("calendar", str(self.cfg("calendar_message") or "Sir, '{title}' starts {when}{where}.")
                          .format(title=event.get("title") or "an event", when=when, where=where), urgent=True)

    def check_github(self) -> None:
        """Announce GitHub notifications that are new since the last check."""
        from skills.github import github

        if not github.is_configured():
            return
        items = github.get_notifications(max_results=int(self.cfg("github_max", 20))) or []
        keys = {f"{n.get('url')}|{n.get('updated')}" for n in items}
        if self._github_seen is None:
            self._github_seen = keys  # what's already unread at startup isn't news
            return
        new = [n for n in items if f"{n.get('url')}|{n.get('updated')}" not in self._github_seen]
        self._github_seen |= keys
        if not new:
            return
        lines = [f"{n.get('title')} ({n.get('repo')}, {str(n.get('reason') or n.get('type')).replace('_', ' ')})"
                 for n in new[:5]]
        failing = any(w in " ".join(lines).lower() for w in ("fail", "error", "broken"))
        head = str(self.cfg("github_message") or "Sir, new on GitHub:")
        self.tell("github", head + " " + "; ".join(lines) + ("." if len(new) <= 5 else f"; and {len(new) - 5} more."),
                  urgent=failing)

    def check_weather(self) -> None:
        """Rain/storm likely today (once a day), and when it turns wet right now."""
        from skills.weather import get_weather

        w = get_weather()
        if not w:
            return
        today = datetime.now().strftime("%Y-%m-%d")
        chance = w.get("precipitation_chance")
        if (chance is not None and chance >= float(self.cfg("rain_percent", 60))
                and f"rain:{today}" not in self._announced):
            self._announced[f"rain:{today}"] = time.time()
            self.tell("weather", str(self.cfg("rain_message") or "Sir, {chance}% chance of rain in {city} today; "
                                     "take an umbrella.").format(chance=chance, city=w.get("city")))
        wet = any(word in str(w.get("conditions", "")).lower() for word in ("rain", "drizzle", "shower", "thunder", "snow"))
        if wet and not self._was_wet and f"now:{today}" not in self._announced:
            self._announced[f"now:{today}"] = time.time()
            self.tell("weather", f"Sir, it's {w['conditions']} in {w.get('city')} right now.")
        self._was_wet = wet

    # ------------------------------------------------------------------ loop
    def _due(self, name: str, minutes: float) -> bool:
        """True once every `minutes` per check."""
        now = time.monotonic()
        if now < self._next.get(name, 0):
            return False
        self._next[name] = now + minutes * 60
        return True

    def run(self) -> None:
        """Run each enabled check on its interval until stopped."""
        self._stop_event.wait(float(self.cfg("start_delay_seconds", 45)))  # let skills warm up
        checks = [("calendar", self.check_calendar, "calendar_every_minutes", 2),
                  ("github", self.check_github, "github_every_minutes", 10),
                  ("weather", self.check_weather, "weather_every_minutes", 60)]
        enabled = set(self.cfg("checks") or ["calendar", "github", "weather"])
        while not self._stop_event.is_set():
            for name, check, every_key, default in checks:
                if name not in enabled or not self._due(name, float(self.cfg(every_key, default))):
                    continue
                try:
                    check()
                except Exception as exc:
                    logger.warning("Proactive {} check failed: {}", name, exc)
            cutoff = time.time() - 2 * 86400  # forget old announcements
            self._announced = {k: v for k, v in self._announced.items() if v > cutoff}
            self._stop_event.wait(30)
