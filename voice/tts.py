"""
voice/tts.py — text-to-speech with Piper, fully local.

Loads the Piper voice set in config.yaml (`piper.model_path`, default the deep
British male voice en_GB-alan-medium). If the .onnx file is missing it is
downloaded automatically from the official rhasspy/piper-voices repository.

Supports both piper-tts APIs:
  * 1.2.x — PiperVoice.synthesize_stream_raw(text)
  * 1.3+  — PiperVoice.synthesize(text, syn_config) -> AudioChunk iterator

voice/pipeline.py calls `speak()` once per sentence while the LLM is still
streaming, so JARVIS starts talking before the full reply is generated.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

import numpy as np
from loguru import logger

from core.config import Config
from voice.audio import play_audio, stop_playback

_MARKDOWN_CHARS = re.compile(r"[*_#`>|~]")
_URLS = re.compile(r"https?://\S+")
_WHITESPACE = re.compile(r"\s+")
_PHRASES_WARMED = False  # the fixed lines are recorded once per process, not per TextToSpeech
_PLACEHOLDER = re.compile(r"\{[^}]*\}")


def voice_download_urls(base_url: str, voice_name: str) -> tuple[str, str]:
    """
    Build the .onnx and .onnx.json URLs for a Piper voice name.

    "en_GB-alan-medium" -> {base}/en/en_GB/alan/medium/en_GB-alan-medium.onnx
    """
    locale, speaker, quality = voice_name.split("-", 2)
    family = locale.split("_")[0]
    stem = f"{base_url.rstrip('/')}/{family}/{locale}/{speaker}/{quality}/{voice_name}"
    return f"{stem}.onnx", f"{stem}.onnx.json"


def ensure_voice_model(config: Config) -> Path:
    """Return the Piper model path, downloading the voice files first if they are missing."""
    model_path = config.path("piper.model_path")
    config_path = Path(str(model_path) + ".json")
    if model_path.exists() and config_path.exists():
        return model_path
    model_path.parent.mkdir(parents=True, exist_ok=True)
    onnx_url, json_url = voice_download_urls(str(config.get("piper.download_url_base")),
                                             str(config.get("piper.voice_name")))
    for url, dest in ((onnx_url, model_path), (json_url, config_path)):
        if dest.exists():
            continue
        logger.info("Downloading Piper voice file {} ...", url)
        tmp = dest.with_suffix(dest.suffix + ".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.replace(dest)
    return model_path


def clean_for_speech(text: str) -> str:
    """Strip markdown symbols and URLs so they aren't read aloud."""
    text = _URLS.sub("", text)
    text = _MARKDOWN_CHARS.sub("", text)
    return _WHITESPACE.sub(" ", text).strip()


