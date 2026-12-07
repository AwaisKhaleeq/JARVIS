"""
cloud/guard.py — protection for the internet-facing cloud service (ASGI middleware).

  * Request size: bodies over cloud.max_body_bytes are refused (413).
  * Rate limit per client address: cloud.rate_limit_per_minute requests (the laptop needs ~15).
  * Wrong-secret lockout: an address that fails the X-Jarvis-Secret check
    cloud.auth_fail_limit times within 10 minutes is blocked for cloud.auth_block_minutes.
  * Security headers on every response.

Behind a proxy (Caddy, Railway) the client address is the LAST X-Forwarded-For entry: the one
the proxy itself added (earlier entries are whatever the client claimed).
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Any, Awaitable, Callable

from loguru import logger

from core.config import Config

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]


class CloudGuard:
    """Size limit, per-address rate limit, wrong-secret lockout, security headers."""

    def __init__(self, app: Callable, config: Config) -> None:
        self.app = app
        self.max_body = int(config.get("cloud.max_body_bytes", 65536))
        self.per_minute = int(config.get("cloud.rate_limit_per_minute", 120))
        self.fail_limit = int(config.get("cloud.auth_fail_limit", 10))
        self.block_seconds = float(config.get("cloud.auth_block_minutes", 15)) * 60
        self._hits: dict[str, deque] = defaultdict(deque)
        self._fails: dict[str, deque] = defaultdict(deque)
        self._blocked: dict[str, float] = {}

    @staticmethod
    def _client(scope: Scope) -> str:
        for key, value in scope.get("headers") or []:
            if key == b"x-forwarded-for":
                parts = [p.strip() for p in value.decode("latin-1").split(",") if p.strip()]
                if parts:
                    return parts[-1]
        client = scope.get("client") or ("unknown", 0)
        return str(client[0])

    async def _refuse(self, send: Send, status: int, text: str) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
        await send({"type": "http.response.body", "body": text.encode()})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        now = time.monotonic()
        ip = self._client(scope)
        if self._blocked.get(ip, 0) > now:
            await self._refuse(send, 429, "Too many failed attempts")
            return
        hits = self._hits[ip]
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= self.per_minute:
            await self._refuse(send, 429, "Too many requests")
            return
        hits.append(now)
        for key, value in scope.get("headers") or []:
            if key == b"content-length" and value.isdigit() and int(value) > self.max_body:
                await self._refuse(send, 413, "Request too large")
                return
        if len(self._hits) > 5000:  # forget idle addresses
            for old in [k for k, v in self._hits.items() if not v or now - v[-1] > 120][:2500]:
                self._hits.pop(old, None)

        async def watch(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                if message["status"] == 401:
                    fails = self._fails[ip]
                    fails.append(now)
                    while fails and now - fails[0] > 600:
                        fails.popleft()
                    if len(fails) >= self.fail_limit:
                        self._blocked[ip] = now + self.block_seconds
                        fails.clear()
                        logger.warning("Cloud: blocked {} for {:.0f} min after repeated wrong secrets", ip,
                                       self.block_seconds / 60)
                headers = list(message.get("headers") or [])
                headers += [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer"), (b"cache-control", b"no-store")]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, watch)
