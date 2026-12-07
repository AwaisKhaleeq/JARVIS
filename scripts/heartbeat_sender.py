"""
scripts/heartbeat_sender.py — the laptop's side of the cloud link (Phase 6A).

Used inside main.py (a background thread — not a separate process):

  CloudLink        small HTTP client for the cloud endpoints (CLOUD_URL + CLOUD_SECRET header)
  HeartbeatSender  daemon thread:
                     * POST /heartbeat every cloud.heartbeat_interval_seconds (60) with laptop status
                     * GET  /tasks/pull every cloud.poll_interval_seconds (5); runs each task with the
                       TaskExecutor from scripts/queue_drain.py and POSTs the result back
                       (the cloud relays it to the Discord channel the request came from)
  CloudNotifier    drop-in replacement for the laptop Discord service: notify()/ask() go
                   through the cloud's bot. The laptop never opens its own Discord
                   connection while the cloud is configured (the cloud bot is authoritative).

The laptop always initiates: the cloud can't reach a laptop behind NAT, so
"forwarding" a live task means the laptop picks it up on its next poll (≤ 5 s).

Standalone (for testing): python scripts/heartbeat_sender.py --once
"""

from __future__ import annotations

import argparse
import asyncio
import platform
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed

from loguru import logger  # noqa: E402

from core.config import Config  # noqa: E402
from core.logger import log_action  # noqa: E402


class CloudLink:
    """HTTP client for the cloud layer. Every method logs errors and returns an empty result."""

    def __init__(self, config: Config) -> None:
        """Read CLOUD_URL / CLOUD_SECRET (variable names from config.yaml cloud:)."""
        self.config = config
        self.url = config.secret("cloud.railway_url_env").rstrip("/")
        self.secret = config.secret("cloud.secret_env")
        self.header = str(config.get("cloud.secret_header", "X-Jarvis-Secret"))
        self.timeout = float(config.get("cloud.request_timeout_seconds", 15))
        self.last_ok: float = 0.0
        self.last_error: str | None = None

    def configured(self) -> bool:
        """True if cloud.enabled and both CLOUD_URL and CLOUD_SECRET are set."""
        return bool(self.config.get("cloud.enabled", False) and self.url and self.secret)

    def _request(self, method: str, path: str, timeout: float | None = None, **kwargs: Any) -> Any:
        """Call the cloud; return parsed JSON or None (error logged at most once per change)."""
        import requests

        if not self.configured():
            return None
        try:
            response = requests.request(method, f"{self.url}{path}", headers={self.header: self.secret},
                                        timeout=timeout or self.timeout, **kwargs)
            if response.status_code >= 400:
                raise RuntimeError(f"HTTP {response.status_code}: {response.text[:120]}")
            self.last_ok, self.last_error = time.time(), None
            return response.json() if response.content else {}
        except Exception as exc:
            message = f"{method} {path}: {exc}"
            if message != self.last_error:
                logger.warning("Cloud request failed — {}", message)
            self.last_error = message
            return None

    def health(self) -> dict[str, Any] | None:
        """GET /health (public)."""
        return self._request("GET", "/health")

    def heartbeat(self, status: dict[str, Any]) -> dict[str, Any] | None:
        """POST /heartbeat; returns {"ok", "pending_tasks"} or None."""
        return self._request("POST", "/heartbeat", json={"status": status})

    def laptop_status(self) -> dict[str, Any] | None:
        """GET /laptop-status."""
        return self._request("GET", "/laptop-status")

    def pull_tasks(self, check: bool = False) -> list[dict[str, Any]]:
        """GET /tasks/pull — tasks the cloud has for this laptop ([] on error)."""
        data = self._request("GET", "/tasks/pull", params={"check": "1"} if check else None)
        return list((data or {}).get("tasks") or [])

    def post_result(self, task: dict[str, Any], text: str) -> bool:
        """POST /tasks/result so the cloud replies in the original Discord channel."""
        return bool((self._request("POST", "/tasks/result", json={"task": task, "text": text}) or {}).get("sent"))

    def notify(self, message: str, urgent: bool = False, announce: bool = False) -> bool:
        """POST /notify — Discord message via the cloud bot."""
        payload = {"message": message, "urgent": urgent, "announce": announce}
        return bool((self._request("POST", "/notify", json=payload) or {}).get("sent"))

    def alert(self, key: str, title: str, message: str, severity: str) -> bool:
        """POST /alert — the cloud escalates (Discord DM, ntfy, phone call) with its own credentials."""
        payload = {"key": key, "title": title, "message": message, "severity": severity}
        return bool((self._request("POST", "/alert", json=payload) or {}).get("ok"))

    def ask(self, question: str, timeout: float | None = None) -> str | None:
        """POST /ask — waits for the user's Discord answer (None on timeout/error)."""
        limit = float(timeout or self.config.get("cloud.ask_timeout_seconds", 300))
        data = self._request("POST", "/ask", json={"question": question, "timeout": limit}, timeout=limit + 15)
        return (data or {}).get("answer")


