"""
voice/live.py — Gemini Live voice mode: one streaming conversation from wake word to silence.

The classic voice path is four steps in a row (record until you pause → speech-to-text
→ brain → text-to-speech), about 2-3 s before JARVIS speaks. Gemini Live hears, thinks
and speaks in one streaming connection: measured on this laptop, the first spoken word
arrives ~0.2-0.3 s after you stop talking, and you can interrupt it mid-sentence.

How a conversation runs (voice.engine: live):
  1. A wake word ("Hey Jarvis", "Jay", ...) opens a session (~1 s). The system
     instruction carries the JARVIS persona, your stored facts and the status block;
     the last few exchanges are replayed so it knows what you were just talking about.
  2. The mic streams to Google; Google's own turn detection decides when you've
     finished. Its voice streams back and plays as it arrives.
  3. Tool calls run through SkillRegistry.call_tool, so the safety rails (confirmation,
     untrusted-content boundary, repeat guard) apply exactly as in text chat. What you
     said (Google's transcript) becomes the "turn" the confirmation rail checks a yes against.
  4. Each exchange is saved to memory, so Discord and the web UI see it too.
  5. It closes after live.idle_seconds without you speaking, when you say "bye" /
     "that's all", or when a Discord call starts. Then JARVIS waits for a wake word
     again; it never listens all the time.

Interrupting: with the headset, speaking over JARVIS stops it (Google detects it). On the
laptop's own speakers the mic is muted while JARVIS talks (live.half_duplex), because
the mic would hear JARVIS and interrupt itself.

If no Live model connects (quota, outage, no internet) the pipeline falls back to the
classic path for that request, so voice never stops working.
"""

from __future__ import annotations

import asyncio
import queue
import re
import threading
import time
from typing import Any

import numpy as np
from loguru import logger

from core.config import Config
from core.logger import log_action


class _Player:
    """Plays Live's 24 kHz PCM as it streams in; can be flushed instantly when you interrupt."""

    def __init__(self, device: int | None) -> None:
        """Start the playback thread (the output stream opens on the first chunk)."""
        self.device = device
        self.rate = 24000
        # (samples, rate): each chunk keeps its own rate (the local fallback voice is 22.05 kHz, Live 24 kHz)
        self.chunks: "queue.Queue[tuple[np.ndarray, int] | None]" = queue.Queue()
        self.speaking = threading.Event()
        self._flush = threading.Event()
        self._stop = threading.Event()
        self._last_audio = 0.0
        threading.Thread(target=self._run, name="jarvis-live-play", daemon=True).start()

    def play(self, data: bytes, rate: int) -> None:
        """Queue one chunk of int16 mono PCM."""
        self.rate = rate
        self.speaking.set()
        self.chunks.put((np.frombuffer(data, dtype=np.int16), int(rate)))

    def flush(self) -> None:
        """Drop everything queued (you interrupted)."""
        self._flush.set()
        while not self.chunks.empty():
            try:
                self.chunks.get_nowait()
            except queue.Empty:
                break

    def busy(self, tail: float = 0.3) -> bool:
        """True while audio is queued/playing, and for `tail` seconds after (room echo dies down)."""
        return self.speaking.is_set() or time.monotonic() - self._last_audio < tail

    def close(self) -> None:
        """Stop the thread."""
        self._stop.set()
        self.chunks.put(None)

    def _run(self) -> None:
        """
        Write chunks to the sound device in ~100 ms slices so a flush takes effect at once.
        A device error (headset unplugged, audio devices re-scanned) never kills this thread: the
        stream is reopened (on the current device, else the Windows default) and playback goes on.
        Before, one error ended the thread and JARVIS stayed "speaking" (silent) until restarted.
        """
        import sounddevice as sd

        stream = None
        rate = 0
        device: int | None = -1

        def close() -> None:
            nonlocal stream
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            stream = None

        def open_stream(want_rate: int) -> None:
            nonlocal stream, rate, device
            close()
            rate, device = want_rate, self.device
            for target in (self.device, None):
                try:
                    stream = sd.OutputStream(samplerate=rate, channels=1, dtype="int16", device=target)
                    stream.start()
                    return
                except Exception as exc:
                    logger.debug("Live playback: device {} unavailable ({})", target, exc)
                    close()
            raise RuntimeError("no output device")

        while not self._stop.is_set():
            try:
                item = self.chunks.get(timeout=0.15)
            except queue.Empty:
                if self.speaking.is_set():
                    self.speaking.clear()
                    self._last_audio = time.monotonic()
                continue
            if item is None:
                break
            chunk, chunk_rate = item
            self._flush.clear()
            for attempt in range(2):  # one retry on a fresh stream
                try:
                    if stream is None or rate != chunk_rate or device != self.device:
                        open_stream(chunk_rate)
                    step = max(1, rate // 10)
                    for i in range(0, len(chunk), step):
                        if self._flush.is_set() or self._stop.is_set():
                            break
                        stream.write(chunk[i:i + step])
                    break
                except Exception as exc:
                    logger.warning("Live playback error ({}); reopening the audio output", exc)
                    close()
                    if attempt:
                        self.flush()  # still failing: drop this reply rather than hang
            self._last_audio = time.monotonic()
        self.speaking.clear()
        close()


def _screen_jpeg(max_width: int) -> tuple[bytes | None, Any]:
    """The primary screen as a JPEG (None while a private window is in front) + a tiny grey copy for change detection."""
    import io

    from PIL import Image

    from vision.capture import capture_screen
    from vision.context import is_private_window

    from automation.system import session_locked

    if is_private_window() or session_locked():  # locked: the capture is black, send nothing
        return None, None
    frame = capture_screen()
    image = Image.fromarray(frame[:, :, ::-1])
    small = np.asarray(image.convert("L").resize((96, 54)), dtype=np.float32)
    image.thumbnail((max_width, max_width))
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=70)
    return buf.getvalue(), small


