"""
voice/phrase_wake.py — extra wake words: "Jarvis", "Hey Jay", "Jay", "OK Jarvis", ...

OpenWakeWord only ships a "hey jarvis" model, so other names are caught a
different way: every short burst of speech (voice.phrase_wake_max_seconds) is
transcribed by a tiny, fast Whisper model in a worker thread and matched
against voice.wake_phrases. A match wakes JARVIS; if you said the request in
the same breath ("Jarvis, what time is it?"), it's answered straight away
without the beep-and-listen step.

The OpenWakeWord detector keeps running for "hey jarvis" (it's instant); the
pipeline drops phrase hits for audio that overlaps a wake it already handled.
"""

from __future__ import annotations

import collections
import os
import queue
import re
import threading
import time
from typing import Any

import numpy as np
from loguru import logger

from core.config import Config


def wake_pattern(config: Config) -> "re.Pattern[str]":
    """Regex for '<optional lead word> <wake name> <rest>' built from voice.wake_phrases / wake_lead_words."""
    names = [str(n).lower() for n in (config.get("voice.wake_phrases") or ["jarvis", "jay"])]
    lead = [str(w).lower() for w in (config.get("voice.wake_lead_words") or ["hey", "hi", "ok", "okay", "yo"])]
    return re.compile(
        rf"^\s*(?:(?:{'|'.join(map(re.escape, lead))})[\s,]+)?(?:{'|'.join(map(re.escape, names))})\b[\s,.!?:;-]*(?P<rest>.*)$",
        re.IGNORECASE)


def match_wake(config: Config, pattern: "re.Pattern[str]", text: str) -> str | None:
    """
    '' if `text` is just a wake phrase, the request if one follows it, None if it doesn't start
    with a wake phrase. A "request" made only of wake names ("Jarvas Javis Javis") counts as ''.
    """
    hit = pattern.match((text or "").strip())
    if not hit:
        return None
    rest = hit.group("rest").strip(" ,.!?")
    names = {str(n).lower() for n in (config.get("voice.wake_phrases") or [])}
    lead = {str(w).lower() for w in (config.get("voice.wake_lead_words") or [])}
    words = [w for w in re.findall(r"[a-z']+", rest.lower())]
    if words and all(w in names or w in lead for w in words):
        return ""
    return rest