class CloudNotifier:
    """
    Stands in for interfaces.discord.bot.DiscordService on the laptop when the
    cloud is configured: same notify()/ask()/status()/start()/stop() interface,
    but every message goes through the cloud's (authoritative) Discord bot.
    """

    def __init__(self, link: CloudLink) -> None:
        """Wrap a CloudLink."""
        self.link = link

    def start(self) -> None:
        """Nothing to connect — the cloud holds the Discord connection."""
        logger.info("Discord handled by the cloud layer ({}); laptop bot not started", self.link.url)

    async def stop(self) -> None:
        """Tell Discord the laptop is going offline (best effort)."""
        await asyncio.to_thread(self.link.notify, self.link.config.message("offline"), False, True)

    async def notify(self, text: str, urgent: bool = False) -> bool:
        """Proactive Discord message via the cloud (rate limit applies there)."""
        return await asyncio.to_thread(self.link.notify, text, urgent)

    async def ask(self, question: str, timeout: float | None = None) -> str | None:
        """Ask on Discord via the cloud and wait for the answer."""
        return await asyncio.to_thread(self.link.ask, question, timeout)

    async def send_to_channel(self, channel_id: int, text: str) -> bool:
        """Channel-specific sends are done by the cloud; send to the JARVIS channel instead."""
        return await asyncio.to_thread(self.link.notify, text, False, True)

    def status(self) -> dict[str, Any]:
        """Status for /api/status and the web UI pill."""
        recent = bool(self.link.last_ok) and time.time() - self.link.last_ok < 180
        return {"connected": recent, "via": "cloud", "url": self.link.url, "error": self.link.last_error}


