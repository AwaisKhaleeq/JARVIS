"""
cloud/router.py — decides, per Discord message: answer in the cloud, or hand to the laptop.

Cloud (answered immediately by cloud/brain.py):
  Google, iCloud, GitHub, Spotify (on the phone/speaker), weather, general questions.

Laptop (needs the machine):
  * "open/launch/start/close/quit/focus X" where X is a KNOWN app (automation.apps
    in config.yaml) — so "open issues on my repo" stays in the cloud
  * anything matching cloud.laptop_patterns: "on my laptop/screen", screen vision,
    volume/brightness/battery/lock/sleep, local files, routines, "play ... on laptop",
    speak out loud, type/press keys
  * short follow-ups ("yes", "cancel", ...) within cloud.followup_seconds of a laptop
    request in the same channel — so confirmations reach the laptop that asked

Laptop tasks always go through the Redis queue (cloud/queue.py):
  * laptop ONLINE  (heartbeat < 90 s): queued with live=true and the laptop's 5-second
    poll picks it up almost immediately; the laptop posts the result back, which the
    bot relays to the same Discord channel. Reply now: "Passing that to your laptop, sir."
  * laptop OFFLINE: queued; drained when the laptop starts. Reply now:
    "Noted, sir. I will handle that when your laptop is back online."
(The cloud cannot open a connection to the laptop — it is behind NAT and only
listens on localhost — so "forwarding" is done by the laptop pulling.)
"""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from cloud import heartbeat, queue
from core.config import Config
from core.logger import log_action


@dataclass
class Decision:
    """Where a message goes and, for the laptop, what kind of task it is."""

    target: str                      # "cloud" | "laptop"
    task_type: str = "custom"
    payload: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


class Router:
    """Classifies messages and dispatches them to the cloud brain or the laptop queue."""

    def __init__(self, config: Config, brain: Any) -> None:
        """Compile patterns from config.yaml and build the known-app vocabulary."""
        self.config = config
        self.brain = brain
        flags = re.IGNORECASE
        self.laptop_patterns = [re.compile(str(p), flags) for p in (config.get("cloud.laptop_patterns") or [])]
        verbs = [re.escape(str(v)) for v in (config.get("cloud.app_verbs") or [])]
        self.verb_re = re.compile(
            rf"^(?:(?:please|jarvis|hey jarvis|can you|could you)[,\s]+)*({'|'.join(verbs)})\s+(.+?)"
            rf"(?:[,\s]+(?:please|now|for me|thanks))*[.!?]*$", flags) if verbs else None
        self.apps: dict[str, str] = {}
        for name, spec in (config.get("automation.apps") or {}).items():
            self.apps[name.lower()] = name
            for alias in (spec or {}).get("aliases", []) or []:
                self.apps[str(alias).lower()] = name
        self.yes_no = {str(w).lower() for w in (config.get("automation.yes_words") or []) +
                       (config.get("automation.no_words") or [])}
        self._last_target: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()
        #: Set when a live task was queued; the laptop's /tasks/pull then reads Redis.
        self.live_pending = threading.Event()

    # ------------------------------------------------------------ classify
    def known_app(self, phrase: str) -> str | None:
        """Map 'vs code', 'the chrome app', 'Spotify' ... to an automation.apps name, or None."""
        cleaned = re.sub(r"^(the|my)\s+", "", phrase.strip().lower())
        cleaned = re.sub(r"\s+(app|application|program)$", "", cleaned).strip()
        return self.apps.get(cleaned)

    def _type_for(self, text: str) -> str:
        """Pick a task type for a laptop-pattern message."""
        low = text.lower()
        if re.search(r"screen|looking at|screenshot|\berror\b", low):
            return "vision"
        if re.search(r"routine|for work", low):
            return "routine"
        if re.search(r"\b(files?|folders?)\b", low):
            return "file_task"
        if re.search(r"\bplay\b", low):
            return "play_music"
        if re.search(r"\b(say|speak|announce)\b", low):
            return "speak"
        if re.search(r"volume|brightness|battery|lock|sleep|shut ?down|restart|type|press", low):
            return "system"
        return "custom"

    def classify(self, text: str, channel: str | None = None) -> Decision:
        """Decide where `text` should be handled (pure function of text + recent channel history)."""
        stripped = text.strip()
        low = stripped.lower().strip(" .!?")
        if channel and low in self.yes_no:
            with self._lock:
                last = self._last_target.get(channel)
            if last and last[0] == "laptop" and time.monotonic() - last[1] <= float(self.config.get("cloud.followup_seconds", 180)):
                return Decision("laptop", "custom", {"text": stripped}, "follow-up to a laptop request")
        if self.verb_re:
            match = self.verb_re.match(stripped)
            if match:
                app = self.known_app(match.group(2))
                if app:
                    verb = match.group(1).lower()
                    task_type = "close_app" if verb in ("close", "quit", "kill") else "open_app"
                    return Decision("laptop", task_type, {"text": stripped, "app": app, "verb": verb}, f"app '{app}'")
        for pattern in self.laptop_patterns:
            if pattern.search(stripped):
                return Decision("laptop", self._type_for(stripped), {"text": stripped}, f"pattern {pattern.pattern[:40]}")
        return Decision("cloud", reason="no laptop pattern")

    # ------------------------------------------------------------ dispatch
    async def handle(self, text: str, channel_id: int | None = None, author_id: int | None = None,
                     source: str = "discord") -> str:
        """Route one message and return the immediate reply for the user."""
        channel = str(channel_id) if channel_id is not None else None
        decision = self.classify(text, channel)
        if channel:
            with self._lock:
                self._last_target[channel] = (decision.target, time.monotonic())
        log_action("cloud", "Routed message", target=decision.target, type=decision.task_type, reason=decision.reason)

        if decision.target == "cloud":
            return await self.brain.respond(text, source=source)

        if not queue.is_configured():
            return self.config.message("cloud_not_configured") + " (UPSTASH_REDIS_URL / UPSTASH_REDIS_TOKEN)"
        online = heartbeat.is_online()
        payload = dict(decision.payload, channel_id=channel_id, author_id=author_id, live=online, source=source)
        priority = "urgent" if re.search(r"\burgent(ly)?\b|\basap\b|\bright now\b", text, re.I) else "normal"
        task = queue.enqueue_task(decision.task_type, payload, priority)
        if task is None:
            return self.config.message("error_reply")
        if online:
            self.live_pending.set()
            return self.config.message("cloud_forwarded")
        return self.config.message("cloud_queued")

    async def discord_handler(self, text: str, message: Any) -> str:
        """Adapter for JarvisDiscordBot.handler (receives the discord.Message)."""
        return await self.handle(text, channel_id=getattr(message.channel, "id", None),
                                 author_id=getattr(message.author, "id", None), source="discord")

    def pull_tasks(self, check_redis: bool = False) -> list[dict[str, Any]]:
        """
        Tasks for the polling laptop. Reads Redis only if a live task was queued
        (or check_redis=True, e.g. after a cloud restart) — keeps Upstash usage tiny.
        """
        if not (self.live_pending.is_set() or check_redis):
            return []
        self.live_pending.clear()
        tasks = queue.dequeue_all_tasks()
        if tasks:
            logger.info("Handing {} task(s) to the laptop", len(tasks))
        return tasks
