"""
interfaces/web_ui/security.py — keeps the local web UI / API usable ONLY by you on this laptop.

The server listens on 127.0.0.1, but any website open in your browser can still try to talk to
it: open ws://localhost:8080/ws and drive JARVIS (even answer its own "yes" confirmations),
POST to /api/..., or use DNS rebinding (evil.com resolving to 127.0.0.1). One ASGI middleware,
in front of every HTTP request and WebSocket, stops that:

  * Host check (DNS rebinding): only localhost / 127.0.0.1 / [::1] (+ server.allowed_hosts).
  * Origin check: a WebSocket, or any request that changes something (POST/PUT/PATCH/DELETE),
    coming from another website is refused. Scripts without an Origin header (curl, Python)
    still work; so do the HUD in Edge app mode and a normal tab.
  * Fetch-metadata: requests a browser marks as cross-site are refused, except plain page
    navigations (clicking a link to the HUD).
  * Security headers on every response: Content-Security-Policy (only this server's scripts,
    Google Fonts), no framing (clickjacking of the YES button), nosniff, no referrer, no caching
    of API data.
  * WebSocket messages larger than server.max_ws_message_bytes are dropped.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable

from loguru import logger

from core.config import Config

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]

_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _header(scope: Scope, name: bytes) -> str:
    """One request header (lower-case name) as text, '' if absent."""
    for key, value in scope.get("headers") or []:
        if key == name:
            return value.decode("latin-1")
    return ""


class LocalOnlyMiddleware:
    """Host / Origin / fetch-metadata checks plus security headers (see the module docstring)."""

    def __init__(self, app: Callable, config: Config) -> None:
        self.app = app
        port = int(config.get("server.port", 8080))
        names = ["localhost", "127.0.0.1", "[::1]"] + [str(h) for h in (config.get("server.allowed_hosts") or [])]
        self.hosts = {h.lower() for h in names} | {f"{h.lower()}:{port}" for h in names}
        self.origins = {f"{scheme}://{h}" for scheme in ("http", "https") for h in self.hosts}
        self.max_ws = int(config.get("server.max_ws_message_bytes", 65536))
        connect = " ".join(f"ws://{h}" for h in sorted(self.hosts) if ":" in h)
        self.csp = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; img-src 'self' blob: data:; "
            f"connect-src 'self' {connect}; frame-ancestors 'none'; object-src 'none'; base-uri 'none'; "
            "form-action 'self'")

    def _refusal(self, scope: Scope) -> str | None:
        """Why this request must be refused, or None."""
        host = _header(scope, b"host").lower()
        if host not in self.hosts:
            return f"host {host!r}"
        origin = _header(scope, b"origin").lower()
        changes = scope["type"] == "websocket" or scope.get("method", "GET").upper() not in _SAFE_METHODS
        if origin and origin != "null" and origin not in self.origins and changes:
            return f"origin {origin!r}"
        if origin == "null" and changes:
            return "origin null (sandboxed page / file)"
        site = _header(scope, b"sec-fetch-site").lower()
        mode = _header(scope, b"sec-fetch-mode").lower()
        if site == "cross-site" and not (mode == "navigate" and not changes):
            return "cross-site request"
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        reason = self._refusal(scope)
        if reason:
            logger.warning("Web UI: refused {} {} ({})", scope["type"], scope.get("path"), reason)
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            else:
                await send({"type": "http.response.start", "status": 403,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": b"Forbidden"})
            return
        if scope["type"] == "websocket":
            await self.app(scope, self._limit_ws(receive), send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                extra = [(b"content-security-policy", self.csp.encode()), (b"x-frame-options", b"DENY"),
                         (b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                         (b"cross-origin-opener-policy", b"same-origin"),
                         (b"permissions-policy", b"camera=(), geolocation=(), microphone=(self)")]
                if scope.get("path", "").startswith("/api/"):
                    extra.append((b"cache-control", b"no-store"))
                headers += [(k, v) for k, v in extra if k not in present]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)

    def _limit_ws(self, receive: Receive) -> Receive:
        """Drop oversized WebSocket messages (a chat message is a few hundred bytes)."""
        async def limited() -> dict[str, Any]:
            while True:
                message = await receive()
                if message.get("type") == "websocket.receive":
                    size = len(message.get("text") or "") + len(message.get("bytes") or b"")
                    if size > self.max_ws:
                        logger.warning("Web UI: dropped a {}-byte WebSocket message", size)
                        continue
                return message

        return limited