def _declarations(registry: Any, exclude: tuple[str, ...] = ()) -> list[Any]:
    """Every JARVIS tool as a Gemini function declaration (one Live session serves many requests)."""
    from google.genai import types

    out = []
    for schema in registry.tool_schemas():
        fn = schema.get("function") or {}
        if fn.get("name") in exclude:
            continue
        out.append(types.FunctionDeclaration(
            name=fn["name"], description=fn.get("description", ""),
            parameters_json_schema=fn.get("parameters") or {"type": "object", "properties": {}}))
    return out


# "Look at my screen" stays on across conversations until you say "stop looking" (in memory only).
SCREEN_WATCH = {"on": False}
_FALLBACK_TTS: Any = None  # local voice for when Live stays silent (loaded on first use)


class _Handover(Exception):
    """Move this conversation to a new Live session (other key / model) without the user noticing."""

    def __init__(self, why: str, strong: bool | None = None, pending: str = "") -> None:
        super().__init__(why)
        self.why = why          # "time" (Google's session limit), "stronger model", "normal model"
        self.strong = strong    # None = keep the current model tier
        self.pending = pending  # what the user asked that the new session must answer


def _STRONGER_DECL() -> Any:
    """The Live-only tool that moves the conversation to the stronger model (live.strong) and back."""
    from google.genai import types

    return types.FunctionDeclaration(
        name="use_stronger_model",
        description=("Switch this conversation to JARVIS's stronger model (enabled=true), or back to the fast one "
                     "(enabled=false). Use it when the user asks you to think harder / use the better or stronger "
                     "model, or the request needs deep reasoning: debugging or writing code, analysing a long "
                     "document or project, multi-step planning. The conversation, memory and voice carry over; "
                     "the stronger model answers the request right after the switch, so don't answer it yourself."),
        parameters_json_schema={"type": "object", "properties": {"enabled": {"type": "boolean"}}, "required": ["enabled"]})


def _SCREEN_WATCH_DECL() -> Any:
    """The Live-only tool that turns continuous screen viewing on/off."""
    from google.genai import types

    return types.FunctionDeclaration(
        name="screen_watch",
        description=("Start (enabled=true) or stop (enabled=false) SEEING the user's laptop screen continuously as "
                     "live images. Turn it on when they ask you to look at / watch / see their screen; it stays on "
                     "(also in later conversations) until they say stop looking. While on, answer about the screen "
                     "from what you see."),
        parameters_json_schema={"type": "object", "properties": {"enabled": {"type": "boolean"}}, "required": ["enabled"]})


