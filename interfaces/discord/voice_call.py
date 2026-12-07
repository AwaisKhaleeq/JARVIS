"""
interfaces/discord/voice_call.py — JARVIS "calls" you on Discord and speaks.

Discord doesn't let bots ring a user directly, so a call works like this:

  1. JARVIS joins a voice channel in your server (discord.voice_call.channel_name,
     created if missing).
  2. It pings you in the JARVIS channel and by DM with a tap-to-join link, so your
     phone buzzes.
  3. When you join (within ring_seconds), it speaks the message in its Piper voice,
     then hangs up. If you don't join, it leaves and posts the message as text.

Audio: Piper (22 kHz mono) is resampled to Discord's 48 kHz stereo PCM. That needs
no FFmpeg, just PyNaCl + davey (Discord's end-to-end voice encryption) from
`discord.py[voice]`.
"""

from __future__ import annotations

import asyncio
import io
from typing import Any, Awaitable, Callable

import discord
import numpy as np
from loguru import logger

from core.config import Config
from core.logger import log_action

DISCORD_RATE = 48000
_TTS: Any = None  # cached Piper voice (loading takes a few seconds)


def _settings(config: Config) -> dict[str, Any]:
    """The discord.voice_call section of config.yaml."""
    return dict(config.get("discord.voice_call") or {})


