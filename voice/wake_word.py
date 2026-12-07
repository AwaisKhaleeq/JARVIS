"""
voice/wake_word.py — "hey jarvis" wake-word detection with OpenWakeWord.

OpenWakeWord ships a pre-trained "hey_jarvis" model. The configured wake word
(`jarvis.wake_word`, "hey jarvis") is turned into that model name. On Windows
the ONNX runtime is used (tflite is Linux-only). Models are downloaded
automatically the first time.

You can also train your own model (e.g. just "jarvis") and point
`voice.wake_word_model_path` at the .onnx file.

The detector is fed 80 ms frames (1280 samples @ 16 kHz) by voice/pipeline.py,
which captures from the SoundPeats microphone.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
from loguru import logger

from core.config import Config


class WakeWordDetector:
    """Wraps an OpenWakeWord model and returns True when the wake word is heard."""

    def __init__(self, config: Config) -> None:
        """Download (if needed) and load the wake word model. Raises if openwakeword is missing."""
        from openwakeword.model import Model

        self.threshold = float(config.get("voice.wake_word_threshold", 0.5))
        custom_path = str(config.get("voice.wake_word_model_path") or "").strip()

        if custom_path:
            model_ref = str(config.root / custom_path) if not Path(custom_path).is_absolute() else custom_path
        else:
            model_ref = self._pretrained_name(config.get("jarvis.wake_word"))
            try:
                from openwakeword.utils import download_models

                download_models(model_names=[model_ref])
            except Exception as exc:
                logger.warning("OpenWakeWord model download skipped/failed ({}); trying bundled models", exc)

        try:
            self.model = Model(wakeword_models=[model_ref], inference_framework="onnx")
        except TypeError:
            # Older openwakeword (<0.6) used different argument names.
            self.model = Model(wakeword_model_paths=[model_ref])
        self.model_ref = model_ref
        logger.info("Wake word model loaded: {} (threshold {})", model_ref, self.threshold)

    @staticmethod
    def _pretrained_name(wake_word: object) -> str:
        """
        jarvis.wake_word may list several names ("hey jarvis/ Hey Jay/ Jay/ Jarvis"). OpenWakeWord
        only ships "hey_jarvis", so pick the first listed name it has a model for; the other names
        are heard by voice/phrase_wake.py (voice.wake_phrases).
        """
        import re

        try:
            from openwakeword import MODELS
            known = set(MODELS)
        except Exception:
            known = {"hey_jarvis"}
        for name in re.split(r"[/,|]", str(wake_word or "")):
            ref = "_".join(name.strip().lower().split())
            if ref in known:
                return ref
        return "hey_jarvis"

    def detect(self, frame: np.ndarray) -> bool:
        """Feed one 1280-sample int16 frame; return True if the wake word score passes the threshold."""
        try:
            scores = self.model.predict(frame)
            best = max(scores.values()) if scores else 0.0
            if best >= self.threshold:
                logger.debug("Wake word score {:.2f}", best)
                return True
        except Exception as exc:
            logger.error("Wake word inference failed: {}", exc)
        return False

    def reset(self) -> None:
        """Clear the model's internal audio buffer so it doesn't re-trigger on old audio."""
        try:
            self.model.reset()
        except Exception as exc:
            logger.debug("Wake word reset failed: {}", exc)