def looks_hallucinated(config: Config, text: str) -> bool:
    """Whisper on music/noise: the same word over and over, or nothing but wake names."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    if len(words) < 3:
        return False
    names = {str(n).lower() for n in (config.get("voice.wake_phrases") or [])}
    top = max(words.count(w) for w in set(words))
    return top / len(words) >= 0.5 or sum(w in names for w in words) >= 3


class PhraseWake:
    """Segment speech, transcribe each short segment, report wake-phrase hits."""

    def __init__(self, config: Config, sample_rate: int, frame_samples: int) -> None:
        """Read voice.* settings; the Whisper model loads in the worker on first use."""
        self.config = config
        self.rate = sample_rate
        self.frame_seconds = frame_samples / sample_rate
        self.max_seconds = float(config.get("voice.phrase_wake_max_seconds", 6))
        self.min_seconds = float(config.get("voice.phrase_wake_min_seconds", 0.15))
        self.end_silence = float(config.get("voice.phrase_wake_end_silence_seconds", 0.75))
        self.pattern = wake_pattern(config)
        self.min_logprob = float(config.get("voice.phrase_wake_min_logprob", -0.9))
        self.max_no_speech = float(config.get("voice.phrase_wake_max_no_speech", 0.5))
        self.segments: "queue.Queue[tuple[np.ndarray, float]]" = queue.Queue(maxsize=4)
        self.hits: "queue.Queue[tuple[str, float, np.ndarray, str]]" = queue.Queue()
        self._pre = collections.deque(maxlen=4)  # ~0.3 s before speech starts
        self._frames: list[np.ndarray] = []
        self._silent = 0.0
        self._model: Any = None
        self._stop = threading.Event()
        threading.Thread(target=self._worker, name="jarvis-phrase-wake", daemon=True).start()

    # ------------------------------------------------------------ segmenting
    def feed(self, frame: np.ndarray, speech_threshold: float) -> None:
        """Called for every mic frame from the listen loop (cheap: RMS only)."""
        loud = float(np.sqrt(np.mean(frame.astype(np.float32) ** 2))) >= speech_threshold
        if not self._frames:
            if loud:
                self._frames = [*self._pre, frame]
                self._silent = 0.0
            else:
                self._pre.append(frame)
            return
        self._frames.append(frame)
        self._silent = 0.0 if loud else self._silent + self.frame_seconds
        length = len(self._frames) * self.frame_seconds
        if self._silent >= self.end_silence or length >= self.max_seconds:
            if self.min_seconds <= length - self._silent and length < self.max_seconds:
                try:
                    self.segments.put_nowait((np.concatenate(self._frames), time.monotonic()))
                except queue.Full:
                    pass  # worker busy: skip (the next burst gets checked)
            self.reset()

    def reset(self) -> None:
        """Forget the speech collected so far (another wake path fired)."""
        self._frames = []
        self._pre.clear()
        self._silent = 0.0

    def drain(self) -> None:
        """Drop queued segments and hits (they belong to audio that was already handled)."""
        for q in (self.segments, self.hits):
            while not q.empty():
                try:
                    q.get_nowait()
                except queue.Empty:
                    break

    # ------------------------------------------------------------ matching
    def match(self, text: str) -> str | None:
        """'' if text is just a wake phrase, the request if one follows it, None if no wake phrase."""
        return match_wake(self.config, self.pattern, text)

    def command_from(self, accurate_text: str, quick_text: str) -> str:
        """
        The request part of a burst: from the main model's (more accurate) transcript,
        minus the wake words the tiny model found ("Hey Jay" may come out as "Hey day").
        """
        exact = self.match(accurate_text)
        if exact is not None:
            return exact
        quick_rest = self.match(quick_text) or ""
        skip = max(0, len(quick_text.split()) - len(quick_rest.split()))
        words = accurate_text.split()
        return " ".join(words[skip:]).strip(" ,.!?") if len(words) > skip else quick_rest

    def _load(self) -> Any:
        """Tiny Whisper model for wake checks (separate from the main STT so they never block each other)."""
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from faster_whisper import WhisperModel

        models_dir = self.config.path("paths.models_dir") / "whisper"
        name = str(self.config.get("voice.phrase_wake_model", "tiny.en"))
        logger.info("Loading wake-phrase model '{}' (Jarvis / Hey Jay / Jay)...", name)
        return WhisperModel(name, device="cpu", compute_type="int8", download_root=str(models_dir),
                            cpu_threads=int(self.config.get("voice.phrase_wake_threads", 2)))

    def _worker(self) -> None:
        """Transcribe queued segments and report wake-phrase hits."""
        try:
            self._model = self._load()  # load at startup so the first "Jarvis" is quick
        except Exception as exc:
            logger.warning("Wake-phrase model failed to load: {}", exc)
        while not self._stop.is_set():
            try:
                audio, at = self.segments.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if self._model is None:
                    self._model = self._load()
                # No name hints (they made Whisper invent "Javis Javis..." from music) and a speech
                # detector first, so music and noise never reach the name check.
                segments, _ = self._model.transcribe(
                    audio.astype(np.float32) / 32768.0, language="en", beam_size=1,
                    without_timestamps=True, condition_on_previous_text=False, vad_filter=True)
                segments = [s for s in segments
                            if s.no_speech_prob <= self.max_no_speech and s.avg_logprob >= self.min_logprob]
                text = " ".join(s.text.strip() for s in segments).strip()
                if looks_hallucinated(self.config, text):
                    logger.debug("Ignored wake-phrase hallucination: {!r}", text)
                    continue
            except Exception as exc:
                logger.warning("Wake-phrase check failed: {}", exc)
                continue
            rest = self.match(text) if text else None
            if rest is not None:
                logger.info("Wake phrase heard: {!r}", text)
                self.hits.put((rest, at, audio, text))

    def stop(self) -> None:
        """Stop the worker thread."""
        self._stop.set()