def synthesize_pcm(config: Config, text: str, tts: Any = None) -> bytes:
    """Speak `text` with Piper and return 48 kHz stereo 16-bit PCM for Discord."""
    global _TTS
    from scipy.signal import resample_poly

    if tts is None:
        if _TTS is None:
            from voice.tts import TextToSpeech

            _TTS = TextToSpeech(config, output_device=None)
        tts = _TTS
    mono = tts.synthesize(text).astype(np.float32)
    if mono.size == 0:
        return b""
    rate = int(tts.sample_rate)
    gcd = np.gcd(DISCORD_RATE, rate)
    up = resample_poly(mono, DISCORD_RATE // gcd, rate // gcd)
    gain = float(_settings(config).get("volume", 1.0))
    pcm = np.clip(up * gain, -32768, 32767).astype(np.int16)
    return np.repeat(pcm, 2).tobytes()  # interleave L/R


async def _voice_channel(client: discord.Client, config: Config, guild: discord.Guild) -> discord.VoiceChannel | None:
    """The owner's current voice channel, else the configured one (created if missing)."""
    owner_id = int(config.get("jarvis.discord_owner_user_id") or 0)
    for channel in guild.voice_channels:
        if owner_id in channel.voice_states:
            return channel
    name = str(_settings(config).get("channel_name") or "JARVIS Call")
    channel = discord.utils.get(guild.voice_channels, name=name)
    if channel is None:
        try:
            channel = await guild.create_voice_channel(name, reason="JARVIS voice calls")
        except discord.HTTPException as exc:
            logger.warning("Could not create voice channel '{}': {}", name, exc)
            channel = guild.voice_channels[0] if guild.voice_channels else None
    return channel


_CALL_LOCK = asyncio.Lock()  # one voice call at a time per process


_RING = {"on": False, "cancel": False}  # JARVIS is ringing you (you haven't joined yet)


def in_call() -> bool:
    """True while JARVIS is in (or ringing) a voice call."""
    return _CALL_LOCK.locked()


def talking() -> bool:
    """True only while you're actually on the call (not while it's still ringing): the laptop mic pauses then."""
    return _CALL_LOCK.locked() and not _RING["on"]


def cancel_ring() -> bool:
    """You spoke to JARVIS on the laptop while it was ringing you on Discord: you're here, stop ringing."""
    if _RING["on"]:
        _RING["cancel"] = True
        return True
    return False


async def _connect(channel: discord.VoiceChannel, config: Config) -> tuple[Any, bool]:
    """Join `channel`; two-way (listening) when discord-ext-voice-recv is available."""
    s = _settings(config)
    two_way = bool(s.get("two_way", True))
    cls: Any = discord.VoiceClient
    if two_way:
        try:
            from discord.ext import voice_recv

            from interfaces.discord.call_session import _enable_dave_receive

            _enable_dave_receive()
            cls = voice_recv.VoiceRecvClient
        except Exception as exc:
            logger.warning("Two-way calls unavailable ({}); JARVIS will speak only", exc)
            two_way = False
    existing = channel.guild.voice_client
    if existing is not None:  # stale connection from an earlier call
        await existing.disconnect(force=True)
    vc = await channel.connect(timeout=float(s.get("connect_timeout_seconds", 20)), self_deaf=not two_way, cls=cls)
    return vc, two_way


async def _talk(vc: Any, two_way: bool, config: Config, owner_id: int, opening: str, tts: Any,
                respond: Callable[[str], Awaitable[str]] | None, audio: bytes | None = None,
                stay: bool = False, brain: Any = None) -> None:
    """Run the conversation: Gemini Live when possible, else the classic two-way session, else one-way."""
    await asyncio.sleep(float(_settings(config).get("answer_delay_seconds", 1.5)))  # let your audio connect
    s = _settings(config)
    if two_way and brain is not None and str(s.get("engine", "live")).lower() == "live":
        from interfaces.discord.live_call import run_live_call

        gated = stay and bool(s.get("auto_join_require_wake_word", True))
        if await run_live_call(vc, config, owner_id, brain, opening="" if stay else opening, gated=gated):
            return
        logger.warning("Gemini Live couldn't connect for the call; using the classic call voice")
    if two_way:
        from interfaces.discord.call_session import CallSession

        await CallSession(vc, config, owner_id, respond, tts, stay=stay).run(opening)
        return
    audio = audio if audio is not None else await asyncio.to_thread(synthesize_pcm, config, opening, tts)
    done = asyncio.Event()
    loop = asyncio.get_running_loop()
    vc.play(discord.PCMAudio(io.BytesIO(audio)), after=lambda _e: loop.call_soon_threadsafe(done.set))
    await done.wait()
    await asyncio.sleep(1)


async def join_owner(client: discord.Client, config: Config, channel: discord.VoiceChannel, tts: Any = None,
                     respond: Callable[[str], Awaitable[str]] | None = None, brain: Any = None) -> bool:
    """
    You joined a voice channel: JARVIS joins too, greets you and listens
    (discord.voice_call.auto_join). Leaves when you leave. Never raises.
    """
    if in_call():
        return False
    owner_id = int(config.get("jarvis.discord_owner_user_id") or 0)
    async with _CALL_LOCK:
        vc = None
        try:
            vc, two_way = await _connect(channel, config)
            log_action("discord", "Joined you in voice", channel=channel.name)
            from interfaces.discord.screen_share import ScreenShare

            async with ScreenShare(client, config, channel):
                await _talk(vc, two_way, config, owner_id, str(_settings(config).get("auto_join_greeting") or ""),
                            tts, respond, stay=True, brain=brain)
            return True
        except Exception as exc:
            logger.error("Auto-join voice failed: {}", exc)
            return False
        finally:
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass


async def voice_call(client: discord.Client, config: Config, text: str, tts: Any = None,
                     respond: Callable[[str], Awaitable[str]] | None = None, brain: Any = None) -> bool:
    """
    Ring the owner and speak `text` in a voice channel. True if they heard it.
    With discord-ext-voice-recv installed the call is two-way (call_session.py):
    you can interrupt and talk back; `respond` (the brain) answers.
    Never raises: on any failure the message is posted as text instead.
    """
    s = _settings(config)
    owner_id = int(config.get("jarvis.discord_owner_user_id") or 0)
    text_channel_id = int(config.get("jarvis.discord_channel_id") or 0)
    if in_call():
        logger.info("Already in a voice call; this call starts when it ends")
    async with _CALL_LOCK:
        text_channel = client.get_channel(text_channel_id) or await client.fetch_channel(text_channel_id)
        guild = getattr(text_channel, "guild", None)
        vc = None
        try:
            if guild is None or not owner_id:
                raise RuntimeError("jarvis.discord_channel_id / discord_owner_user_id not set")
            channel = await _voice_channel(client, config, guild)
            if channel is None:
                raise RuntimeError("no voice channel available")

            audio = await asyncio.to_thread(synthesize_pcm, config, text, tts)  # ready before you pick up
            vc, two_way = await _connect(channel, config)

            if owner_id not in channel.voice_states:
                ring = str(s.get("ring_message")).format(
                    mention=f"<@{owner_id}>", channel=channel.name,
                    link=f"https://discord.com/channels/{guild.id}/{channel.id}")
                await text_channel.send(ring)
                try:
                    owner = client.get_user(owner_id) or await client.fetch_user(owner_id)
                    await owner.send(ring)
                except discord.HTTPException:
                    pass
                log_action("discord", "Voice call ringing", channel=channel.name)
                deadline = asyncio.get_running_loop().time() + float(s.get("ring_seconds", 180))
                _RING.update(on=True, cancel=False)
                try:
                    while owner_id not in channel.voice_states:
                        if _RING["cancel"]:
                            logger.info("Voice call cancelled: you're talking to JARVIS on the laptop")
                            log_action("discord", "Voice call cancelled", reason="owner at the laptop")
                            return False
                        if asyncio.get_running_loop().time() > deadline:
                            raise TimeoutError("missed")
                        await asyncio.sleep(1)
                finally:
                    _RING.update(on=False, cancel=False)

            from interfaces.discord.screen_share import ScreenShare

            async with ScreenShare(client, config, channel):
                await _talk(vc, two_way, config, owner_id, text, tts, respond, audio, brain=brain)
            log_action("discord", "Voice call delivered", two_way=two_way)
            return True
        except Exception as exc:
            missed = isinstance(exc, TimeoutError)
            if not missed:
                logger.error("Discord voice call failed: {}", exc)
            try:
                key = "missed_message" if missed else "failed_message"
                await text_channel.send(str(s.get(key)).format(mention=f"<@{owner_id}>", text=text)[:2000])
            except Exception:
                pass
            return False
        finally:
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
