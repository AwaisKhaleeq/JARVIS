"""
interfaces/discord/call_session.py — two-way conversation inside a Discord voice call.

Once you've joined the call (voice_call.py), JARVIS talks AND listens:

  * While JARVIS speaks, saying "Hey JARVIS", "stop", or anything at all (speech
    lasting longer than discord.voice_call.barge_in_ms) interrupts it at once.
  * It then records you until you pause (voice.silence_duration_seconds),
    transcribes with Whisper and answers through the normal brain, using every tool.
  * Just "stop" / "Hey JARVIS" on its own gets "Yes, sir?", then it listens.
  * Saying "bye" / "hang up" / "that's all" ends the call, and so does leaving the
    channel or staying quiet for idle_hangup_seconds.

Receiving audio uses discord-ext-voice-recv. Discord's end-to-end voice
encryption (DAVE) isn't supported by that library yet, so `_enable_dave_receive()`
patches its packet reader to run each frame through discord.py's davey session.
"""

from __future__ import annotations

import asyncio
import io
import queue
import re
import threading
import time
from typing import Any, AsyncIterator, Awaitable, Callable

import discord
import numpy as np
from loguru import logger

from core.config import Config
from core.logger import log_action

_MODELS: dict[str, Any] = {}
_MODEL_LOCK = threading.Lock()
_PATCHED = False
OPUS_SILENCE = bytes([0xF8, 0xFF, 0xFE])  # one 20 ms opus silence frame


# ------------------------------------------------------------- DAVE receive
def _enable_dave_receive() -> None:
    """Teach voice_recv's packet reader to undo Discord's E2EE layer (idempotent)."""
    global _PATCHED
    if _PATCHED:
        return
    import davey
    from discord.ext.voice_recv import reader as recv_reader

    original_init = recv_reader.AudioReader.__init__

    def patched_init(self: Any, sink: Any, voice_client: Any, *, after: Any = None) -> None:
        """Wrap the transport decryptor with a DAVE decrypt for each speaker."""
        original_init(self, sink, voice_client, after=after)
        transport = self.decryptor.decrypt_rtp

        def decrypt_rtp(packet: Any) -> bytes:
            """Transport-decrypt, then DAVE-decrypt when the session is active."""
            data = transport(packet)
            session = getattr(voice_client._connection, "dave_session", None)
            user_id = voice_client._ssrc_to_id.get(packet.ssrc)
            if session is None or not session.ready:
                return data
            if user_id is None:  # speaker not identified yet: can't decrypt, don't feed ciphertext to opus
                return OPUS_SILENCE
            try:
                return session.decrypt(user_id, davey.MediaType.audio, data)
            except Exception:
                return data if session.can_passthrough(user_id) else b"\xf8\xff\xfe"  # opus silence

        self.decryptor.decrypt_rtp = decrypt_rtp

    recv_reader.AudioReader.__init__ = patched_init

    # A single undecodable frame must not kill the receive thread (it did: "OpusError: corrupted stream").
    from discord.ext.voice_recv import opus as recv_opus

    original_decode = recv_opus.PacketDecoder._decode_packet

    def safe_decode(self: Any, packet: Any) -> Any:
        """Decode one frame; on a corrupt frame return 20 ms of silence instead of raising."""
        try:
            return original_decode(self, packet)
        except discord.opus.OpusError:
            return packet, bytes(3840)  # 960 samples x 2 channels x int16

    recv_opus.PacketDecoder._decode_packet = safe_decode
    _PATCHED = True


# ------------------------------------------------------------------ models
def _model(name: str, factory: Callable[[], Any]) -> Any:
    """Load a speech model once per process (Whisper / Piper / wake word)."""
    with _MODEL_LOCK:
        if name not in _MODELS:
            _MODELS[name] = factory()
        return _MODELS[name]