class LiveConversation:
    """One Gemini Live session, from wake word until you go quiet."""

    def __init__(self, config: Config, brain: Any, output_device: int | None, events: Any = None,
                 player: Any = None, source: str = "voice") -> None:
        """
        Keep collaborators; nothing connects until run(). `player` is where JARVIS's voice goes
        (default: the laptop speakers/headset; a Discord call passes its own); `source` labels
        the saved exchanges ("voice", "discord_call").
        """
        self.config = config
        self.brain = brain
        self.events = events
        self.source = source
        self.s = dict(config.get("live") or {})
        self.player = player if player is not None else _Player(output_device)
        self.mic: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.closed = asyncio.Event()
        self.half_duplex = bool(self.s.get("half_duplex", False))
        self.speech_rms = float(self.s.get("speech_rms", 200))  # the pipeline sets its adaptive threshold
        self._last_activity = time.monotonic()
        self._user_text: list[str] = []
        self._reply_text: list[str] = []
        self._bye = False
        self._session: Any = None
        self._drop_reply = False      # you said the wake word over JARVIS: the rest of that reply is not played
        self._open_mic_until = 0.0    # ...and the mic stays open (even half duplex) so your next words get through
        self._reply_open = False      # a model reply is streaming in (no turn_complete yet)
        self._audio_at = 0.0          # when JARVIS's voice last arrived (the "always answer" check)
        self._turn_audio = False      # this turn got a spoken reply
        self.tts: Any = None          # Piper/Gemini TTS for the fallback voice (the pipeline passes its own)
        self._tool_running = False
        self._utterance_turn: int | None = None  # the confirmation turn begun while handling the current sentence
        self._held_at = 0.0           # when "One moment, sir." was last said (not repeated within hold_repeat_seconds)
        self._strong = False          # on the stronger model (live.strong) right now

    def interrupt(self) -> None:
        """Wake word while JARVIS talks: stop speaking now and listen to you (called on the event loop)."""
        self.player.flush()
        self._drop_reply = self._reply_open  # only the reply still streaming in; the next one answers you
        self._open_mic_until = time.monotonic() + float(self.s.get("barge_in_listen_seconds", 5))
        self._last_activity = time.monotonic()
        logger.info("Live: interrupted by the wake word")

    # ------------------------------------------------------------ inputs
    def feed(self, frame: bytes) -> None:
        """Called (via the event loop) with each 16 kHz mic frame from the voice thread."""
        if self.half_duplex and self.player.busy() and time.monotonic() >= self._open_mic_until:
            frame = bytes(len(frame))  # mic muted while JARVIS talks on open speakers (no self-interrupt)
        self.mic.put_nowait(frame)

    # ------------------------------------------------------------ setup
    async def _instruction(self, history_messages: int | None = None) -> tuple[str, list[dict[str, str]]]:
        """System instruction (persona + facts + status) and recent history from the normal context builder."""
        built = await self.brain.context_builder.build(str(self.s.get("context_query") or "voice conversation"), [])
        system = "\n\n".join(m["content"] for m in built.messages if m.get("role") == "system" and m.get("content"))
        history = [m for m in built.messages[1:-1] if m.get("role") in ("user", "assistant") and m.get("content")]
        from datetime import datetime

        guidance = str(self.s.get("guidance") or "").replace("{now}", datetime.now().strftime("%A %d %B %Y, %H:%M"))
        if SCREEN_WATCH["on"]:
            guidance += chr(10) + str(self.s.get("screen_watch_note_on") or "")
        count = int(history_messages if history_messages is not None else self.s.get("history_messages", 8))
        return (system + ("\n\n" + guidance if guidance else "")), history[-count:]

    def _keys(self) -> list[tuple[str, str]]:
        """(env name, key) pairs: the main key, then brain_fallback.gemini_key_envs backups that are set."""
        import os

        names = [str(self.config.get("groq.api_key_env") or "")]
        names += [str(k) for k in (self.config.get("brain_fallback.gemini_key_envs") or [])]
        out: list[tuple[str, str]] = []
        for name in names:
            key = os.environ.get(name, "").strip() if name else ""
            if key and all(k != key for _, k in out):
                out.append((name, key))
        return out

    def _plan(self, keys: list[tuple[str, str]], strong: bool) -> list[tuple[str, list[tuple[str, str]]]]:
        """
        (model, keys to try) in order. Normal: every live.models entry with every key (1 -> 2 -> 3 -> 4 -> 5).
        Strong: live.strong.models with live.strong.key_envs first (then the other keys), then the normal plan.
        """
        normal = [(str(m), keys) for m in (self.s.get("models") or [])]
        cfg = dict(self.s.get("strong") or {})
        if not strong or not cfg.get("models"):
            return normal
        preferred = [str(k) for k in (cfg.get("key_envs") or [])]
        ordered = [k for k in keys if k[0] in preferred] + [k for k in keys if k[0] not in preferred]
        return [(str(m), ordered) for m in cfg["models"]] + normal

    async def _connect(self, keys: list[tuple[str, str]], live_config: Any,
                       strong: bool = False) -> tuple[Any, Any, str] | None:
        """
        Try each model with each key (a rate-limited key hands over to the next); an overloaded model
        goes straight to the next model. Returns (manager, session, model) or None.
        """
        from google import genai

        for model, model_keys in self._plan(keys, strong):
            for name, key in model_keys:
                try:
                    manager = genai.Client(api_key=key).aio.live.connect(model=str(model), config=live_config)
                    session = await asyncio.wait_for(manager.__aenter__(), timeout=float(self.s.get("connect_timeout_seconds", 8)))
                    if name != model_keys[0][0]:
                        logger.info("Live connected with the backup key {}", name)
                    return manager, session, str(model)
                except Exception as exc:
                    text = str(exc)
                    logger.warning("Live model {} with {} unavailable ({}); trying the next", model, name, text[:160])
                    if not re.search(r"429|RESOURCE_EXHAUSTED|quota|rate|API key|401|403|PERMISSION", text, re.I):
                        break  # overloaded / timed out / not found: another key won't help this model
        return None

    # ------------------------------------------------------------ run
    async def run(self, preroll: bytes | None = None, opening: str | None = None) -> bool:
        """
        Hold the conversation. `preroll` = audio you already said (sent first); `opening` = something
        JARVIS says first (a call it placed). False = couldn't connect (the caller uses the classic path).
        """
        from google.genai import types

        keys = self._keys()
        if not keys:
            return False
        instruction, history = await self._instruction()
        voice = str(self.s.get("voice_name") or "Charon")
        live_config = types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))),
            system_instruction=instruction,
            # On a Discord call, "call me" makes no sense (and an opening line mentioning a call
            # once made the model try to place one).
            tools=[types.Tool(function_declarations=_declarations(
                self.brain.skills, ("discord_voice_call",) if self.source == "discord_call" else ())
                + [_SCREEN_WATCH_DECL()] + ([_STRONGER_DECL()] if (self.s.get("strong") or {}).get("models") else []))],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            # How quickly Google decides you've finished (shorter = faster replies, may cut long pauses).
            realtime_input_config=types.RealtimeInputConfig(automatic_activity_detection=types.AutomaticActivityDetection(
                silence_duration_ms=int(self.s.get("end_of_speech_ms", 500)),
                end_of_speech_sensitivity=(types.EndSensitivity.END_SENSITIVITY_HIGH
                                           if str(self.s.get("end_of_speech_sensitivity", "low")).lower() == "high"
                                           else types.EndSensitivity.END_SENSITIVITY_LOW))),
        )
        started = time.monotonic()
        connected = await self._connect(keys, live_config)
        if connected is None:
            return False
        manager, session, model = connected
        self._session = session
        self._last_activity = time.monotonic()  # the idle clock starts once you can actually talk
        logger.info("Live conversation open ({}, voice {}) in {:.1f}s", model, voice, time.monotonic() - started)
        log_action("voice", "Live conversation started", model=model)
        reconnects_left = int(self.s.get("reconnect_attempts", 2))
        first = True
        note = str(self.s.get("history_note") or "")
        try:
            while True:
                try:
                    if first:
                        await self._prime(session, history, opening, preroll, note)
                        first = False
                    dropped = await self._supervise(session)
                except Exception as exc:
                    logger.error("Live conversation failed: {}", exc)
                    dropped = exc
                if dropped is None or self.closed.is_set():
                    break
                handover = isinstance(dropped, _Handover)
                if not handover:
                    if reconnects_left <= 0:
                        logger.warning("Live connection lost and reconnecting didn't work; back to the wake word")
                        break
                    reconnects_left -= 1  # a planned handover doesn't use up the reconnects
                    logger.warning("Live connection dropped ({}); reconnecting...", str(dropped)[:160])
                pending = dropped.pending if handover else "".join(self._user_text).strip()
                if handover and dropped.strong is not None:
                    self._strong = dropped.strong
                why = dropped.why if handover else "a new connection"
                # Save what was said so far, so the next session (any key / model) has it in its history.
                if self._reply_text and not handover:
                    await self._finish_turn()
                elif pending:
                    try:
                        await self.brain.memory.aadd_message("user", pending, self.source,
                                                             f"{int(time.time())}-live-handover")
                        logger.info("Live heard: {!r}", pending)
                    except Exception as exc:
                        logger.debug("Live memory save failed: {}", exc)
                try:
                    await manager.__aexit__(None, None, None)
                except Exception:
                    pass
                manager = None
                self._session = None
                self._user_text, self._reply_text = [], []
                self._drop_reply = self._reply_open = False
                self._tool_running = False
                again = await self._connect(keys, live_config, strong=self._strong)
                if again is None and self._strong:
                    self._strong = False
                    again = await self._connect(keys, live_config)
                if again is None:
                    logger.warning("Live reconnect failed; back to the wake word")
                    break
                manager, session, model = again
                self._session = session
                self._last_activity = time.monotonic()
                logger.info("Live handed over to {} ({})", model, why)
                log_action("voice", "Live handover", model=model, why=why)
                # Same conversation, new session: replay it (from memory, so any key / model knows it).
                try:
                    _instr, history = await self._instruction(int(self.s.get("handover_history_messages", 30)))
                except Exception:
                    history = []
                note = str(self.s.get("handover_note") or "").format(why=why)
                if pending:
                    note += " " + str(self.s.get("handover_pending_note") or "").format(text=pending)
                await self._prime(session, history, None, None, note, answer_now=bool(pending))
        finally:
            self.player.flush()
            self.player.close()
            if manager is not None:
                try:
                    await manager.__aexit__(None, None, None)
                except Exception:
                    pass
            self._session = None
            log_action("voice", "Live conversation ended", seconds=round(time.monotonic() - started))
        return True

    async def _prime(self, session: Any, history: list[dict[str, str]], opening: str | None,
                     preroll: bytes | None, note: str = "", answer_now: bool = False) -> None:
        """Send recent history (and a call's opening line / audio you already said) into a fresh session."""
        from google.genai import types

        # They go in ONE message: an opening sent after an open history turn waited for you to speak.
        turns = [types.Content(role="user" if m["role"] == "user" else "model", parts=[types.Part(text=m["content"])])
                 for m in history]
        if note and (turns or answer_now):  # first session: "that conversation is over"; handover: "carry on"
            turns.append(types.Content(role="user", parts=[types.Part(text=note)]))
        gate = getattr(self.brain.skills, "gate", None)
        if gate is not None:
            gate.clear()
        if opening:
            text = str(self.s.get("opening_note") or "{text}").format(text=opening)
            turns.append(types.Content(role="user", parts=[types.Part(text=text)]))
        if turns:
            try:
                await session.send_client_content(turns=turns, turn_complete=bool(opening) or answer_now)
            except Exception as exc:
                logger.debug("Live history replay skipped: {}", exc)
                if opening:
                    await session.send_realtime_input(text=turns[-1].parts[0].text)
        if preroll:
            await self._send_audio(session, preroll)

    async def _supervise(self, session: Any) -> BaseException | None:
        """
        Run the mic, receive and screen tasks until the conversation closes (None) or one of them
        dies because Google dropped the connection (returned, so run() can reconnect). Before, a
        dead receive task went unnoticed and you talked to nothing until the idle timer ran out.
        """
        tasks = [asyncio.create_task(self._pump_mic(session)), asyncio.create_task(self._receive(session)),
                 asyncio.create_task(self._stream_screen(session))]
        watcher = asyncio.create_task(self._watch())
        closed = asyncio.create_task(self.closed.wait())
        try:
            done, _ = await asyncio.wait(tasks + [watcher, closed], return_when=asyncio.FIRST_COMPLETED)
            if self.closed.is_set():
                return None
            for task in done:
                exc = task.exception()
                if exc is not None:
                    return exc
            return ConnectionError("the Live stream ended")  # a task ended without the conversation closing
        finally:
            for task in tasks + [watcher, closed]:
                task.cancel()
            await asyncio.gather(*tasks, watcher, closed, return_exceptions=True)

    async def _send_audio(self, session: Any, pcm: bytes) -> None:
        """Send int16 16 kHz PCM in 100 ms pieces."""
        from google.genai import types

        step = 3200  # 1600 samples
        for i in range(0, len(pcm), step):
            await session.send_realtime_input(audio=types.Blob(data=pcm[i:i + step], mime_type="audio/pcm;rate=16000"))

    async def _pump_mic(self, session: Any) -> None:
        """Mic frames -> Google, until the conversation closes."""
        from google.genai import types

        while not self.closed.is_set():
            frame = await self.mic.get()
            if frame is None:
                break
            await session.send_realtime_input(audio=types.Blob(data=frame, mime_type="audio/pcm;rate=16000"))
            if self.speech_rms and len(frame) >= 2:
                # Counted when SENT, not when captured: words said while connecting are sent in a burst
                # and must still keep the conversation open while Google answers them.
                samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32)
                if float(np.sqrt(np.mean(samples ** 2))) >= self.speech_rms:
                    self._last_activity = time.monotonic()

    async def _stream_screen(self, session: Any) -> None:
        """While screen watching is on: send the screen as images (when it changes, else every few seconds)."""
        from google.genai import types

        interval = float(self.s.get("screen_watch_interval_seconds", 1.5))
        keepalive = float(self.s.get("screen_watch_keepalive_seconds", 10))
        last_small = None
        last_sent = 0.0
        while not self.closed.is_set():
            await asyncio.sleep(interval)
            if not SCREEN_WATCH["on"]:
                last_small = None
                continue
            try:
                jpeg, small = await asyncio.to_thread(_screen_jpeg, int(self.s.get("screen_watch_max_width", 1280)))
            except Exception as exc:
                logger.debug("Screen frame skipped: {}", exc)
                continue
            if jpeg is None:
                continue  # a password manager / banking window is in front: never shown to the model
            changed = last_small is None or float(np.mean(np.abs(small - last_small))) > float(self.s.get("screen_watch_change", 2.0))
            if changed or time.monotonic() - last_sent > keepalive:
                await session.send_realtime_input(video=types.Blob(data=jpeg, mime_type="image/jpeg"))
                last_small, last_sent = small, time.monotonic()

    async def _watch(self) -> None:
        """Close after live.idle_seconds of you saying nothing (and JARVIS not talking)."""
        idle = float(self.s.get("idle_seconds", 15))
        max_minutes = float(self.s.get("max_minutes", 14))  # Google caps audio sessions at ~15 min
        opened = time.monotonic()
        while not self.closed.is_set():
            await asyncio.sleep(0.5)
            if self.player.busy(tail=0.5) or self._tool_running:
                self._last_activity = time.monotonic()
            quiet = time.monotonic() - self._last_activity
            if quiet > idle:
                logger.info("Live conversation idle for {:.0f}s; back to waiting for the wake word", quiet)
                self.closed.set()
            elif time.monotonic() - opened > max_minutes * 60 and not self.player.busy(tail=0.5) \
                    and not self._tool_running and not self._reply_open:
                raise _Handover("Google's session time limit")  # a fresh session carries on, same conversation

    def _is_bye(self, text: str) -> bool:
        """
        'bye', 'go to sleep', 'you can go now' ... anywhere in the sentence (live.end_phrases), or
        'stop' as the whole sentence (live.end_alone_phrases), so "stop the music" doesn't end it.
        """
        norm = re.sub(r"[^\w\s']", " ", text.lower())
        if any(re.search(rf"\b{re.escape(str(p).lower())}\b", norm) for p in (self.s.get("end_phrases") or [])):
            return True
        filler = {str(w).lower() for w in (self.s.get("end_filler_words") or [])}
        rest = " ".join(w for w in norm.split() if w not in filler)
        return rest in {str(p).lower() for p in (self.s.get("end_alone_phrases") or [])}

    async def _receive(self, session: Any) -> None:
        """Google -> speakers, tools, transcripts and memory."""
        from google.genai import types

        from core.guard import begin_turn

        turn_started = False
        while not self.closed.is_set():
            got_any = False
            async for msg in session.receive():
                got_any = True
                if msg.tool_call:
                    if not turn_started:
                        self._utterance_turn = begin_turn("".join(self._user_text).strip()).id
                        turn_started = True
                    responses = []
                    switch: _Handover | None = None
                    for fc in msg.tool_call.function_calls or []:
                        if fc.name == "screen_watch":  # handled here: start/stop streaming the screen to the model
                            on = bool((fc.args or {}).get("enabled", True))
                            SCREEN_WATCH["on"] = on
                            logger.info("Live: screen watching {}", "on" if on else "off")
                            log_action("voice", "Screen watching", on=on)
                            note = str(self.s.get("screen_watch_note_on" if on else "screen_watch_note_off") or "")
                            if on:
                                from automation.system import session_locked

                                if session_locked():  # a locked screen shows nothing; don't let the model guess
                                    note = self.brain.skills.config.message("laptop_locked")
                            responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={
                                "result": {"watching": on, "note": note}}))
                            continue
                        if fc.name == "use_stronger_model":
                            on = bool((fc.args or {}).get("enabled", True))
                            if on != self._strong:
                                switch = _Handover("stronger model" if on else "normal model", strong=on,
                                                   pending="".join(self._user_text).strip())
                            responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={
                                "result": {"switching": on != self._strong}}))
                            continue
                        # A slow tool (a click that asks Gemini where to click...) gets a "One moment, sir."
                        holding = asyncio.create_task(self._hold_on(float(self.s.get("tool_wait_seconds", 5))))
                        self._tool_running = True  # a slow tool isn't you going quiet: don't hang up
                        try:
                            result = await self.brain.skills.call_tool(fc.name, dict(fc.args or {}))
                        finally:
                            holding.cancel()
                            self._tool_running = False
                        logger.info("Live tool {} -> {}", fc.name, result[:120].replace("\n", " "))
                        responses.append(types.FunctionResponse(id=fc.id, name=fc.name, response={"result": result}))
                    await session.send_tool_response(function_responses=responses)
                    self._last_activity = time.monotonic()
                    if switch is not None:
                        if switch.strong and self.s.get("strong_switch_message"):
                            await self._say(str(self.s["strong_switch_message"]))  # "Let me think about that properly, sir."
                        raise switch
                sc = msg.server_content
                if not sc:
                    continue
                if sc.input_transcription and sc.input_transcription.text:
                    self._user_text.append(sc.input_transcription.text)
                    self._last_activity = time.monotonic()
                if sc.interrupted:
                    self.player.flush()  # you started talking over JARVIS
                    self._drop_reply = self._reply_open = False  # what comes next answers you
                if sc.model_turn:
                    if not turn_started:
                        self._utterance_turn = begin_turn("".join(self._user_text).strip()).id
                        turn_started = True
                    for part in sc.model_turn.parts or []:
                        blob = part.inline_data
                        if blob and blob.data:
                            self._reply_open = True
                            self._turn_audio = True
                            self._audio_at = time.monotonic()
                        if blob and blob.data and not self._drop_reply:
                            rate = int((re.search(r"rate=(\d+)", blob.mime_type or "") or [0, 24000])[1])
                            self.player.play(blob.data, rate)
                if sc.output_transcription and sc.output_transcription.text:
                    self._reply_text.append(sc.output_transcription.text)
                if sc.turn_complete:
                    self._drop_reply = self._reply_open = False
                    await self._finish_turn()
                    turn_started = False
                    if self._bye:
                        while self.player.busy():
                            await asyncio.sleep(0.1)
                        self.closed.set()
                        return
            if not got_any and not self.closed.is_set():
                raise ConnectionError("Google closed the Live stream")  # an empty stream = the socket is gone

    async def _run_confirmed(self, user: str) -> bool:
        """
        You said yes to an action the confirmation rail is holding: run it now (through the
        same rail, which checks your yes), then tell the model the result so it can say so.
        Live models often answer "sending it" without calling the tool again, so this isn't
        left to the model. True if an action ran.
        """
        from google.genai import types

        from core.guard import begin_turn, is_affirmative

        gate = getattr(self.brain.skills, "gate", None)
        if gate is None or not is_affirmative(self.config, user):
            return False
        for name in gate.pending_names():
            pending = gate._pending.get(name)
            if not pending:
                continue
            if self._utterance_turn is not None and pending["turn"] >= self._utterance_turn:
                # Held while handling THIS sentence ("Okay, send Ali 'running late'"): the leading "okay"
                # is not a yes to the read-back you haven't heard yet. Wait for a separate yes.
                continue
            begin_turn(user)  # a new turn carrying your yes
            holding = asyncio.create_task(self._hold_on(float(self.s.get("tool_wait_seconds", 5))))
            self._tool_running = True  # a slow send/call isn't you going quiet: don't hang up on it
            try:
                result = await self.brain.skills.call_tool(name, dict(pending["args"]))
            finally:
                holding.cancel()
                self._tool_running = False
            logger.info("Live: you confirmed {} -> {}", name, result[:120].replace(chr(10), " "))
            note = str(self.s.get("confirmed_result_note") or "").format(action=name, result=result[:1500])
            asked = time.monotonic()
            if self._session is not None and note:
                await self._session.send_client_content(
                    turns=[types.Content(role="user", parts=[types.Part(text=note)])], turn_complete=True)
            # The model sometimes says nothing after this note: then JARVIS reports the result itself.
            asyncio.create_task(self._ensure_spoken(asked, str(self.s.get("silent_result_nudge") or ""),
                                                    self._result_sentence(name, result)))
            return True
        return False

    def _result_sentence(self, name: str, result: str) -> str:
        """A short spoken outcome of a tool run, from live.spoken_results (fallback when the model is silent)."""
        import json

        spoken = dict(self.s.get("spoken_results") or {})
        try:
            data = json.loads(result)
        except Exception:
            data = {}
        inner = data.get("result") if isinstance(data.get("result"), dict) else {}
        if data.get("status") == "WAITING_FOR_USER_CONFIRMATION":
            return str(data.get("ask_the_user") or "")
        if data.get("ok") is False or (data.get("ok") is not True and data.get("error")):
            error = str(data.get("error") or "").strip()
            return str(spoken.get("failed") or "That didn't work, sir. {error}").format(error=error[:200]).strip()
        if inner.get("status") == "unverified":
            return str(spoken.get("unverified") or "I did it, sir, but couldn't confirm it on screen. Please check.")
        values = {k: v for k, v in inner.items() if isinstance(v, (str, int, float))}

        class _Blank(dict):
            def __missing__(self, key: str) -> str:  # a missing {field} reads as nothing, never a crash
                return "them" if key == "contact" else ""

        return str(spoken.get(name) or spoken.get("done") or "Done, sir.").format_map(_Blank(values))

    async def _hold_on(self, after: float) -> None:
        """After `after` s of a tool still running, say live.hold_message once per turn (cancelled when it ends)."""
        try:
            await asyncio.sleep(after)
            text = str(self.s.get("hold_message") or "")
            if text and not self.closed.is_set() and not self.player.busy(tail=0.0) and time.monotonic() - self._held_at > float(self.s.get("hold_repeat_seconds", 15)):
                self._held_at = time.monotonic()
                await self._say(text)
        except asyncio.CancelledError:
            pass

    async def _ensure_spoken(self, since: float, nudge: str, fallback: str, hold: bool = False) -> None:
        """
        Every request gets a spoken answer. If the model's voice hasn't arrived within
        live.reply_wait_seconds of `since`: nudge it once; still nothing -> "One moment, sir."
        (`hold`) and wait up to live.give_up_seconds more (Google can be slow under load);
        only then say `fallback` with the local voice. Any model speech cancels the rest.
        """
        wait = float(self.s.get("reply_wait_seconds", 4))

        def answered() -> bool:
            return self.closed.is_set() or self._audio_at > since or self.player.busy(tail=0.0)

        try:
            await asyncio.sleep(wait)
            if answered():
                return
            if nudge and self._session is not None:
                try:
                    await self._session.send_realtime_input(text=nudge)
                except Exception as exc:
                    logger.debug("Live nudge failed: {}", exc)
                self._last_activity = time.monotonic()
                await asyncio.sleep(wait)
                if answered():
                    return
            if hold:
                text = str(self.s.get("hold_message") or "")
                if text and time.monotonic() - self._held_at > float(self.s.get("hold_repeat_seconds", 15)):
                    self._held_at = time.monotonic()
                    await self._say(text)
                deadline = time.monotonic() + float(self.s.get("give_up_seconds", 20))
                while time.monotonic() < deadline:
                    await asyncio.sleep(0.5)
                    self._last_activity = time.monotonic()  # keep the conversation open while waiting
                    if self.closed.is_set() or self._audio_at > since:
                        return
            if not fallback:
                return
            logger.info("Live: no spoken reply; JARVIS says it itself: {!r}", fallback[:120])
            await self._say(fallback)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Fallback reply failed: {}", exc)

    async def _say(self, text: str) -> None:
        """Speak `text` through this conversation's player with the local TTS voice."""
        global _FALLBACK_TTS
        tts = self.tts
        if tts is None:
            if _FALLBACK_TTS is None:
                from voice.tts import TextToSpeech

                _FALLBACK_TTS = await asyncio.to_thread(TextToSpeech, self.config, None)
            tts = _FALLBACK_TTS
        audio = await asyncio.to_thread(tts.synthesize, text, str(self.s.get("fallback_voice") or "piper"))
        if audio is None or not len(audio):
            return
        pcm = np.clip(np.asarray(audio, dtype=np.float32), -32768, 32767).astype(np.int16).tobytes()
        self._last_activity = time.monotonic()  # (not _audio_at: that marks the MODEL's voice)
        self.player.play(pcm, int(tts.sample_rate))
        self._reply_text.append(text)

    async def _finish_turn(self) -> None:
        """Save the exchange to memory (and the web UI), reset the per-turn transcripts."""
        user = "".join(self._user_text).strip()
        reply = "".join(self._reply_text).strip()
        spoke = self._turn_audio
        self._user_text, self._reply_text = [], []
        self._turn_audio = False
        self._last_activity = time.monotonic()
        if not (user or reply):
            return
        if user:
            logger.info("Live heard: {!r}", user)
            self._bye = self._bye or self._is_bye(user)
            ran = await self._run_confirmed(user)
            if not ran and not spoke and not self._bye:
                # You said something and JARVIS answered with silence: nudge it, then answer for it.
                asyncio.create_task(self._ensure_spoken(time.monotonic(), str(self.s.get("silent_nudge") or ""),
                                                        str(self.s.get("silent_fallback") or ""), hold=True))
            gate = getattr(self.brain.skills, "gate", None)
            if gate is not None:  # you moved on: drop requests from earlier turns you didn't say yes to
                from core.guard import CURRENT_TURN

                turn = CURRENT_TURN.get()
                gate.new_message(user, keep_turn=turn.id if turn else None)
            self._utterance_turn = None  # the next sentence is a new one (it may be the yes)
        import uuid

        # Unique per exchange: two in the same second (laptop + Discord call) used to overwrite each other.
        exchange_id = f"{int(time.time())}-live-{uuid.uuid4().hex[:8]}"
        try:
            if user:
                await self.brain.memory.aadd_message("user", user, self.source, exchange_id)
            if reply:
                await self.brain.memory.aadd_message("assistant", reply, self.source, exchange_id)
        except Exception as exc:
            logger.debug("Live memory save failed: {}", exc)
        if reply:
            logger.info("Live said: {!r}", reply[:200])
        log_action("voice", "Live exchange", heard=user[:120], said=reply[:120])
        if self.events is not None:
            try:
                self.events.publish({"type": "external_exchange", "source": self.source, "user": user,
                                     "assistant": reply, "context": {"engine": "live"}})
            except Exception:
                pass
