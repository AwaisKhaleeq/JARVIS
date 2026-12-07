"""
interfaces/discord/bot.py — JARVIS on Discord (official bot API, NOT a selfbot).

The bot lives in your private JARVIS server and runs as a background asyncio
task inside the FastAPI process (started from main.py's lifespan).

Two-way chat:
  * DM the bot, write in the configured JARVIS channel, or @mention it —
    every message goes through Brain.respond(), exactly like the web UI.
  * If `jarvis.discord_owner_user_id` is set, only you get answers.

Proactive messages (used by future skills / scheduler, and /api/notify):
  * notify(text, urgent=False) — sends to the configured channel (or your DMs
    if `discord.notify_owner_via_dm`). Rate limited to one per
    `jarvis.discord_proactive_rate_limit_minutes` unless urgent=True.
  * ask(question) — sends a question and waits for your reply.

On startup it posts `messages.online` ("JARVIS online, sir.").
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, AsyncIterator, Awaitable, Callable

import discord
from loguru import logger

from core.brain import Brain
from core.config import Config
from core.events import STATUS_IDLE, STATUS_THINKING, EventBus
from core.logger import log_action


def _parse_id(value: Any) -> int | None:
    """Convert a config value to a Discord snowflake int, or None if unset/placeholder."""
    try:
        text = str(value).strip()
        return int(text) if text.isdigit() else None
    except Exception:
        return None


def split_message(text: str, limit: int) -> list[str]:
    """Split text into Discord-sized chunks, preferring to break on newlines then spaces."""
    chunks: list[str] = []
    remaining = text.strip()
    while len(remaining) > limit:
        cut = remaining.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = remaining.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or [""]


class JarvisDiscordBot(discord.Client):
    """discord.py client that forwards messages to the Brain and sends notifications."""

    def __init__(self, config: Config, brain: Brain, events: EventBus, voice_only: bool = False) -> None:
        """
        Configure intents and read Discord settings from config.yaml.

        voice_only: the laptop's second connection when the cloud bot owns chat (Phase 6A):
        it ignores messages and stays quiet, and only joins your voice calls (+ screen share).
        """
        intents = discord.Intents.default()
        intents.message_content = True  # must also be enabled in the Developer Portal
        intents.dm_messages = True
        super().__init__(intents=intents)
        self.config = config
        self.brain = brain
        self.events = events
        self.channel_id = _parse_id(config.get("jarvis.discord_channel_id"))
        self.owner_id = _parse_id(config.get("jarvis.discord_owner_user_id"))
        self.rate_limit_seconds = float(config.get("jarvis.discord_proactive_rate_limit_minutes", 10)) * 60
        self.max_len = int(config.get("discord.max_message_length", 2000))
        self.respond_in_channel = bool(config.get("discord.respond_in_channel", True))
        self.respond_to_mentions = bool(config.get("discord.respond_to_mentions", True))
        self.notify_via_dm = bool(config.get("discord.notify_owner_via_dm", False))
        self.ask_timeout = float(config.get("discord.ask_timeout_seconds", 300))
        self._last_proactive = 0.0
        self._announced = False
        self._pending_questions: list[asyncio.Future] = []
        #: Phase 6A hook: if set, async handler(text, message) -> reply replaces brain.respond()
        #: (the cloud bot routes messages: answer now, forward to the laptop, or queue).
        self.handler: Callable[[str, discord.Message], Awaitable[str]] | None = None
        self.voice_only = voice_only
        #: If set, replaces auto-joining when you enter a voice channel (the cloud bot has no
        #: voice: it leaves calls to the laptop and only says so when the laptop is off).
        self.voice_join_handler: Callable[[Any], Awaitable[None]] | None = None

    # --------------------------------------------------------------- events
    async def on_ready(self) -> None:
        """Log in confirmation; announce once per process start."""
        logger.info("Discord bot logged in as {} (id {}){}", self.user, getattr(self.user, "id", "?"),
                    " [voice only]" if self.voice_only else "")
        log_action("discord", "Bot connected", user=str(self.user), voice_only=self.voice_only)
        if not self._announced and not self.voice_only:
            self._announced = True
            if self.channel_id is None:
                logger.warning("jarvis.discord_channel_id is not set — proactive messages disabled")
            else:
                await self._send_proactive(self.config.message("online"))

    async def on_message(self, message: discord.Message) -> None:
        """Answer DMs, messages in the JARVIS channel, and @mentions."""
        try:
            if self.voice_only:
                return  # the cloud bot answers chat
            if message.author.bot or (self.user and message.author.id == self.user.id):
                return
            if self.owner_id and message.author.id != self.owner_id:
                return

            is_dm = isinstance(message.channel, discord.DMChannel)
            in_jarvis_channel = self.channel_id is not None and message.channel.id == self.channel_id
            mentioned = self.user is not None and self.user in message.mentions
            if not (is_dm or (in_jarvis_channel and self.respond_in_channel) or
                    (mentioned and self.respond_to_mentions)):
                return

            # A pending ask() consumes the next owner reply instead of the brain.
            if self._pending_questions and (is_dm or in_jarvis_channel):
                future = self._pending_questions.pop(0)
                if not future.done():
                    future.set_result(message.content)
                    log_action("discord", "Received answer to question", chars=len(message.content))
                    return

            text = message.content
            if self.user is not None:
                text = text.replace(f"<@{self.user.id}>", "").replace(f"<@!{self.user.id}>", "").strip()
            if not text:
                return

            log_action("discord", "Received message", dm=is_dm, author=str(message.author))
            self.events.set_status(STATUS_THINKING, "discord")
            try:
                async with message.channel.typing():
                    if self.handler is not None:
                        reply = await self.handler(text, message)
                    else:
                        reply = await self.brain.respond(text, source="discord")
            finally:
                self.events.set_status(STATUS_IDLE, "discord")
            for chunk in split_message(reply, self.max_len):
                await message.channel.send(chunk)
            log_action("discord", "Sent reply", chars=len(reply))
        except discord.HTTPException as exc:
            logger.error("Discord send failed: {}", exc)
        except Exception as exc:
            logger.exception("Error handling Discord message: {}", exc)

    async def on_error(self, event_method: str, *args: Any, **kwargs: Any) -> None:
        """Log errors from discord.py event handlers instead of printing tracebacks."""
        logger.exception("Discord event '{}' raised an error", event_method)

    # ----------------------------------------------------------- proactive
    async def _target(self) -> discord.abc.Messageable | None:
        """Resolve where proactive messages go: owner DM or the configured channel."""
        try:
            if self.notify_via_dm and self.owner_id:
                user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
                return user
            if self.channel_id is None:
                return None
            return self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)
        except Exception as exc:
            logger.error("Could not resolve Discord notification target: {}", exc)
            return None

    async def _send_proactive(self, text: str) -> bool:
        """Send text to the notification target without rate limiting. Returns success."""
        target = await self._target()
        if target is None:
            return False
        try:
            for chunk in split_message(text, self.max_len):
                await target.send(chunk)
            return True
        except Exception as exc:
            logger.error("Proactive Discord message failed: {}", exc)
            return False

    async def notify(self, text: str, urgent: bool = False) -> bool:
        """
        Send a proactive message to the user.

        Limited to one per rate-limit window unless `urgent`. Returns True if sent.
        """
        if not self.is_ready():
            logger.warning("Discord not connected; notification dropped")
            return False
        now = time.monotonic()
        if not urgent and self._last_proactive and now - self._last_proactive < self.rate_limit_seconds:
            log_action("discord", self.config.message("rate_limited"), text=text[:80])
            return False
        body = (self.config.message("urgent_prefix") + text) if urgent else text
        sent = await self._send_proactive(body)
        if sent:
            self._last_proactive = now
            log_action("discord", "Sent proactive message", urgent=urgent, chars=len(text))
        return sent

    async def ask(self, question: str, timeout: float | None = None, urgent: bool = True) -> str | None:
        """
        Ask the user a question and wait for the next reply in the channel/DMs.

        Returns the reply text, or None on timeout / failure. Questions count as
        urgent by default because JARVIS is blocked waiting for the answer.
        """
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_questions.append(future)
        if not await self.notify(self.config.message("question_prefix") + question, urgent=urgent):
            self._pending_questions.remove(future)
            return None
        try:
            return await asyncio.wait_for(future, timeout=timeout or self.ask_timeout)
        except asyncio.TimeoutError:
            log_action("discord", "Question timed out", question=question[:80])
            return None
        finally:
            if future in self._pending_questions:
                self._pending_questions.remove(future)

    async def alert_owner(self, text: str) -> bool:
        """
        Alerts: DM the owner (a direct message triggers a phone push notification).
        Falls back to the JARVIS channel with an @mention if no owner id is set or DMs fail.
        Not rate-limited — alerts have their own cooldown (core/alerts.py).
        """
        if not self.is_ready():
            return False
        if self.owner_id:
            try:
                user = self.get_user(self.owner_id) or await self.fetch_user(self.owner_id)
                for chunk in split_message(text, self.max_len):
                    await user.send(chunk)
                return True
            except Exception as exc:
                logger.warning("Alert DM failed ({}); using the channel", exc)
        mention = f"<@{self.owner_id}> " if self.owner_id else "@here "
        return await self._send_proactive(mention + text)

    async def send_to_channel(self, channel_id: int, text: str) -> bool:
        """Send text to a specific channel or DM channel id (Phase 6A: laptop results). Returns success."""
        try:
            channel = self.get_channel(int(channel_id)) or await self.fetch_channel(int(channel_id))
            for chunk in split_message(text, self.max_len):
                await channel.send(chunk)
            return True
        except Exception as exc:
            logger.error("Could not send to Discord channel {}: {}", channel_id, exc)
            return False

    async def _call_reply(self, heard: str, note: str | None = None) -> AsyncIterator[str]:
        """Answer what you said on a voice call, yielding sentences as the brain streams them."""
        from voice.pipeline import split_sentences

        buffer = ""
        min_chars = int(self.config.get("voice.min_sentence_chars", 12))
        async for event in self.brain.respond_stream(heard, source="discord_call", note=note):
            if event.get("type") == "token":
                buffer += event["text"]
                ready, buffer = split_sentences(buffer, min_chars)
                for sentence in ready:
                    yield sentence
        if buffer.strip():
            yield buffer.strip()

    async def voice_call(self, text: str) -> bool:
        """Ring the owner in a voice channel and speak `text` (see voice_call.py). Never raises."""
        from interfaces.discord.voice_call import voice_call

        return await voice_call(self, self.config, text, tts=getattr(self, "tts", None),
                                respond=self._call_reply if self.brain is not None else None, brain=self.brain)

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState,
                                    after: discord.VoiceState) -> None:
        """You joined a voice channel in the JARVIS server -> JARVIS joins and listens (auto_join)."""
        try:
            if member.id != self.owner_id or after.channel is None or before.channel == after.channel:
                return
            if not self.config.get("discord.voice_call.auto_join", True):
                return
            if self.channel_id:
                home = self.get_channel(self.channel_id)
                if home is not None and getattr(home, "guild", None) is not None and home.guild.id != after.channel.guild.id:
                    return  # only in the JARVIS server
            if self.voice_join_handler is not None:
                await self.voice_join_handler(after.channel)
                return
            from interfaces.discord.voice_call import in_call, join_owner

            if in_call():
                return
            logger.info("Owner joined voice channel '{}'; JARVIS joining", after.channel.name)
            asyncio.get_running_loop().create_task(
                join_owner(self, self.config, after.channel, tts=getattr(self, "tts", None),
                           respond=self._call_reply if self.brain is not None else None, brain=self.brain),
                name="jarvis-voice-autojoin")
        except Exception as exc:
            logger.error("Voice auto-join check failed: {}", exc)

    def start_voice_call(self, text: str) -> bool:
        """Start a voice call in the background (returns at once; the call can ring for minutes)."""
        if not self.is_ready():
            return False
        asyncio.get_running_loop().create_task(self.voice_call(text), name="jarvis-voice-call")
        return True

    def status(self) -> dict[str, Any]:
        """Return Discord status for /api/status."""
        return {
            "connected": self.is_ready(),
            "user": str(self.user) if self.user else None,
            "channel_id": self.channel_id,
            "owner_id": self.owner_id,
        }


class DiscordService:
    """Starts/stops the bot as a background task and survives login failures."""

    def __init__(self, config: Config, brain: Brain, events: EventBus, voice_only: bool = False) -> None:
        """Read the token from .env; create the bot only if a token exists."""
        self.config = config
        self.token = config.secret("discord.token_env")
        self.bot: JarvisDiscordBot | None = (JarvisDiscordBot(config, brain, events, voice_only=voice_only)
                                             if self.token else None)
        self._task: asyncio.Task | None = None
        self.error: str | None = None

    def start(self) -> None:
        """Launch the bot on the running event loop (no-op without a token)."""
        if self.bot is None:
            self.error = "DISCORD_BOT_TOKEN not set"
            logger.warning("Discord bot disabled: no token in .env")
            return
        self._task = asyncio.create_task(self._run(), name="jarvis-discord")

    async def alert_owner(self, text: str) -> bool:
        """Proxy for JarvisDiscordBot.alert_owner (False if Discord is disabled)."""
        return await self.bot.alert_owner(text) if self.bot else False

    async def send_to_channel(self, channel_id: int, text: str) -> bool:
        """Proxy for JarvisDiscordBot.send_to_channel (False if Discord is disabled)."""
        return await self.bot.send_to_channel(channel_id, text) if self.bot else False

    async def voice_call(self, text: str) -> bool:
        """Proxy for JarvisDiscordBot.voice_call (False if Discord is disabled)."""
        return await self.bot.voice_call(text) if self.bot else False

    def start_voice_call(self, text: str) -> bool:
        """Proxy for JarvisDiscordBot.start_voice_call (call from the event loop)."""
        return self.bot.start_voice_call(text) if self.bot else False

    async def _run(self) -> None:
        """Run the bot; log (don't raise) fatal errors such as a bad token."""
        try:
            await self.bot.start(self.token)
        except discord.LoginFailure:
            self.error = "Invalid Discord bot token"
            logger.error("Discord login failed: the bot token in .env is invalid")
        except discord.PrivilegedIntentsRequired:
            self.error = "Message Content Intent not enabled"
            logger.error("Enable 'Message Content Intent' for the bot in the Discord Developer Portal")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.error = str(exc)
            logger.exception("Discord bot stopped unexpectedly: {}", exc)

    async def stop(self) -> None:
        """Say goodbye (best effort) and close the connection."""
        if self.bot is None:
            return
        try:
            if self.bot.is_ready() and not self.bot.voice_only:
                await asyncio.wait_for(self.bot._send_proactive(self.config.message("offline")), timeout=3)
            await self.bot.close()
        except Exception as exc:
            logger.debug("Discord shutdown: {}", exc)
        if self._task:
            self._task.cancel()

    async def notify(self, text: str, urgent: bool = False) -> bool:
        """Proxy for JarvisDiscordBot.notify (False if Discord is disabled)."""
        return await self.bot.notify(text, urgent=urgent) if self.bot else False

    async def ask(self, question: str, timeout: float | None = None) -> str | None:
        """Proxy for JarvisDiscordBot.ask (None if Discord is disabled)."""
        return await self.bot.ask(question, timeout=timeout) if self.bot else None

    def status(self) -> dict[str, Any]:
        """Return Discord status (including configuration errors)."""
        base = self.bot.status() if self.bot else {"connected": False}
        base["error"] = self.error
        return base
