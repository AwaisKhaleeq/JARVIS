"""
core/events.py — the event bus and global status tracker.

Interfaces run in different places: the web UI is a WebSocket on the asyncio
loop, the Discord bot is an asyncio task, and the voice pipeline is a separate
thread (audio I/O is blocking). The EventBus lets any of them broadcast
events such as status changes ("listening", "thinking", "speaking") or a
conversation that happened over voice/Discord, and every connected web UI
client receives them in real time.

Thread safety: call `publish()` from the event loop, or `publish_threadsafe()`
from any other thread (e.g. the voice pipeline).
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

STATUS_IDLE = "idle"
STATUS_LISTENING = "listening"
STATUS_THINKING = "thinking"
STATUS_SPEAKING = "speaking"


class EventBus:
    """Fan-out of JSON-serialisable events to any number of subscriber queues."""

    def __init__(self) -> None:
        """Create an empty bus. `bind_loop()` must be called once the loop is running."""
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.status: str = STATUS_IDLE
        self.status_source: str = ""

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the main asyncio loop so other threads can publish onto it."""
        self._loop = loop

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """The main asyncio loop (None before startup)."""
        return self._loop

    @property
    def has_subscribers(self) -> bool:
        """True while at least one web UI / HUD is connected (cheap check before publishing extras)."""
        return bool(self._subscribers)

    def subscribe(self) -> asyncio.Queue:
        """Register a new subscriber and return its queue of events."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        """Remove a subscriber queue (safe if it was never registered)."""
        self._subscribers.discard(queue)

    def publish(self, event: dict[str, Any]) -> None:
        """Send an event to every subscriber. Must be called on the event loop thread."""
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                # A stalled browser tab must never block JARVIS; drop its event.
                logger.debug("Event queue full; dropping event for one subscriber")
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("Failed to deliver event: {}", exc)

    def publish_threadsafe(self, event: dict[str, Any]) -> None:
        """Send an event from any thread by scheduling `publish` on the main loop."""
        if self._loop is None or self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self.publish, event)
        except RuntimeError:
            pass  # loop is shutting down

    def set_status(self, status: str, source: str = "") -> None:
        """Update the global JARVIS status and broadcast it (event-loop thread)."""
        self.status, self.status_source = status, source
        self.publish({"type": "status", "status": status, "source": source})

    def set_status_threadsafe(self, status: str, source: str = "") -> None:
        """Update the global status from a non-loop thread (used by the voice pipeline)."""
        if self._loop is None or self._loop.is_closed():
            return
        try:
            self._loop.call_soon_threadsafe(self.set_status, status, source)
        except RuntimeError:
            pass
