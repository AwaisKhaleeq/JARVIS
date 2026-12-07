"""
voice/pipeline.py — the voice conversation loop.

Runs in its own background thread (audio I/O blocks) alongside the FastAPI
server. One loop owns the microphone:

    listen for "hey jarvis"  ──or──  push-to-talk pressed in the web UI
            │
            ▼
    chime → record until you stop talking (or PTT released)
            │
            ▼
    faster-whisper transcription
            │
            ▼
    Brain.respond_stream()  (runs on the main asyncio loop)
            │   tokens are grouped into sentences as they stream in
            ▼
    Piper speaks each sentence immediately → SoundPeats headset

Status changes (listening / thinking / speaking / idle) are broadcast through
the EventBus so the web UI orb reflects what JARVIS is doing.

Modes (`voice.mode`): "wake_word" listens continuously for the wake word;
"push_to_talk" only records while the web UI talk button is held.
Push-to-talk always works in both modes.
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

from core.brain import Brain
from core.config import Config
from core.events import STATUS_IDLE, STATUS_LISTENING, STATUS_SPEAKING, STATUS_THINKING, EventBus
from core.logger import log_action

_SENTENCE_END = re.compile(r"[.!?…](?=[\s\"')\]]|$)|\n")


def split_sentences(buffer: str, min_chars: int) -> tuple[list[str], str]:
    """
    Split complete sentences off the front of a streaming text buffer.

    Returns (complete_sentences, remainder). A sentence is only emitted once
    it is at least `min_chars` long, so "Yes." doesn't become its own clip.
    """
    sentences: list[str] = []
    start = 0
    for match in _SENTENCE_END.finditer(buffer):
        end = match.end()
        if end == len(buffer) and buffer[-1] not in "\n":
            break  # wait for following whitespace — could be "3." in "3.14"
        candidate = buffer[start:end].strip()
        if len(candidate) >= min_chars:
            sentences.append(candidate)
            start = end
    return sentences, buffer[start:]


class VoicePipeline:
    """Background thread handling wake word, recording, STT, Brain and TTS."""

    def __init__(self, config: Config, brain: Brain, events: EventBus) -> None:
        """Store settings; models are loaded inside the thread so startup stays fast."""
        self.config = config
        self.brain = brain
        self.events = events
        self.mode = str(config.get("voice.mode", "wake_word"))
        self.sample_rate = int(config.get("voice.sample_rate", 16000))
        self.frame_samples = int(config.get("voice.frame_samples", 1280))
        # "auto" (default): speech = background noise x speech_noise_ratio, clamped to
        # [min_speech_rms, max_speech_rms]. Quiet laptop mics never reach a fixed 350.
        raw_threshold = config.get("voice.silence_threshold", "auto")
        self.auto_threshold = str(raw_threshold).strip().lower() == "auto"
        self.noise_ratio = float(config.get("voice.speech_noise_ratio", 3.5))
        self.min_speech_rms = float(config.get("voice.min_speech_rms", 60))
        self.max_speech_rms = float(config.get("voice.max_speech_rms", 400))
        self.noise_floor = self.min_speech_rms / self.noise_ratio
        self._paused_for_call = False
        self._paused_for_app_call: list[str] = []
        self._phrase_floor = 0.0
        self._phrases = None
        self._live_down_until = 0.0
        # Mic watchdog: Bluetooth headsets often send pure silence until a call app wakes their mic.
        self.dead_window = float(config.get("voice.dead_mic_seconds", 6))
        self.headset_retry = float(config.get("voice.headset_retry_seconds", 60))
        self._primary_input: int | None = None
        self._health = {"start": 0.0, "zeros": 0, "total": 0}
        self._next_probe = 0.0
        self.silence_threshold = self.min_speech_rms if self.auto_threshold else float(raw_threshold)
        self.silence_duration = float(config.get("voice.silence_duration_seconds", 1.2))
        self.initial_silence_timeout = float(config.get("voice.initial_silence_timeout_seconds", 4))
        self.max_record = float(config.get("voice.max_record_seconds", 15))
        self.min_record = float(config.get("voice.min_record_seconds", 0.6))
        self.cooldown = float(config.get("voice.wake_word_cooldown_seconds", 1.5))
        self.restart_delay = float(config.get("voice.restart_delay_seconds", 3))
        self.min_sentence_chars = int(config.get("voice.min_sentence_chars", 12))
        self.chime_enabled = bool(config.get("voice.chime_enabled", True))

        self.ready = False
        self.error: str | None = None
        self.input_device: int | None = None
        self.output_device: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._ptt = threading.Event()
        self._interrupt = threading.Event()
        self._say_queue: queue.Queue[str] = queue.Queue()
        self._cooldown_until = 0.0
        self._mic = None
        self._detector = None
        self._stt = None
        self._tts = None
        self._chime: np.ndarray | None = None

    # -------------------------------------------------------------- control
    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the voice thread. `loop` is the main asyncio loop the Brain runs on."""
        self._loop = loop
        self._thread = threading.Thread(target=self._run, name="jarvis-voice", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Ask the voice thread to exit and stop any playback."""
        self._stop.set()
        self._interrupt.set()
        if self._tts:
            self._tts.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

    def ptt_press(self) -> None:
        """Push-to-talk pressed (called from the web UI WebSocket)."""
        if self._tts:
            self.interrupt()
        self._ptt.set()

    def ptt_release(self) -> None:
        """Push-to-talk released."""
        self._ptt.clear()

    def interrupt(self) -> None:
        """Stop speaking right now and drop the rest of the current reply."""
        self._interrupt.set()
        if self._tts:
            self._tts.stop()

    def say(self, text: str) -> None:
        """Queue text to be spoken (e.g. web UI replies or notifications) when the mic loop is free."""
        if text and text.strip():
            self._say_queue.put(text)

    def status(self) -> dict[str, Any]:
        """Return voice subsystem status for /api/status."""
        return {
            "ready": self.ready,
            "mode": self.mode,
            "error": self.error,
            "input_device": self.input_device,
            "output_device": self.output_device,
            "wake_word": self.config.get("jarvis.wake_word") if self._detector else None,
        }

    # --------------------------------------------------------------- thread
    def _init_components(self) -> None:
        """Detect devices and load wake word, STT and TTS models (runs in the voice thread)."""
        from voice.audio import MicrophoneStream, MultiMicStream, find_device, make_chime
        from voice.stt import SpeechToText
        from voice.tts import TextToSpeech

        self.input_device = find_device(self.config, "input")
        if not self.config.get("voice.multi_mic", True) and self.input_device is not None:
            from voice.audio import find_backup_input, headset_mic_allowed, list_devices

            name = next((d["name"] for d in list_devices() if d["index"] == self.input_device), "")
            if not headset_mic_allowed(self.config, name):  # a Bluetooth mic would mute the headset's audio
                self.input_device = find_backup_input(self.config, self.input_device)
        self._primary_input = self.input_device
        self.output_device = find_device(self.config, "output")
        self.multi_mic = bool(self.config.get("voice.multi_mic", True))
        if self.multi_mic:  # headset + laptop mic (+ any match) at once; follows the one you speak into
            self._mic = MultiMicStream(self.config, self.sample_rate, self.frame_samples)
        else:
            self._mic = MicrophoneStream(self.input_device, self.sample_rate, self.frame_samples)
        self._stt = SpeechToText(self.config)
        self._tts = TextToSpeech(self.config, self.output_device)
        if self.mode == "wake_word":
            try:
                from voice.wake_word import WakeWordDetector

                self._detector = WakeWordDetector(self.config)
            except Exception as exc:
                logger.error("Wake word unavailable ({}); falling back to push-to-talk", exc)
                self.mode = "push_to_talk"
        self._phrases = None
        if self.config.get("voice.phrase_wake_enabled", True):
            try:
                from voice.phrase_wake import PhraseWake

                self._phrases = PhraseWake(self.config, self.sample_rate, self.frame_samples)
                if self.mode == "push_to_talk" and self._detector is None:
                    self.mode = "wake_word"  # phrase wake works without OpenWakeWord
            except Exception as exc:
                logger.warning("Extra wake words unavailable ({}); only 'hey jarvis' works", exc)
        if self.chime_enabled:
            self._chime = make_chime(float(self.config.get("voice.chime_frequency_hz", 880)),
                                     float(self.config.get("voice.chime_duration_seconds", 0.12)),
                                     self._tts.sample_rate)

    def _run(self) -> None:
        """Thread entry point: load models, then run the listen loop forever, restarting on errors."""
        try:
            self._init_components()
            self.ready = True
            log_action("voice", "Voice pipeline ready", mode=self.mode,
                       input_device=self.input_device, output_device=self.output_device)
            self.events.publish_threadsafe({"type": "voice_status", **self.status()})
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            logger.exception("Voice pipeline failed to start — text-only mode: {}", exc)
            self.events.publish_threadsafe({"type": "voice_status", **self.status()})
            return

        while not self._stop.is_set():
            try:
                self._open_mic()
                self._listen_loop()
            except Exception as exc:
                if type(exc).__name__ == "PortAudioError":  # mic unplugged / Bluetooth dropped: routine
                    logger.warning("Headset/microphone disconnected; using the laptop mic and speakers until it's back")
                    logger.debug("Microphone error: {}", exc)
                    self._mic.device = self.input_device = None  # Windows default mic; the watchdog returns to the headset
                    self.output_device = None                     # the headset's output index is gone too
                    if self._tts is not None:
                        self._tts.output_device = None
                    self._next_probe = time.monotonic() + self.headset_retry
                else:
                    logger.exception("Voice loop error (restarting in {}s): {}", self.restart_delay, exc)
                self.events.set_status_threadsafe(STATUS_IDLE, "voice")
            finally:
                if self._mic:
                    self._mic.close()
            self._stop.wait(self.restart_delay)

    def _open_mic(self) -> None:
        """Open the detected mic; if it refuses, fall back to the Windows default input."""
        try:
            self._mic.open()
        except Exception as exc:
            if self._mic.device is None:
                raise
            logger.warning("Mic device {} failed to open ({}); falling back to the default input",
                           self._mic.device, exc)
            self._mic.device = self.input_device = None
            self._mic.open()

    def _listen_loop(self) -> None:
        """Read mic frames; trigger an utterance on wake word or push-to-talk."""
        while not self._stop.is_set():
            self._speak_queued()
            frame = self._mic.read()
            self._hud_level(frame)
            if self.multi_mic:
                self._follow_devices()
            else:
                self._check_mic_health(frame)
            self._track_noise(frame)
            if self._ptt.is_set():
                self._handle_utterance(trigger="push_to_talk", first_frame=frame)
                continue
            if self._on_call():
                continue  # a Discord call with JARVIS hears you, or you're on a call in another app: stay quiet
            if self.mode != "wake_word" or time.monotonic() < self._cooldown_until:
                continue
            if self._detector and self._detector.detect(frame):
                if self._phrases:  # this audio is handled; don't let the phrase checker wake again on it
                    self._phrases.reset()
                    self._phrases.drain()
                if not self._run_live("wake_word"):
                    self._handle_utterance(trigger="wake_word")
                self._after_wake()
                continue
            if self._phrases:
                self._phrases.feed(frame, self.silence_threshold)
                try:
                    rest, heard_at, burst, quick_text = self._phrases.hits.get_nowait()
                except queue.Empty:
                    continue
                if heard_at < self._phrase_floor:
                    continue  # from audio before/while an earlier request was handled
                self._phrases.reset()
                if self._detector:
                    self._detector.reset()
                words = [w for w in rest.split() if w]
                with_command = len(words) >= int(self.config.get("voice.phrase_wake_min_command_words", 2))
                # Live: the burst itself goes to Gemini ("Jay, play the next song" is answered at once).
                if self._run_live("phrase", burst if with_command else None):
                    self._after_wake()
                    continue
                if with_command:
                    # The tiny model is for spotting the name; re-read the request with the main model.
                    rest = self._phrases.command_from(self._stt.transcribe(burst) or "", quick_text) or rest
                    self._handle_utterance(trigger="phrase", command=rest)  # "Jarvis, what time is it?"
                else:
                    self._handle_utterance(trigger="wake_word")           # "Hey Jay" -> beep, then listen
                self._after_wake()

    # ------------------------------------------------------------ Gemini Live
    def _live_enabled(self) -> bool:
        """voice.engine: live, and Live hasn't failed in the last live.retry_after_failure_seconds."""
        return (str(self.config.get("voice.engine", "live")).lower() == "live" and self._loop is not None
                and time.monotonic() >= self._live_down_until)

    def _run_live(self, trigger: str, preroll: np.ndarray | None = None) -> bool:
        """
        Hold a Gemini Live conversation (voice/live.py) on this thread's mic. True if it ran;
        False if Live is off or couldn't connect (the caller then uses the classic path).
        """
        self._cancel_discord_ring()
        if not self._live_enabled():
            return False
        try:
            from voice.live import LiveConversation
        except Exception as exc:
            logger.warning("Gemini Live unavailable ({}); using the classic voice path", exc)
            self._live_down_until = time.monotonic() + 3600
            return False
        live = self.config.get("live") or {}
        conv = LiveConversation(self.config, self.brain, self.output_device, self.events)
        conv.speech_rms = self.silence_threshold  # same adaptive speech threshold as the wake word path
        conv.tts = self._tts  # speaks for Live if it ever goes silent (voice/live.py _ensure_spoken)
        conv.half_duplex = self._half_duplex()
        log_action("voice", "Listening", trigger=trigger, engine="live")
        self.events.set_status_threadsafe(STATUS_LISTENING, "voice")
        if self._chime is not None and preroll is None:
            from voice.audio import play_audio

            play_audio(self._chime, self._tts.sample_rate, self.output_device)
        self._mic.flush()
        future = asyncio.run_coroutine_threadsafe(conv.run(preroll.tobytes() if preroll is not None else None), self._loop)
        speaking = False
        barge_in = bool(live.get("wake_barge_in", True))
        barge_quiet_until = 0.0
        try:
            while not future.done() and not self._stop.is_set():
                frame = self._mic.read()
                self._hud_level(frame)
                # Headset (dis)connected mid-conversation: re-scan only between replies (re-scanning resets
                # the audio system, which must not happen under a stream that's playing).
                if self.multi_mic and not conv.player.busy(tail=0.0) and self._follow_devices():
                    conv.player.device = self.output_device
                    conv.half_duplex = self._half_duplex()  # headset gone = open speakers: mute the mic while it talks
                if self._on_call():
                    break  # a Discord call took over, or a call started in another app (WhatsApp...)
                self._loop.call_soon_threadsafe(conv.feed, frame.tobytes())
                now_speaking = conv.player.busy(tail=0.0)
                if now_speaking != speaking:
                    speaking = now_speaking
                    self.events.set_status_threadsafe(STATUS_SPEAKING if speaking else STATUS_LISTENING, "voice")
                    self._reset_wake()  # fresh wake listening for each reply
                if barge_in and speaking and time.monotonic() >= barge_quiet_until and self._wake_heard(frame):
                    # "Jarvis" / "Hey Jay" while JARVIS talks: stop it mid-sentence and listen
                    self._loop.call_soon_threadsafe(conv.interrupt)
                    self._reset_wake()
                    barge_quiet_until = time.monotonic() + float(live.get("barge_in_cooldown_seconds", 2))
        finally:
            self._loop.call_soon_threadsafe(conv.closed.set)
            self.events.set_status_threadsafe(STATUS_IDLE, "voice")
        try:
            ran = bool(future.result(timeout=10))
        except Exception as exc:
            logger.error("Live conversation error: {}", exc)
            ran = False
        if not ran:
            retry = float(live.get("retry_after_failure_seconds", 300))
            self._live_down_until = time.monotonic() + retry
            logger.warning("Gemini Live couldn't connect; classic voice path for the next {:.0f} s", retry)
        self._mic.flush()
        if self._detector:
            self._detector.reset()
        return ran

    def _half_duplex(self) -> bool:
        """live.half_duplex: auto = mute the mic while JARVIS talks on open speakers; headset = talk over it."""
        mode = str((self.config.get("live") or {}).get("half_duplex", "auto")).lower()
        if mode != "auto":
            return mode in ("true", "yes", "on", "1")
        if self.output_device is None:
            return True  # the Windows default speaker
        from voice.audio import list_devices

        name = next((d["name"] for d in list_devices() if d["index"] == self.output_device), "")
        hint = str(self.config.get("jarvis.audio_device_hint") or "").lower()
        return not (hint and hint in name.lower())

    def _hud_level(self, frame: np.ndarray) -> None:
        """Mic loudness for the HUD's reactor (~8 times a second, only while a HUD is open)."""
        now = time.monotonic()
        if now - getattr(self, "_hud_at", 0.0) < 0.12 or not (self.events and self.events.has_subscribers):
            return
        self._hud_at = now
        rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
        self.events.publish_threadsafe({"type": "audio_level", "rms": round(rms, 1),
                                        "threshold": round(float(self.silence_threshold), 1)})

    @staticmethod
    def _cancel_discord_ring() -> None:
        """You woke JARVIS on the laptop: if it's ringing you on Discord, you're clearly here, so stop."""
        try:
            from interfaces.discord.voice_call import cancel_ring

            cancel_ring()
        except Exception:
            pass

    def _wake_heard(self, frame: np.ndarray) -> bool:
        """One mic frame through the wake word model and the phrase checker: was a wake word said?"""
        if self._detector and self._detector.detect(frame):
            return True
        if self._phrases:
            self._phrases.feed(frame, self.silence_threshold)
            try:
                self._phrases.hits.get_nowait()
                return True
            except queue.Empty:
                pass
        return False

    def _reset_wake(self) -> None:
        """Forget audio the wake listeners have buffered."""
        if self._detector:
            self._detector.reset()
        if self._phrases:
            self._phrases.reset()
            self._phrases.drain()

    def _switch_mic(self, device: int | None, reason: str) -> None:
        """Reopen the mic stream on another device."""
        logger.log("INFO" if "back" in reason else "WARNING", "{} -> microphone device {}", reason,
                   device if device is not None else "Windows default")
        log_action("voice", "Switched microphone", device=device, reason=reason)
        self._mic.close()
        self._mic.device = self.input_device = device
        self._mic.open()
        self._health = {"start": time.monotonic(), "zeros": 0, "total": 0}
        if self._detector:
            self._detector.reset()

    def _try_headset(self) -> None:
        """
        On the backup mic: is the headset connected and sending audio again? Runs on the
        voice thread (the device list refresh would break a stream open elsewhere), so
        listening pauses for about half a second, once per headset_retry_seconds.
        """
        from voice.audio import find_device, headset_connected, list_devices, mic_is_live

        if not headset_connected(self.config):
            return  # headset off / connected to the phone: keep the laptop mic, no reopen, no log spam
        hints = [str(h).lower() for h in [self.config.get("jarvis.audio_device_hint")] if h]
        self._mic.close()
        try:
            try:
                import sounddevice as sd

                sd._terminate()  # refresh PortAudio's device list (Bluetooth devices come and go)
                sd._initialize()
            except Exception as exc:
                logger.debug("Audio device refresh failed: {}", exc)
            device = find_device(self.config, "input")
            name = next((d["name"] for d in list_devices() if d["index"] == device), "")
            from voice.audio import headset_mic_allowed

            if (device is not None and any(h in name.lower() for h in hints) and headset_mic_allowed(self.config, name)
                    and mic_is_live(device, self.sample_rate)):
                self._primary_input = device
                self.output_device = find_device(self.config, "output")  # its index changed too
                if self._tts is not None:
                    self._tts.output_device = self.output_device
                self._switch_mic(device, "Headset is back")
                return
            from voice.audio import find_backup_input

            backup = find_backup_input(self.config, device)  # indices may have shifted too
        except Exception as exc:
            logger.debug("Headset check failed: {}", exc)
            backup = None
        self._mic.device = self.input_device = backup
        self._mic.open()

    def _check_mic_health(self, frame: np.ndarray) -> None:
        """Fail over to the backup mic when the current one only sends digital silence; switch back later."""
        now = time.monotonic()
        on_backup = self.input_device != self._primary_input
        if on_backup:
            if now >= self._next_probe:
                self._next_probe = now + self.headset_retry
                self._try_headset()
            return
        h = self._health
        if not h["start"]:
            h["start"] = now
        h["zeros"] += int(np.count_nonzero(frame == 0))
        h["total"] += int(frame.size)
        if now - h["start"] < self.dead_window:
            return
        dead = h["total"] and h["zeros"] / h["total"] > 0.97
        self._health = {"start": now, "zeros": 0, "total": 0}
        if dead:
            from voice.audio import find_backup_input

            backup = find_backup_input(self.config, self._primary_input)
            if backup is None and self._primary_input is None:
                logger.warning("Microphone is silent and there's no other mic to switch to")
                return
            self._next_probe = now + self.headset_retry
            self._switch_mic(backup, "Headset mic is silent (Bluetooth mics often wake only for calls)")

    def _after_wake(self) -> None:
        """A request was handled: ignore phrase hits from audio captured before now."""
        self._phrase_floor = time.monotonic()
        if self._phrases:
            self._phrases.reset()
            self._phrases.drain()

    def _follow_devices(self) -> bool:
        """
        Headset connected / disconnected -> re-scan the mics and move the speaker with them:
        headset connected = its mic and its headphones; disconnected = laptop mic and speakers.
        True if the devices changed.
        """
        generation = self._mic.generation
        self._mic.maintain()
        if self._mic.generation == generation:
            return False
        from voice.audio import find_device, headset_connected

        self.output_device = find_device(self.config, "output") if headset_connected(self.config) else None
        if self._tts is not None:
            self._tts.output_device = self.output_device
        logger.info("Speaking through {}", "the headset" if self.output_device is not None else "the Windows default speaker")
        return True

    def _on_call(self) -> bool:
        """
        True while the laptop mic must stay quiet: JARVIS is on a Discord call with you, or you're on
        a call in another app (WhatsApp, Zoom, Meet, Teams, Discord...) that is using the microphone
        (voice.pause_during_calls). Otherwise JARVIS would hear the call and answer it.
        """
        if self._discord_call_active():
            return True
        if not self.config.get("voice.pause_during_calls", True):
            return False
        from voice.call_detect import mic_apps

        apps = mic_apps(self.config)
        if apps and not self._paused_for_app_call:
            logger.info("Call in {}: JARVIS stops listening until it ends", ", ".join(apps))
            log_action("voice", "Paused for a call", apps=", ".join(apps))
            if self._detector:
                self._detector.reset()
        elif not apps and self._paused_for_app_call:
            logger.info("Call in {} ended: listening again", ", ".join(self._paused_for_app_call))
            self._mic.flush()
            self._reset_wake()
        self._paused_for_app_call = list(apps)
        return bool(apps)

    def _discord_call_active(self) -> bool:
        """True while JARVIS is in a Discord voice call (the laptop mic then stays quiet)."""
        if not self.config.get("voice.pause_during_discord_call", True):
            return False
        try:
            from interfaces.discord.voice_call import talking

            active = talking()  # on the call; while it's only ringing, the laptop still listens
        except Exception:
            return False
        if active and not self._paused_for_call:
            logger.info("Discord call active: laptop wake word paused")
            if self._detector:
                self._detector.reset()
        elif not active and self._paused_for_call:
            logger.info("Discord call ended: laptop wake word listening again")
            self._mic.flush()
        self._paused_for_call = active
        return active

    def _track_noise(self, frame: np.ndarray) -> None:
        """Follow the room's background level (slow average) and derive the speech threshold."""
        if not self.auto_threshold:
            return
        rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
        if rms < self.noise_floor * 3 or rms < self.min_speech_rms:  # ignore speech/bursts
            self.noise_floor += (rms - self.noise_floor) * 0.02
        self.silence_threshold = min(self.max_speech_rms, max(self.min_speech_rms, self.noise_floor * self.noise_ratio))

    # ------------------------------------------------------------ utterance
    def _speak_queued(self) -> None:
        """Speak any text queued with say() (held, not dropped, while you're on a call)."""
        if not self._say_queue.empty() and self._on_call():
            return
        while not self._say_queue.empty():
            try:
                text = self._say_queue.get_nowait()
            except queue.Empty:
                return
            self._interrupt.clear()
            self.events.set_status_threadsafe(STATUS_SPEAKING, "voice")
            self._tts.speak(text)
            self.events.set_status_threadsafe(STATUS_IDLE, "voice")
            self._after_speaking()

    def _after_speaking(self) -> None:
        """Drop audio captured while JARVIS was talking and reset the wake word buffer."""
        self._mic.flush()
        if self._detector:
            self._detector.reset()
        self._cooldown_until = time.monotonic() + self.cooldown

    def _handle_utterance(self, trigger: str, first_frame: np.ndarray | None = None,
                          command: str | None = None) -> None:
        """Record, transcribe and answer one spoken request (`command` = already heard, answer it now)."""
        self._cancel_discord_ring()
        log_action("voice", "Listening", trigger=trigger)
        self.events.set_status_threadsafe(STATUS_LISTENING, "voice")
        try:
            if command:
                self.events.set_status_threadsafe(STATUS_THINKING, "voice")
                log_action("voice", "Transcribed speech", text=command)
                self.events.publish_threadsafe({"type": "voice_transcript", "text": command})
                self._converse(command)
                return
            if self._chime is not None and trigger == "wake_word":
                from voice.audio import play_audio

                play_audio(self._chime, self._tts.sample_rate, self.output_device)
                self._mic.flush()

            audio = self._record(trigger, first_frame)
            if len(audio) < self.min_record * self.sample_rate:
                logger.info("Didn't hear you after the wake word (speech threshold {:.0f}, background {:.0f})",
                            self.silence_threshold, self.noise_floor)
                return

            self.events.set_status_threadsafe(STATUS_THINKING, "voice")
            text = self._stt.transcribe(audio)
            if not text:
                logger.info("Heard nothing intelligible")
                return
            log_action("voice", "Transcribed speech", text=text)
            self.events.publish_threadsafe({"type": "voice_transcript", "text": text})
            self._converse(text)
        finally:
            self.events.set_status_threadsafe(STATUS_IDLE, "voice")
            self._after_speaking()

    def _record(self, trigger: str, first_frame: np.ndarray | None) -> np.ndarray:
        """
        Capture an utterance.

        Push-to-talk: record while the button is held (up to max_record_seconds).
        Wake word: record until `silence_duration_seconds` of silence after speech,
        or give up after `initial_silence_timeout_seconds` with no speech.
        """
        frames: list[np.ndarray] = [first_frame] if first_frame is not None else []
        frame_seconds = self.frame_samples / self.sample_rate
        max_frames = int(self.max_record / frame_seconds)
        silence_frames_needed = int(self.silence_duration / frame_seconds)
        initial_timeout_frames = int(self.initial_silence_timeout / frame_seconds)
        speech_started = False
        silent_run = 0

        while len(frames) < max_frames and not self._stop.is_set():
            if trigger == "push_to_talk" and not self._ptt.is_set():
                break
            frame = self._mic.read()
            frames.append(frame)
            if trigger == "push_to_talk":
                continue
            rms = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2)))
            if rms >= self.silence_threshold:
                speech_started, silent_run = True, 0
            else:
                silent_run += 1
            if speech_started and silent_run >= silence_frames_needed:
                break
            if not speech_started and len(frames) >= initial_timeout_frames:
                return np.zeros(0, dtype=np.int16)
        return np.concatenate(frames) if frames else np.zeros(0, dtype=np.int16)

    def _converse(self, text: str) -> None:
        """Send text to the Brain on the main loop and speak sentences as they stream back."""
        if self._loop is None:
            return
        self._interrupt.clear()
        sentences: queue.Queue[str | None] = queue.Queue()
        future = asyncio.run_coroutine_threadsafe(self._produce_sentences(text, sentences), self._loop)
        spoke_any = False
        audio: queue.Queue[np.ndarray | None] = queue.Queue()

        def synthesise() -> None:
            """Worker: turn sentences into audio ahead of playback (no gap between sentences)."""
            while not self._stop.is_set():
                try:
                    sentence = sentences.get(timeout=0.25)
                except queue.Empty:
                    if future.done() and sentences.empty():
                        break
                    continue
                if sentence is None:
                    break
                if self._interrupt.is_set():
                    continue  # drain remaining sentences silently
                try:
                    audio.put(self._tts.synthesize(sentence))
                except Exception as exc:
                    logger.error("TTS failed: {}", exc)
            audio.put(None)

        threading.Thread(target=synthesise, name="jarvis-tts-ahead", daemon=True).start()
        from voice.audio import play_audio

        while not self._stop.is_set():
            clip = audio.get()
            if clip is None:
                break
            if self._interrupt.is_set() or clip.size == 0:
                continue
            if not spoke_any:
                self.events.set_status_threadsafe(STATUS_SPEAKING, "voice")
                spoke_any = True
            try:
                play_audio(clip, self._tts.sample_rate, self.output_device)
            except Exception as exc:
                logger.error("Playback failed: {}", exc)
        try:
            future.result(timeout=1)
        except Exception as exc:
            logger.error("Voice reply generation failed: {}", exc)
        if spoke_any:
            log_action("voice", "Spoke reply")

    async def _produce_sentences(self, text: str, out: "queue.Queue[str | None]") -> None:
        """Coroutine (main loop): stream the Brain's reply and push complete sentences to `out`."""
        buffer = ""
        try:
            from voice.stt import language_note

            note = language_note(self.config, getattr(self._stt, "last_language", "en"))
            async for event in self.brain.respond_stream(text, source="voice", note=note):
                if event["type"] == "token":
                    buffer += event["text"]
                    ready, buffer = split_sentences(buffer, self.min_sentence_chars)
                    for sentence in ready:
                        out.put(sentence)
            if buffer.strip():
                out.put(buffer.strip())
        except Exception as exc:
            logger.exception("Streaming reply to voice failed: {}", exc)
        finally:
            out.put(None)