class HeartbeatSender(threading.Thread):
    """Daemon thread: heartbeat every 60 s, task poll every 5 s, execute + report results."""

    def __init__(self, link: CloudLink, status_fn: Callable[[], dict[str, Any]],
                 executor: Callable[[dict[str, Any]], str] | None = None) -> None:
        """`status_fn` builds the heartbeat payload; `executor(task) -> reply text` runs tasks."""
        super().__init__(name="jarvis-cloud-heartbeat", daemon=True)
        self.link = link
        self.status_fn = status_fn
        self.executor = executor
        self.interval = float(link.config.get("cloud.heartbeat_interval_seconds", 60))
        self.poll_interval = float(link.config.get("cloud.poll_interval_seconds", 5))
        self._stop_event = threading.Event()
        self.beats = 0
        # Tasks run on their own worker, one at a time and in order, so a long one (up to minutes)
        # never stops the heartbeat: the cloud then wrongly thought the laptop had died (and could
        # phone you about it).
        self._tasks: "queue.Queue[dict[str, Any] | None]" = queue.Queue()
        self._worker = threading.Thread(target=self._work, name="jarvis-cloud-tasks", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        """Ask the thread to exit after its current step."""
        self._stop_event.set()
        self._tasks.put(None)

    def _work(self) -> None:
        """Task worker: run queued tasks in order until stopped."""
        while True:
            task = self._tasks.get()
            if task is None:
                return
            self._run_tasks([task])

    def beat(self) -> dict[str, Any] | None:
        """Send one heartbeat now (also used by --once)."""
        try:
            status = self.status_fn()
        except Exception as exc:
            status = {"online": True, "error": f"status failed: {exc}"}
        reply = self.link.heartbeat(status)
        if reply is not None:
            self.beats += 1
        return reply

    def _run_tasks(self, tasks: list[dict[str, Any]]) -> None:
        """Execute pulled tasks one by one and report each result back."""
        for task in tasks:
            if self.executor is None:
                logger.warning("Task {} received but no executor is configured", task.get("id"))
                continue
            try:
                text = self.executor(task)
            except Exception as exc:  # executor never raises, but be safe
                logger.exception("Task {} failed: {}", task.get("id"), exc)
                text = self.link.config.message("error_reply")
            self.link.post_result(task, text)
            log_action("cloud", "Ran live task", type=task.get("type"), id=str(task.get("id", ""))[:8])

    def run(self) -> None:
        """Thread body (see class docstring). Never raises."""
        next_beat = 0.0
        log_action("cloud", "Heartbeat sender started", url=self.link.url)
        while not self._stop_event.is_set():
            now = time.monotonic()
            check = False
            if now >= next_beat:
                reply = self.beat()
                next_beat = now + self.interval
                check = bool(reply and int(reply.get("pending_tasks") or 0) > 0)
            tasks = self.link.pull_tasks(check=check)
            for task in tasks or []:
                self._tasks.put(task)  # the worker runs it; this loop keeps beating
            self._stop_event.wait(self.poll_interval)


def laptop_status(app_state: Any | None = None) -> dict[str, Any]:
    """Heartbeat payload: online, hostname, Groq connected, loaded skills, voice/vision state."""
    status: dict[str, Any] = {"online": True, "hostname": platform.node()}
    if app_state is not None:
        brain = getattr(app_state, "brain", None)
        skills = getattr(app_state, "skills", None)
        voice = getattr(app_state, "voice", None)
        status["groq_connected"] = bool(brain and brain.client is not None)
        status["skills"] = [s.name for s in skills.skills] if skills else []
        status["voice_ready"] = bool(voice and voice.ready)
        status["vision_active"] = bool(getattr(app_state, "vision_active", False))
    try:  # lets the cloud say "last battery 6%" if the laptop goes silent
        import psutil

        battery = psutil.sensors_battery()
        if battery is not None:
            status["battery_percent"] = int(round(battery.percent))
            status["plugged_in"] = bool(battery.power_plugged)
    except Exception:
        pass
    return status


def main() -> int:
    """Standalone: send one heartbeat (--once) or keep beating until Ctrl+C."""
    from core.config import load_config
    from core.logger import setup_logging

    config = load_config()
    setup_logging(config)
    parser = argparse.ArgumentParser(description="Send JARVIS heartbeats to the cloud")
    parser.add_argument("--once", action="store_true", help="send a single heartbeat and exit")
    args = parser.parse_args()
    link = CloudLink(config)
    if not link.configured():
        print(config.message("cloud_not_configured"))
        return 1
    sender = HeartbeatSender(link, laptop_status)
    if args.once:
        reply = sender.beat()
        print("Heartbeat:", "OK" if reply is not None else f"FAILED ({link.last_error})", reply or "")
        return 0 if reply is not None else 1
    print(f"Sending heartbeats to {link.url} every {sender.interval:.0f}s (Ctrl+C to stop)")
    sender.start()
    try:
        while sender.is_alive():
            sender.join(1)
    except KeyboardInterrupt:
        sender.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
