"""
cloud/bot.py — the always-online Discord bot (the authoritative one).

It is the SAME bot class as interfaces/discord/bot.py (same DM/channel/mention
rules, owner filter, rate-limited notify(), ask(), "JARVIS online, sir." on
start), with one difference: incoming messages go to cloud/router.py instead
of straight to a brain. The router answers in the cloud, forwards to the
online laptop, or queues the task.

This is the only bot that answers chat. When CLOUD_URL is set the laptop sends
notifications through it via POST /notify and POST /ask (see cloud/main.py), and
connects a second, voice-only session with the same token just for voice calls
and screen share (cloud.laptop_voice_bot). This bot never joins voice.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from cloud.brain import CloudBrain
from cloud.router import Router
from core.config import Config
from interfaces.discord.bot import DiscordService


class CloudBot:
    """Owns the Discord connection in the cloud and wires it to the router."""

    def __init__(self, config: Config, brain: CloudBrain, router: Router) -> None:
        """Create the shared DiscordService and plug the router in as its message handler."""
        self.config = config
        self.service = DiscordService(config, brain.brain, brain.events)
        if self.service.bot is not None:
            self.service.bot.handler = router.discord_handler
            self.service.bot.voice_join_handler = self._owner_joined_voice

    async def _owner_joined_voice(self, channel: Any) -> None:
        """
        You joined a voice channel. The cloud has no voice: the laptop's voice-only bot joins
        (and shares the screen) when it's on. If it's off, say so in the call's chat.
        """
        from cloud import heartbeat

        if heartbeat.is_online():
            return
        text = str(self.config.get("cloud.laptop_offline_call_message") or
                   "💤 Your laptop is off, sir, so I can't join the call or share its screen. "
                   "Text me in #jarvis and I'll handle what I can from the cloud.")
        try:
            await channel.send(text)
        except Exception as exc:
            logger.debug("Couldn't post in the voice chat: {}", exc)
            await self.announce(text)

    def start(self) -> None:
        """Connect to Discord in the background (no-op without DISCORD_BOT_TOKEN)."""
        self.service.start()

    async def stop(self) -> None:
        """Say goodbye and disconnect."""
        await self.service.stop()

    async def notify(self, text: str, urgent: bool = False) -> bool:
        """Proactive message (rate-limited unless urgent). Returns True if sent."""
        return await self.service.notify(text, urgent=urgent)

    async def ask(self, question: str, timeout: float | None = None) -> str | None:
        """Ask the user a question on Discord and wait for the reply (None on timeout)."""
        return await self.service.ask(question, timeout=timeout)

    async def announce(self, text: str) -> bool:
        """
        Post to the JARVIS channel / owner DM without the proactive rate limit or the
        URGENT prefix — for replies the user is waiting for (laptop results, drain summary).
        """
        bot = self.service.bot
        if bot is None or not bot.is_ready():
            logger.warning("Discord not connected; message dropped: {}", text[:80])
            return False
        return await bot._send_proactive(text)  # pylint: disable=protected-access

    async def alert_owner(self, text: str) -> bool:
        """DM the owner (phone push) — used by the alert system."""
        return await self.service.alert_owner(text)

    async def send_to_channel(self, channel_id: int | None, text: str) -> bool:
        """
        Deliver a laptop result to the channel the request came from.

        Falls back to the JARVIS channel / owner DM when the channel is unknown or unreachable.
        """
        if channel_id:
            if await self.service.send_to_channel(int(channel_id), text):
                return True
            logger.warning("Falling back to the JARVIS channel for {}", channel_id)
        return await self.announce(text)

    def status(self) -> dict[str, Any]:
        """Connection status for /health."""
        return self.service.status()
