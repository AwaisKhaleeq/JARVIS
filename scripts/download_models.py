"""
scripts/download_models.py — pre-download every local voice model.

Run once after `pip install -r requirements.txt`:

    python main.py models

Downloads (into paths.models_dir / library caches):
  * the Piper voice from config.yaml (piper.voice_name)
  * the faster-whisper model (whisper.model)
  * the OpenWakeWord "hey jarvis" model + its feature models

Without this, JARVIS downloads them on first start (it just takes longer).
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed

from core.config import load_config  # noqa: E402


def main() -> int:
    """Download all models; return a process exit code (0 = all succeeded)."""
    config = load_config()
    failures = 0

    print("[1/3] Piper voice...")
    try:
        from voice.tts import ensure_voice_model

        print("      ->", ensure_voice_model(config))
    except Exception as exc:
        failures += 1
        print("      FAILED:", exc)

    print("[2/3] Whisper model...")
    try:
        from voice.stt import SpeechToText

        SpeechToText(config)
        print("      -> ok")
    except Exception as exc:
        failures += 1
        print("      FAILED:", exc)

    print("[3/3] OpenWakeWord model...")
    try:
        from voice.wake_word import WakeWordDetector

        print("      ->", WakeWordDetector(config).model_ref)
    except Exception as exc:
        failures += 1
        print("      FAILED:", exc)

    print("Done." if not failures else f"Finished with {failures} failure(s).")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
