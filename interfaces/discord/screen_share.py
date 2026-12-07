"""
interfaces/discord/screen_share.py — show your laptop screen while you're on a Discord call.

Discord's bot API can't "Go Live" (only user accounts can stream video, and a selfbot
breaks Discord's rules), so while you're in a call with JARVIS it shares the screen two ways:

  1. A private live link (~6 fps): a tiny view-only web server on 127.0.0.1
     (discord.screen_share.port) exposed through a free Cloudflare quick tunnel
     (cloudflared, downloaded on first use). The URL carries a random key and dies when
     the call ends. Only the screen image is served — never the JARVIS web UI or API.
  2. A screenshot in the voice channel's chat, edited in place every few seconds.

Private windows (vision.private_window_keywords) and a locked laptop show nothing.
While sharing, Gemini Live also watches the screen (SCREEN_WATCH) so "click that"
works; the previous setting is restored afterwards. Never raises.
"""

from __future__ import annotations

import asyncio
import hmac
import io
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from typing import Any

import discord
from loguru import logger

from core.config import Config
from core.logger import log_action

_CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"
_TUNNEL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>JARVIS screen</title>
<style>html,body{margin:0;height:100%;background:#05080c;color:#7fd8ff;font:14px system-ui,sans-serif}
img{width:100%;height:100%;object-fit:contain;display:block}#s{position:fixed;top:8px;left:8px;opacity:.7}</style>
</head><body><img id="v" alt=""><div id="s">connecting…</div><script>
const k=new URLSearchParams(location.search).get("k"),v=document.getElementById("v"),s=document.getElementById("s");
async function tick(){try{const r=await fetch("live.jpg?k="+encodeURIComponent(k)+"&t="+Date.now(),{cache:"no-store"});
if(r.status===200){const u=URL.createObjectURL(await r.blob()),o=v.src;v.src=u;if(o)URL.revokeObjectURL(o);s.textContent="";}
else if(r.status===204){s.textContent="screen hidden (private window or locked)";}
else{s.textContent="share ended";return;}}catch(e){s.textContent="reconnecting…";}setTimeout(tick,%INTERVAL%);}
tick();</script></body></html>"""


def _settings(config: Config) -> dict[str, Any]:
    """The discord.screen_share section of config.yaml."""
    return dict(config.get("discord.screen_share") or {})


def _cloudflared(config: Config) -> str | None:
    """Path to cloudflared: config, PATH, or models/cloudflared.exe (downloaded on first use)."""
    configured = str(_settings(config).get("cloudflared_path") or "").strip()
    if configured and os.path.isfile(configured):
        return configured
    found = shutil.which("cloudflared")
    if found:
        return found
    local = os.path.join(_ROOT, "models", "cloudflared.exe")
    if os.path.isfile(local):
        return local
    if not _settings(config).get("auto_download_cloudflared", True):
        return None
    try:
        import urllib.request

        logger.info("Downloading cloudflared (one time) for the live screen link...")
        tmp = local + ".part"
        urllib.request.urlretrieve(_CLOUDFLARED_URL, tmp)
        os.replace(tmp, local)
        return local
    except Exception as exc:
        logger.warning("Couldn't download cloudflared: {}", exc)
        return None


class ScreenShare:
    """Live link + in-chat screenshots for one call. Use `async with ScreenShare(...)`."""

    def __init__(self, client: discord.Client, config: Config, channel: discord.VoiceChannel) -> None:
        """`channel` is the voice channel of the call (its text chat gets the link and screenshots)."""
        self.client = client
        self.config = config
        self.channel = channel
        self.s = _settings(config)
        self.key = secrets.token_urlsafe(24)
        self._frame: tuple[float, bytes | None] = (0.0, None)
        self._frame_lock = asyncio.Lock()
        self._runner: Any = None
        self._tunnel: subprocess.Popen | None = None
        self._tasks: list[asyncio.Task] = []
        self._messages: list[discord.Message] = []
        self._watch_before: bool | None = None

    # ------------------------------------------------------------ lifecycle
    async def __aenter__(self) -> "ScreenShare":
        """Start sharing in the background (the call doesn't wait for the tunnel)."""
        if self.s.get("enabled", True):
            self._set_watch(True)
            self._tasks.append(asyncio.create_task(self._start_link(), name="jarvis-screen-link"))
            if self.s.get("discord_frames", True):
                self._tasks.append(asyncio.create_task(self._post_frames(), name="jarvis-screen-frames"))
            log_action("discord", "Screen share started", channel=self.channel.name)
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        """Stop everything: tunnel, server, screenshots; tidy the chat."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._tunnel is not None:
            try:
                self._tunnel.terminate()
            except Exception:
                pass
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass
        if self.s.get("delete_on_end", True):
            for message in self._messages:
                try:
                    await message.delete()
                except Exception:
                    pass
        self._set_watch(None)
        if self._tasks:
            log_action("discord", "Screen share ended", channel=self.channel.name)

    def _set_watch(self, on: bool | None) -> None:
        """Let Gemini Live see the screen during the call (None = restore what it was)."""
        if not self.s.get("jarvis_sees_screen", True):
            return
        try:
            from voice.live import SCREEN_WATCH

            if on is None:
                if self._watch_before is not None:
                    SCREEN_WATCH["on"] = self._watch_before
            else:
                self._watch_before = bool(SCREEN_WATCH["on"])
                SCREEN_WATCH["on"] = on
        except Exception as exc:
            logger.debug("Screen watch toggle failed: {}", exc)

    # --------------------------------------------------------------- frames
    async def _jpeg(self, max_age: float, width: int) -> bytes | None:
        """The latest screen JPEG (None while private/locked), captured at most every `max_age` s."""
        from interfaces.web_ui.hud import _screen_jpeg

        async with self._frame_lock:
            at, jpeg = self._frame
            if time.monotonic() - at >= max_age:
                try:
                    jpeg = await asyncio.to_thread(_screen_jpeg, width)
                except Exception as exc:
                    logger.debug("Screen capture failed: {}", exc)
                    jpeg = None
                self._frame = (time.monotonic(), jpeg)
            return jpeg

    async def _send(self, **kwargs: Any) -> discord.Message | None:
        """Post in the call's own chat; fall back to the JARVIS channel."""
        targets: list[Any] = [self.channel]
        home_id = self.config.get("jarvis.discord_channel_id")
        if str(home_id or "").isdigit():
            targets.append(self.client.get_channel(int(home_id)))
        for target in targets:
            if target is None:
                continue
            try:
                message = await target.send(**kwargs)
                self._messages.append(message)
                return message
            except discord.HTTPException as exc:
                logger.debug("Couldn't post in {}: {}", getattr(target, "name", target), exc)
        return None

    async def _post_frames(self) -> None:
        """Keep one screenshot message in the call chat up to date."""
        interval = max(1.5, float(self.s.get("discord_interval_seconds", 2.5)))
        width = int(self.s.get("width", 1600))
        caption = str(self.s.get("frames_caption") or "🖥️ Your screen (updates every few seconds)")
        hidden = str(self.s.get("hidden_caption") or "🔒 Screen hidden (private window or locked)")
        message: discord.Message | None = None
        shown: bytes | None = None
        try:
            while True:
                jpeg = await self._jpeg(interval / 2, width)
                try:
                    if message is None:
                        if jpeg is None:
                            message = await self._send(content=hidden)
                        else:
                            message = await self._send(content=caption, file=discord.File(io.BytesIO(jpeg), "screen.jpg"))
                    elif jpeg is None and shown is not None:
                        await message.edit(content=hidden, attachments=[])
                    elif jpeg is not None and jpeg != shown:
                        await message.edit(content=caption, attachments=[discord.File(io.BytesIO(jpeg), "screen.jpg")])
                    shown = jpeg
                except discord.HTTPException as exc:
                    logger.debug("Screen frame update failed: {}", exc)
                if message is None:
                    return  # nowhere to post
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------ live link
    async def _start_link(self) -> None:
        """Serve the view-only page on localhost, tunnel it, and post the link."""
        try:
            from aiohttp import web

            port = int(self.s.get("port", 8091))
            fps = max(1.0, float(self.s.get("link_fps", 6)))
            width = int(self.s.get("width", 1600))

            def allowed(request: Any) -> bool:
                return hmac.compare_digest(str(request.query.get("k", "")).encode(), self.key.encode())  # bytes: non-ASCII can't crash it

            async def page(request: Any) -> Any:
                if not allowed(request):
                    return web.Response(status=404)
                html = _PAGE.replace("%INTERVAL%", str(int(1000 / fps)))
                return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

            async def frame(request: Any) -> Any:
                if not allowed(request):
                    return web.Response(status=404)
                jpeg = await self._jpeg(1 / fps, width)
                if jpeg is None:
                    return web.Response(status=204)
                return web.Response(body=jpeg, content_type="image/jpeg", headers={"Cache-Control": "no-store"})

            app = web.Application()
            app.router.add_get("/live", page)
            app.router.add_get("/live.jpg", frame)
            self._runner = web.AppRunner(app, access_log=None)
            await self._runner.setup()
            await web.TCPSite(self._runner, "127.0.0.1", port).start()

            exe = await asyncio.to_thread(_cloudflared, self.config)
            if exe is None:
                await self._send(content=str(self.s.get("no_tunnel_message") or
                                             "🖥️ Live screen link unavailable (cloudflared missing); screenshots below."))
                return
            url = await asyncio.to_thread(self._open_tunnel, exe, port)
            if url is None:
                await self._send(content="🖥️ Couldn't open the live screen link this time; screenshots below.")
                return
            text = str(self.s.get("link_message") or "🖥️ Live screen → {url}").format(url=f"{url}/live?k={self.key}")
            await self._send(content=text, suppress_embeds=True)
            log_action("discord", "Live screen link posted")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error("Live screen link failed: {}", exc)

    def _open_tunnel(self, exe: str, port: int) -> str | None:
        """Start a Cloudflare quick tunnel to the local port; return its https URL (blocking)."""
        self._tunnel = subprocess.Popen(
            [exe, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        found: dict[str, str] = {}
        ready = threading.Event()

        def read() -> None:
            """cloudflared logs to stderr; keep draining it so the pipe never fills."""
            for line in self._tunnel.stderr:  # type: ignore[union-attr]
                match = _TUNNEL_RE.search(line)
                if match and not ready.is_set():
                    found["url"] = match.group(0)
                    ready.set()
            ready.set()

        threading.Thread(target=read, name="jarvis-cloudflared", daemon=True).start()
        ready.wait(float(self.s.get("tunnel_timeout_seconds", 30)))
        url = found.get("url")
        if url:
            time.sleep(float(self.s.get("tunnel_settle_seconds", 3)))  # DNS for a new quick tunnel takes a moment
        return url