def _models(config: Config, tts: Any = None) -> tuple[Any, Any, Any]:
    """(SpeechToText, TextToSpeech, WakeWordDetector or None)."""
    from voice.stt import SpeechToText
    from voice.tts import TextToSpeech

    stt = _model("stt", lambda: SpeechToText(config))
    tts = tts or _model("tts", lambda: TextToSpeech(config, output_device=None))
    try:
        from voice.wake_word import WakeWordDetector

        wake = _model("wake", lambda: WakeWordDetector(config))
    except Exception as exc:  # optional: barge-in on speech still works without it
        logger.warning("Call wake word unavailable ({}); interrupting on speech only", exc)
        wake = None
    return stt, tts, wake


# -------------------------------------------------------------------- sink
class _OwnerSink:
    """voice_recv sink: owner's audio -> 16 kHz mono int16 chunks on a queue."""

    def __new__(cls, owner_id: int, out: "queue.Queue[np.ndarray]") -> Any:
        """Build the AudioSink subclass lazily (voice_recv is an optional dependency)."""
        from discord.ext import voice_recv

        class Sink(voice_recv.AudioSink):
            """Receives decoded 48 kHz stereo PCM from Discord."""

            def wants_opus(self) -> bool:
                """We want PCM, not raw opus."""
                return False

            def write(self, user: Any, data: Any) -> None:
                """Downmix + downsample one 20 ms frame and queue it (owner only)."""
                if user is not None and getattr(user, "id", None) != owner_id:
                    return
                pcm = np.frombuffer(data.pcm, dtype=np.int16)
                if pcm.size < 6:
                    return
                mono = pcm[0::2].astype(np.int32)
                out.put(mono[: mono.size - mono.size % 3].reshape(-1, 3).mean(axis=1).astype(np.int16))

            def cleanup(self) -> None:
                """Nothing to release."""

        return Sink()


