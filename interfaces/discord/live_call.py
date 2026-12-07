"""
interfaces/discord/live_call.py — Discord voice calls on Gemini Live.

Same streaming conversation as the laptop (voice/live.py), with Discord as the mic and
speaker: your phone's audio (decoded by discord-ext-voice-recv, DAVE-decrypted) goes
to Gemini Live, and JARVIS's voice is streamed back into the call. Replies start ~1 s
after you finish, you can talk over JARVIS (your phone cancels its echo), every tool
and safety rail works, and exchanges are saved to memory.

  * A call JARVIS placed (you asked, or a problem alert): Live opens when you join,
    JARVIS says its opening, and it's a normal conversation until "bye", silence
    (discord.voice_call.idle_hangup_seconds) or you leave. Then it hangs up.
  * A channel you joined yourself (auto-join): JARVIS waits silently for a wake word
    ("Hey Jarvis", "Jarvis", "Jay"...); then a Live conversation runs until you go
    quiet (live.idle_seconds), and it goes back to waiting. It leaves when you leave.

If Live can't connect, the caller falls back to the classic CallSession.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import discord
import numpy as np
from loguru import logger

from core.config import Config
from core.logger import log_action


class DiscordVoiceOut(discord.AudioSource):
    """JARVIS's Live voice (24 kHz mono) -> 20 ms frames of 48 kHz stereo for the call."""

    FRAME = 3840  # 20 ms * 48 kHz * 2 channels * 2 bytes

    def __init__(self, vc: Any) -> None:
        """`vc` plays this source whenever audio is queued."""
        self.vc = vc
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._last = 0.0
        self._loop = asyncio.get_running_loop()

    # --- the player interface LiveConversation expects
    def play(self, data: bytes, rate: int) -> None:
        """Queue Live audio and start playback if the call is silent."""
        mono = np.frombuffer(data, dtype=np.int16)
        if rate != 48000:
            from scipy.signal import resample_poly

            g = np.gcd(48000, rate)
            mono = np.clip(resample_poly(mono.astype(np.float32), 48000 // g, rate // g), -32768, 32767).astype(np.int16)
        with self._lock:
            self._buf.extend(np.repeat(mono, 2).tobytes())
            self._last = time.monotonic()
        if not self.vc.is_playing():
            self._loop.call_soon_threadsafe(self._start)

    def _start(self) -> None:
        """Begin playing (on the event loop thread)."""
        try:
            if self.vc.is_connected() and not self.vc.is_playing():
                self.vc.play(self)
        except Exception as exc:
            logger.debug("Call playback start failed: {}", exc)

    def flush(self) -> None:
        """You talked over JARVIS: drop what's queued."""
        with self._lock:
            self._buf.clear()

    def busy(self, tail: float = 0.3) -> bool:
        """Audio queued or playing, or played within `tail` seconds."""
        with self._lock:
            queued = bool(self._buf)
        return (queued and self.vc.is_playing()) or self.vc.is_playing() or time.monotonic() - self._last < tail

    def close(self) -> None:
        """Stop playback."""
        self.flush()

    # --- discord.AudioSource
    def read(self) -> bytes:
        """Discord's player thread asks for 20 ms; wait briefly for streamed audio, else end."""
        for _ in range(6):  # up to ~60 ms of network jitter
            with self._lock:
                if len(self._buf) >= self.FRAME:
                    chunk = bytes(self._buf[:self.FRAME])
                    del self._buf[:self.FRAME]
                    self._last = time.monotonic()
                    return chunk
                if self._buf and time.monotonic() - self._last > 0.08:  # last partial frame of a reply
                    chunk = bytes(self._buf) + bytes(self.FRAME - len(self._buf))
                    self._buf.clear()
                    return chunk
            time.sleep(0.01)
        with self._lock:  # end of a reply: send the partial last frame rather than leaving it stuck
            if self._buf:
                # New audio may have arrived since the checks above, so the buffer can now be longer
                # than one frame (that made the padding negative and crashed the call's audio thread).
                chunk = bytes(self._buf[:self.FRAME])
                del self._buf[:self.FRAME]
                self._last = time.monotonic()
                return chunk + bytes(self.FRAME - len(chunk))
        return b""  # nothing to say: playback stops until the next reply

    def is_opus(self) -> bool:
        """We hand Discord raw PCM."""
        return False


async def run_live_call(vc: Any, config: Config, owner_id: int, brain: Any, opening: str = "",
                        gated: bool = False) -> bool:
    """
    Hold the call on Gemini Live. True if it ran (even if you just left); False if Live
    couldn't connect at all (the caller then uses the classic CallSession).
    """
    from discord.ext import voice_recv  # noqa: F401  (two-way calls need it)

    from interfaces.discord.call_session import _OwnerSink, _enable_dave_receive
    from voice.live import LiveConversation

    _enable_dave_receive()
    s = dict(config.get("discord.voice_call") or {})
    loop = asyncio.get_running_loop()
    incoming: "asyncio.Queue[np.ndarray]" = asyncio.Queue()

    class _Bridge:
        """voice_recv calls put() from its thread with 16 kHz chunks; hop onto the event loop."""

        def put(self, chunk: np.ndarray) -> None:
            loop.call_soon_threadsafe(incoming.put_nowait, chunk)

    vc.listen(_OwnerSink(owner_id, _Bridge()))

    def owner_present() -> bool:
        channel = getattr(vc, "channel", None)
        return bool(channel is not None and owner_id in channel.voice_states and vc.is_connected())

    wake = phrases = None
    if gated:
        try:
            from voice.wake_word import WakeWordDetector

            wake = WakeWordDetector(config)
        except Exception as exc:
            logger.debug("Call wake word model unavailable: {}", exc)
        try:
            from voice.phrase_wake import PhraseWake

            phrases = PhraseWake(config, 16000, 1280)
        except Exception as exc:
            logger.debug("Call wake phrases unavailable: {}", exc)

    log_action("discord", "Call on Gemini Live", gated=gated)
    first = True
    try:
        while owner_present():
            preroll: bytes | None = None
            while not incoming.empty():  # audio from before/while the last conversation: never re-wake on it
                incoming.get_nowait()
            if gated:
                preroll = await _wait_for_wake(incoming, wake, phrases, owner_present)
                if preroll is None:
                    break  # you left
            conv = LiveConversation(config, brain, None, None, player=DiscordVoiceOut(vc), source="discord_call")
            conv.half_duplex = False  # your phone cancels JARVIS's echo: talk over it any time
            if not gated:
                conv.s["idle_seconds"] = float(s.get("idle_hangup_seconds", 60))

            async def pump() -> None:
                """Call audio -> Live (accumulated into 80 ms frames)."""
                buf = np.zeros(0, dtype=np.int16)
                while not conv.closed.is_set():
                    try:
                        chunk = await asyncio.wait_for(incoming.get(), timeout=0.5)
                    except asyncio.TimeoutError:
                        if not owner_present():
                            conv.closed.set()
                        continue
                    buf = np.concatenate([buf, chunk])
                    while len(buf) >= 1280:
                        conv.feed(buf[:1280].tobytes())
                        buf = buf[1280:]

            pumper = asyncio.create_task(pump())
            ran = await conv.run(preroll=preroll, opening=(opening if first and opening else None))
            pumper.cancel()
            if not ran:
                return not first  # couldn't connect the first time -> classic fallback
            first = False
            if not gated:
                break  # a call JARVIS placed ends with the conversation
            if wake is not None:
                wake.reset()
            if phrases is not None:
                phrases.reset()
                phrases.drain()
        return True
    finally:
        try:
            vc.stop_listening()
        except Exception:
            pass
        if phrases is not None:
            phrases.stop()


async def _wait_for_wake(incoming: "asyncio.Queue[np.ndarray]", wake: Any, phrases: Any,
                         owner_present: Any) -> bytes | None:
    """Listen to the call until a wake word; return the audio that woke it (b'' for "Hey Jarvis")."""
    buf = np.zeros(0, dtype=np.int16)
    while owner_present():
        try:
            chunk = await asyncio.wait_for(incoming.get(), timeout=0.5)
        except asyncio.TimeoutError:
            if phrases is not None:
                phrases.feed(np.zeros(1280, dtype=np.int16), 1e9)  # silence ends a speech burst
            chunk = None
        if chunk is not None:
            buf = np.concatenate([buf, chunk])
        while len(buf) >= 1280:
            frame, buf = buf[:1280], buf[1280:]
            if wake is not None and await asyncio.to_thread(wake.detect, frame):
                logger.info("Wake word heard in the Discord call")
                return b""
            if phrases is not None:
                phrases.feed(frame, 300.0)
        if phrases is not None:
            try:
                rest, _at, burst, _quick = phrases.hits.get_nowait()
                logger.info("Wake phrase heard in the Discord call")
                return burst.tobytes() if rest else b""
            except Exception:
                pass
    return None
