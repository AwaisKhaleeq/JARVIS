"""
voice/stt.py — speech-to-text: Gemini (accurate, English/Urdu/Hindi), local Whisper fallback.

stt.engine (config.yaml):
  gemini — the audio is sent to the brain's Gemini model, which transcribes
           accents and Bluetooth-headset audio far better than a small local
           model, and understands Urdu and Hindi (~1.7-2.8 s on this laptop).
           Falls back to local Whisper on any error or after stt.cloud_timeout_seconds.
  local  — faster-whisper `whisper.model` on the CPU only (no audio leaves the laptop).

Input: 16 kHz mono int16 numpy audio (from voice/pipeline.py and the Discord call).
Output: the transcribed text; `last_language` holds "en", "ur" or "hi".
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import wave

import numpy as np
from loguru import logger

from core.config import Config

_ARABIC = re.compile(r"[؀-ۿ]")
_DEVANAGARI = re.compile(r"[ऀ-ॿ]")


def script_language(text: str) -> str | None:
    """'ur' for Urdu script, 'hi' for Devanagari, None for Latin/other."""
    if _ARABIC.search(text or ""):
        return "ur"
    if _DEVANAGARI.search(text or ""):
        return "hi"
    return None


def language_note(config: Config, language: str | None) -> str | None:
    """Per-turn instruction telling the brain which language to answer a spoken request in."""
    if not language or language == "en":
        return None
    return (config.get("languages.voice_reply_notes") or {}).get(language)


class SpeechToText:
    """Transcribes recorded utterances (Gemini first when configured, else / on failure local Whisper)."""

    def __init__(self, config: Config) -> None:
        """Load the local Whisper model (downloads on first run). Raises if faster-whisper is missing."""
        # Windows without Developer Mode can't create symlinks; the HF cache still works.
        os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
        from faster_whisper import WhisperModel

        self.config = config
        self.engine = str(config.get("stt.engine", "gemini")).lower()
        self.last_language: str = "en"
        self._client = None
        models_dir = config.path("paths.models_dir") / "whisper"
        models_dir.mkdir(parents=True, exist_ok=True)
        self.language = config.get("whisper.language") or None
        self.beam_size = int(config.get("whisper.beam_size", 5))
        self.vad_filter = bool(config.get("whisper.vad_filter", True))
        model_name = str(config.get("whisper.model"))
        logger.info("Loading Whisper model '{}' (first run downloads it)...", model_name)
        self.model = WhisperModel(
            model_name,
            device=str(config.get("whisper.device", "cpu")),
            compute_type=str(config.get("whisper.compute_type", "int8")),
            download_root=str(models_dir),
        )
        logger.info("Whisper model ready (speech-to-text engine: {})", self.engine)

    # --------------------------------------------------------------- cloud
    def _cloud(self, audio: np.ndarray) -> tuple[str, str] | None:
        """Transcribe with Gemini via the brain's OpenAI-compatible endpoint; None on any failure."""
        from core.llm import get_ladder

        ladder = get_ladder(self.config)
        if not ladder.available(require_audio=True):
            return None
        try:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(int(self.config.get("voice.sample_rate", 16000)))
                w.writeframes(np.asarray(audio, dtype=np.int16).tobytes())
            data = base64.b64encode(buf.getvalue()).decode()
            # Same fallback chain as the brain (core/llm.py), Gemini (audio-capable) models only.
            reply, _rung = ladder.create_sync(
                require_audio=True,
                timeout=float(self.config.get("stt.cloud_timeout_seconds", 6)),
                max_rungs=int(self.config.get("stt.max_cloud_models", 2)),
                rest_on_timeout=False,  # a slow audio upload mustn't bench the brain's model
                max_tokens=int(self.config.get("stt.max_tokens", 400)),
                temperature=0,
                messages=[{"role": "user", "content": [
                    {"type": "text", "text": str(self.config.get("stt.prompt"))},
                    {"type": "input_audio", "input_audio": {"data": data, "format": "wav"}},
                ]}],
            )
            raw = (reply.choices[0].message.content or "").strip()
            raw = raw[raw.find("{"): raw.rfind("}") + 1] if "{" in raw else raw
            parsed = json.loads(raw)
            text = str(parsed.get("text") or "").strip()
            lang = str(parsed.get("language") or "en").lower()[:2]
            return text, (lang if lang in ("en", "ur", "hi") else "en")
        except Exception as exc:
            logger.warning("Cloud speech-to-text failed ({}); using local Whisper", str(exc)[:200])
            return None

    # --------------------------------------------------------------- local
    def _local(self, audio: np.ndarray) -> tuple[str, str]:
        """Transcribe on the CPU with faster-whisper."""
        float_audio = audio.astype(np.float32) / 32768.0
        segments, info = self.model.transcribe(
            float_audio,
            language=self.language,
            beam_size=self.beam_size,
            vad_filter=self.vad_filter,
            without_timestamps=True,           # faster; JARVIS only needs the text
            condition_on_previous_text=False,  # each request stands alone
        )
        text = " ".join(seg.text.strip() for seg in segments).strip()
        lang = script_language(text) or str(getattr(info, "language", "en") or "en")
        if lang == "hi" and str(self.config.get("languages.hindustani_default", "ur")) == "ur" and not _DEVANAGARI.search(text):
            lang = "ur"
        return text, (lang if lang in ("en", "ur", "hi") else "en")

    def transcribe(self, audio: np.ndarray) -> str:
        """Transcribe int16 16 kHz audio and return the text ('' on failure or silence)."""
        if audio is None or len(audio) == 0:
            return ""
        try:
            result = self._cloud(audio) if self.engine == "gemini" else None
            text, lang = result if result else self._local(audio)
            self.last_language = lang
            if lang != "en":
                logger.info("Heard {} speech", {"ur": "Urdu", "hi": "Hindi"}.get(lang, lang))
            return text
        except Exception as exc:
            logger.error("Transcription failed: {}", exc)
            return ""