# ----------------------------------------------------------------- session
class CallSession:
    """Talk-and-listen loop for one Discord voice call."""

    def __init__(self, vc: Any, config: Config, owner_id: int,
                 respond: Callable[[str], Awaitable[str]] | None, tts: Any = None, stay: bool = False) -> None:
        """
        vc: a connected VoiceRecvClient; respond: async text -> reply (the brain).
        stay: never hang up for silence (you joined JARVIS yourself; it leaves when you do).
        """
        self.stay = stay
        # Gated (you joined the channel yourself): only "Hey Jarvis" interrupts JARVIS, not background talk.
        self.speech_barge_in = not (stay and bool(dict(config.get("discord.voice_call") or {}).get(
            "auto_join_require_wake_word", True)))
        self.vc, self.config, self.owner_id, self.respond = vc, config, owner_id, respond
        s = dict(config.get("discord.voice_call") or {})
        self.s = s
        self.rate = int(config.get("voice.sample_rate", 16000))
        self.frame = int(config.get("voice.frame_samples", 1280))
        self.speech_rms = float(s.get("speech_rms") or 300)
        self.end_silence = float(s.get("end_silence_seconds") or config.get("voice.silence_duration_seconds", 0.7))
        self.max_record = float(config.get("voice.max_record_seconds", 15))
        self.barge_in = float(s.get("barge_in_ms", 350)) / 1000
        self.listen_timeout = float(s.get("listen_timeout_seconds", 8))
        self.idle_hangup = float(s.get("idle_hangup_seconds", 60))
        self.stop_words = [str(w).lower() for w in s.get("stop_phrases") or []]
        self.bye_words = [str(w).lower() for w in s.get("hangup_phrases") or []]
        self.audio_in: "queue.Queue[np.ndarray]" = queue.Queue()
        self.stt, self.tts, self.wake = _models(config, tts)
        self.loop = asyncio.get_running_loop()
        self.interrupted = threading.Event()
        self.speaking = threading.Event()
        self.user_spoke = asyncio.Event()
        self.closed = False

    # ---------------------------------------------------------- playback
    def _pcm(self, text: str) -> bytes:
        """Piper -> Discord PCM (shared with voice_call.py)."""
        from interfaces.discord.voice_call import synthesize_pcm

        return synthesize_pcm(self.config, text, self.tts)

    async def say(self, text: str) -> bool:
        """Speak `text`; returns False if you interrupted it."""
        if not text.strip() or not self.vc.is_connected():
            return True
        return await self._play(await asyncio.to_thread(self._pcm, text))

    async def say_stream(self, sentences: AsyncIterator[str]) -> bool:
        """Speak sentences as the brain writes them (next one synthesised while the current plays)."""
        clips: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def produce() -> None:
            """Synthesise each sentence as soon as it arrives."""
            try:
                async for sentence in sentences:
                    if self.interrupted.is_set():
                        break
                    if sentence.strip():
                        await clips.put(await asyncio.to_thread(self._pcm, sentence))
            except Exception as exc:
                logger.error("Call reply failed: {}", exc)
                await clips.put(await asyncio.to_thread(self._pcm, self.config.message("error_reply")))
            finally:
                await clips.put(None)

        self.interrupted.clear()
        task = asyncio.create_task(produce())
        try:
            while (clip := await clips.get()) is not None:
                if not await self._play(clip, clear=False):
                    return False
            return True
        finally:
            task.cancel()

    async def _play(self, audio: bytes, clear: bool = True) -> bool:
        """Play PCM; False if you interrupted it."""
        if not audio or not self.vc.is_connected():
            return not self.interrupted.is_set()
        done = asyncio.Event()
        if clear:
            self.interrupted.clear()
        elif self.interrupted.is_set():
            return False
        self.speaking.set()
        self.vc.play(discord.PCMAudio(io.BytesIO(audio)), after=lambda _e: self.loop.call_soon_threadsafe(done.set))
        while not done.is_set():
            if self.interrupted.is_set():
                self.vc.stop()
                break
            await asyncio.sleep(0.05)
        self.speaking.clear()
        return not self.interrupted.is_set()

    # ---------------------------------------------------------- listening
    def _monitor(self) -> None:
        """Worker thread: detect barge-in (wake word or sustained speech) while JARVIS talks."""
        buf = np.zeros(0, dtype=np.int16)
        voiced = 0.0
        while not self.closed:
            try:
                chunk = self.audio_in.get(timeout=0.2)
            except queue.Empty:
                voiced = 0.0
                continue
            self._recent.append(chunk)
            if len(self._recent) > 500:  # ~10 s cap while nobody is listening
                del self._recent[:-50]
            loud = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) > self.speech_rms
            voiced = voiced + len(chunk) / self.rate if loud else max(0.0, voiced - len(chunk) / self.rate)
            buf = np.concatenate([buf, chunk])
            woke = False
            while buf.size >= self.frame:
                frame, buf = buf[: self.frame], buf[self.frame:]
                if self.wake is not None and self.speaking.is_set() and self.wake.detect(frame):
                    woke = True
            if self.speaking.is_set() and (woke or (self.speech_barge_in and voiced >= self.barge_in)):
                logger.info("Call: interrupted ({})", "wake word" if woke else "speech")
                self.interrupted.set()
                if self.wake is not None:
                    self.wake.reset()
            if loud:
                self.loop.call_soon_threadsafe(self.user_spoke.set)

    def _take_recent(self) -> list[np.ndarray]:
        """Audio captured since the last call (keeps the start of an interrupting sentence)."""
        items, self._recent = self._recent, []
        return items

    async def listen(self) -> str:
        """Record one utterance (until you pause) and transcribe it; '' if you said nothing."""
        kept = self._take_recent()[-50:]  # last ~1 s: keeps the start of an interrupting sentence
        start = time.monotonic()
        heard_at: float | None = None
        last_loud = start
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            new = self._take_recent()
            kept.extend(new)
            if any(float(np.sqrt(np.mean(c.astype(np.float32) ** 2))) > self.speech_rms for c in new):
                heard_at = heard_at or now
                last_loud = now
            if heard_at is None and now - start > self.listen_timeout:
                return ""
            if heard_at is not None and (now - last_loud > self.end_silence or now - heard_at > self.max_record):
                break
            if not self._owner_present():
                return ""
        audio = np.concatenate(kept) if kept else np.zeros(0, dtype=np.int16)
        text = await asyncio.to_thread(self.stt.transcribe, audio)
        logger.info("Call heard: {!r}", text)
        return text

    def _owner_present(self) -> bool:
        """Is the owner still in the voice channel?"""
        channel = getattr(self.vc, "channel", None)
        return bool(channel is not None and self.owner_id in channel.voice_states and self.vc.is_connected())

    @staticmethod
    def _norm(text: str) -> str:
        """Lowercase, letters and spaces only."""
        return re.sub(r"[^a-z ]+", "", text.lower()).strip()

    def _only_stop(self, text: str) -> bool:
        """True if you only said a stop / wake phrase (nothing to answer)."""
        rest = self._norm(text)
        for phrase in sorted(self.stop_words, key=len, reverse=True):
            rest = rest.replace(phrase, " ")
        return not rest.replace("please", "").strip()

    def _is_bye(self, text: str) -> bool:
        """True if you asked to end the call."""
        norm = self._norm(text)
        return any(re.search(rf"\b{re.escape(p)}\b", norm) for p in self.bye_words)

    # --------------------------------------------------------------- run
    async def run(self, opening: str) -> None:
        """Speak `opening`, then converse until you hang up, leave, or go quiet."""
        from discord.ext import voice_recv  # noqa: F401  (import check)

        self._recent: list[np.ndarray] = []
        self.vc.listen(_OwnerSink(self.owner_id, self.audio_in))
        worker = threading.Thread(target=self._monitor, name="jarvis-call-listen", daemon=True)
        worker.start()
        log_action("discord", "Call conversation started")
        # Channels you joined yourself: only a wake word ("Jarvis", "Hey Jay"...) gets JARVIS's
        # attention, then a short follow-up window after each answer. Calls JARVIS placed stay open.
        gated = self.stay and bool(self.s.get("auto_join_require_wake_word", True))
        followup = float(self.s.get("followup_seconds", 10))
        from voice.phrase_wake import match_wake, wake_pattern

        pattern = wake_pattern(self.config)
        awake_until = 0.0
        try:
            pending = opening
            last_activity = time.monotonic()
            while self._owner_present():
                spoke = bool(pending)
                finished = await self.say(pending) if pending else True
                pending = ""
                if spoke and gated:
                    awake_until = time.monotonic() + followup
                if not self.stay and finished and time.monotonic() - last_activity > self.idle_hangup:
                    await self.say(str(self.s.get("idle_goodbye") or ""))
                    break
                text = await self.listen()
                if not text:
                    if not finished and not gated:  # interrupted but nothing understood
                        pending = str(self.s.get("didnt_catch") or "")
                    continue
                if gated and time.monotonic() > awake_until:
                    rest = match_wake(self.config, pattern, text)
                    if rest is None:
                        continue  # not addressed to JARVIS: stay quiet
                    if not rest:
                        pending = str(self.s.get("acknowledge") or "")
                        continue
                    text = rest
                last_activity = time.monotonic()
                if self._is_bye(text):
                    await self.say(str(self.s.get("goodbye") or ""))
                    break
                if self._only_stop(text):
                    pending = str(self.s.get("acknowledge") or "")
                    continue
                if self.respond is None:
                    pending = str(self.s.get("no_brain") or "")
                    continue
                if self.s.get("thinking"):
                    await self.say(str(self.s["thinking"]))
                from voice.stt import language_note

                reply = self.respond(text, language_note(self.config, getattr(self.stt, "last_language", "en")))
                if hasattr(reply, "__aiter__"):  # streamed: start talking at the first sentence
                    await self.say_stream(reply)
                    if gated:
                        awake_until = time.monotonic() + followup
                    continue
                try:
                    pending = await reply
                except Exception as exc:
                    logger.error("Call brain reply failed: {}", exc)
                    pending = self.config.message("error_reply")
        finally:
            self.closed = True
            try:
                self.vc.stop_listening()
            except Exception:
                pass
            log_action("discord", "Call conversation ended")