class TextToSpeech:
    """Synthesises speech with Piper and plays it on the configured output device."""

    def __init__(self, config: Config, output_device: int | None) -> None:
        """Load the Piper voice (downloading it if necessary). Raises if piper is missing."""
        from piper import PiperVoice

        self.output_device = output_device
        self.length_scale = float(config.get("piper.length_scale", 1.0))
        self.speaker_id = config.get("piper.speaker_id")
        model_path = ensure_voice_model(config)
        self.voice = PiperVoice.load(str(model_path))
        self.sample_rate = int(self.voice.config.sample_rate)
        self._legacy_api = hasattr(self.voice, "synthesize_stream_raw")
        # Urdu / Hindi replies (Piper has no Urdu voice): languages.voices in config.yaml
        self.neural_voices = {k: str(v) for k, v in (config.get("languages.voices") or {}).items() if v}
        # tts.engine: gemini = the same voice as Gemini Live (Charon) everywhere; piper = local voice only
        self.config = config
        self.engine = str(config.get("tts.engine", "gemini")).lower()
        self._genai: dict[str, object] = {}       # one client per Gemini key
        self._gemini_down_until = 0.0             # after a full failure, skip Gemini briefly (no 10 s wait per line)
        self._cache_on = bool(config.get("tts.phrase_cache", True))
        self._cache_dir = config.path("paths.models_dir") / "voice_cache"
        self.neural_rate = str(config.get("languages.voice_rate", "+15%"))
        if self.neural_voices and config.get("languages.warm_up", True):
            import threading

            def warm() -> None:
                """First edge-tts request is slow (imports + connection); pay it at startup, not mid-reply."""
                try:
                    self._neural("جی", next(iter(self.neural_voices.values())))
                except Exception as exc:
                    logger.debug("Neural voice warm-up failed: {}", exc)

            threading.Thread(target=warm, name="jarvis-tts-warmup", daemon=True).start()
        logger.info("Piper voice loaded: {} ({} Hz)", model_path.name, self.sample_rate)
        self._warm_phrases()

    # ------------------------------------------------------------ Gemini voice
    def _gemini_keys(self) -> list[str]:
        """GEMINI_API_KEY first, then the backups in brain_fallback.gemini_key_envs (a rate-limited key hands over)."""
        names = [str(self.config.get("groq.api_key_env") or "")]
        names += [str(k) for k in (self.config.get("brain_fallback.gemini_key_envs") or [])]
        keys: list[str] = []
        for name in names:
            key = os.environ.get(name, "").strip() if name else ""
            if key and key not in keys:
                keys.append(key)
        return keys

    def _voice_name(self) -> str:
        return str(self.config.get("tts.gemini_voice") or self.config.get("live.voice_name") or "Charon")

    def _cache_path(self, text: str) -> Path:
        digest = hashlib.sha1(f"{self._voice_name()}|{self.sample_rate}|{text}".encode("utf-8")).hexdigest()[:20]
        return self._cache_dir / f"{digest}.npy"

    def _cached(self, text: str) -> np.ndarray | None:
        """A line already recorded in the Gemini voice (so it plays in Charon even when Google is down)."""
        if not self._cache_on:
            return None
        path = self._cache_path(text)
        if not path.exists():
            return None
        try:
            return np.load(path).astype(np.int16)
        except Exception:
            return None

    def _store(self, text: str, audio: np.ndarray) -> None:
        """Keep short lines (the ones that repeat) for next time."""
        if not self._cache_on or len(text) > 160 or not len(audio):
            return
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._cache_path(text).with_suffix(".part.npy")
            np.save(tmp, audio.astype(np.int16))
            tmp.replace(self._cache_path(text))
        except Exception as exc:
            logger.debug("Voice cache write failed: {}", exc)

    def _fixed_phrases(self) -> list[str]:
        """Lines JARVIS says itself when Live is slow or silent (config live.*), without {placeholders}."""
        live = dict(self.config.get("live") or {})
        lines = [live.get("hold_message"), live.get("silent_fallback"), live.get("strong_switch_message")]
        lines += list((live.get("spoken_results") or {}).values())
        lines += [self.config.get("tts.extra_cached_phrases") or []]
        out: list[str] = []
        for line in lines:
            for item in (line if isinstance(line, list) else [line]):
                text = clean_for_speech(str(item or ""))
                if text and not _PLACEHOLDER.search(text) and text not in out:
                    out.append(text)
        return out

    def _warm_phrases(self) -> None:
        """Record the fixed lines in the Gemini voice in the background, once (later runs read the cache)."""
        global _PHRASES_WARMED
        wants_gemini = self.engine == "gemini" or str(self.config.get("live.fallback_voice", "")).lower() == "gemini"
        if _PHRASES_WARMED or not self._cache_on or not wants_gemini:
            return
        _PHRASES_WARMED = True
        missing = [t for t in self._fixed_phrases() if not self._cache_path(t).exists()]
        if not missing:
            return

        def record() -> None:
            done = 0
            for text in missing:
                audio = self._gemini(text, quiet=True)
                if audio is not None:
                    self._store(text, audio)
                    done += 1
                time.sleep(1.0)  # gentle on the free-tier rate limit
            logger.info("Recorded {}/{} fixed lines in the {} voice", done, len(missing), self._voice_name())

        threading.Thread(target=record, name="jarvis-tts-phrases", daemon=True).start()

    def _gemini(self, text: str, quiet: bool = False) -> np.ndarray | None:
        """
        Gemini text-to-speech with the Live voice (tts.gemini_voice, default = live.voice_name), so the
        backup voice path and announcements sound exactly like Live. Tries every Gemini key and model;
        None on failure (-> Piper), and then Gemini is skipped for tts.gemini_retry_seconds so each
        following line doesn't wait out the timeout again.
        """
        if time.monotonic() < self._gemini_down_until:
            return None
        keys = self._gemini_keys()
        if not keys:
            return None
        try:
            from google import genai
            from google.genai import types
        except Exception as exc:
            logger.debug("Gemini TTS unavailable: {}", exc)
            return None
        voice = self._voice_name()
        for model in self.config.get("tts.gemini_models") or ["gemini-2.5-flash-preview-tts"]:
            for key in keys:
                try:
                    client = self._genai.get(key)
                    if client is None:
                        client = genai.Client(api_key=key, http_options=types.HttpOptions(
                            timeout=int(float(self.config.get("tts.gemini_timeout_seconds", 10)) * 1000)))
                        self._genai[key] = client
                    reply = client.models.generate_content(
                        model=str(model), contents=text, config=types.GenerateContentConfig(
                            response_modalities=["AUDIO"], speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)))))
                    blob = reply.candidates[0].content.parts[0].inline_data
                    rate = int((re.search(r"rate=(\d+)", blob.mime_type or "") or [0, 24000])[1])
                    pcm = np.frombuffer(blob.data, dtype=np.int16)
                    if rate != self.sample_rate:
                        from scipy.signal import resample_poly

                        g = np.gcd(self.sample_rate, rate)
                        pcm = np.clip(resample_poly(pcm.astype(np.float32), self.sample_rate // g, rate // g),
                                      -32768, 32767).astype(np.int16)
                    return pcm
                except Exception as exc:
                    text_exc = str(exc)
                    logger.debug("Gemini TTS model {} failed: {}", model, text_exc[:120])
                    if not re.search(r"429|RESOURCE_EXHAUSTED|quota|rate|API key|401|403|PERMISSION", text_exc, re.I):
                        break  # overloaded / timed out: another key won't help this model
        self._gemini_down_until = time.monotonic() + float(self.config.get("tts.gemini_retry_seconds", 60))
        if not quiet:
            logger.info("Gemini voice unavailable; using Piper for unrecorded lines for the next {:.0f}s",
                        float(self.config.get("tts.gemini_retry_seconds", 60)))
        return None

    def _neural(self, text: str, voice: str) -> np.ndarray:
        """Urdu / Hindi: Microsoft's free neural voices via edge-tts (online), as int16 at self.sample_rate."""
        import asyncio
        import io

        import edge_tts
        from faster_whisper import decode_audio

        async def fetch() -> bytes:
            """Stream the MP3 from the service."""
            parts: list[bytes] = []
            async for chunk in edge_tts.Communicate(text, voice, rate=self.neural_rate).stream():
                if chunk.get("type") == "audio":
                    parts.append(chunk["data"])
            return b"".join(parts)

        mp3 = asyncio.run(fetch())
        audio = decode_audio(io.BytesIO(mp3), sampling_rate=self.sample_rate)
        return (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)

    def synthesize(self, text: str, engine: str | None = None) -> np.ndarray:
        """
        Convert text to int16 mono samples at `self.sample_rate` (Urdu/Hindi script -> neural voice).
        `engine` overrides tts.engine for this call ("piper" = local and instant).
        """
        text = clean_for_speech(text)
        if not text:
            return np.zeros(0, dtype=np.int16)
        if (engine or self.engine) == "gemini":
            audio = self._cached(text)  # recorded earlier in Charon: instant, and works with Google down
            if audio is not None:
                return audio
            audio = self._gemini(text)  # the same voice as Gemini Live (Charon), in any language
            if audio is not None:
                if text in self._fixed_phrases():  # only the repeating lines are kept, so the cache stays small
                    self._store(text, audio)
                return audio
        from voice.stt import script_language

        lang = script_language(text)
        voice = self.neural_voices.get(lang) if lang else None
        if voice:
            try:
                return self._neural(text, voice)
            except Exception as exc:
                logger.warning("{} voice unavailable ({}); can't speak this sentence", lang, exc)
                return np.zeros(0, dtype=np.int16)
        if self._legacy_api:
            raw = b"".join(self.voice.synthesize_stream_raw(
                text, speaker_id=self.speaker_id, length_scale=self.length_scale))
            return np.frombuffer(raw, dtype=np.int16)

        from piper import SynthesisConfig

        syn_config = SynthesisConfig(speaker_id=self.speaker_id, length_scale=self.length_scale)
        chunks: list[np.ndarray] = []
        for chunk in self.voice.synthesize(text, syn_config=syn_config):
            arr = getattr(chunk, "audio_int16_array", None)
            if arr is None:
                arr = np.frombuffer(chunk.audio_int16_bytes, dtype=np.int16)
            chunks.append(np.asarray(arr, dtype=np.int16).reshape(-1))
        return np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)

    def speak(self, text: str) -> None:
        """Synthesise and play `text`, blocking until done. Errors are logged, never raised."""
        try:
            audio = self.synthesize(text)
            play_audio(audio, self.sample_rate, self.output_device)
        except Exception as exc:
            logger.error("TTS failed: {}", exc)

    @staticmethod
    def stop() -> None:
        """Interrupt current playback immediately."""
        stop_playback()
