"""
scripts/vision_status.py — check that every screen-vision component is installed and working.

    python scripts/vision_status.py

Example:
    [JARVIS] Vision status:
      Screen capture (mss)     ✓ working  — 1920x1080 @ monitor 0
      OCR (easyocr)            ✓ installed — model not yet loaded (lazy)
      Describer (moondream2)   ✓ installed — model not yet loaded (lazy)
      Vision inject            ✓ enabled

Takes one screenshot in memory to test capture (nothing is saved or sent)
and never loads the OCR or moondream2 models.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402
from skills._common import _safe_print  # noqa: E402


def _row(label: str, ok: bool, detail: str) -> None:
    """Print one aligned status row."""
    _safe_print(f"  {label:<24} {'✓' if ok else '✗'} {detail}")


def main() -> int:
    """Print the status table; exit 1 if capture doesn't work while vision is enabled."""
    config = load_config()
    setup_logging(config)
    from vision import CFG

    CFG.configure(config)
    enabled = bool(config.get("vision.enabled", False))
    models_dir = config.path("paths.models_dir")
    _safe_print(f"[{config.get('jarvis.name')}] Vision status:" + ("" if enabled else "  (vision.enabled: false)"))

    capture_ok = False
    try:
        from vision import capture

        index = int(config.get("vision.monitor_index", 0))
        frame = capture.capture_screen(index)
        height, width = frame.shape[:2]
        capture_ok = True
        _row("Screen capture (mss)", True, f"working  — {width}x{height} @ monitor {index}")
    except Exception as exc:
        _row("Screen capture (mss)", False, f"failed — {type(exc).__name__}: {exc}")

    if importlib.util.find_spec("easyocr") is None:
        _row("OCR (easyocr)", False, "not installed — pip install easyocr")
    else:
        downloaded = any((models_dir / "easyocr").glob("*.pth"))
        state = "model files downloaded" if downloaded else "model downloads on first use (~100 MB)"
        flag = "" if config.get("vision.ocr_enabled", True) else " — turned off (vision.ocr_enabled: false)"
        _row("OCR (easyocr)", True, f"installed — not yet loaded (lazy), {state}{flag}")

    if importlib.util.find_spec("torch") is None or importlib.util.find_spec("transformers") is None:
        _row("Describer (moondream2)", False, "not installed — install torch + transformers (README Phase 5)")
    else:
        import torch

        device = "CUDA GPU" if torch.cuda.is_available() else "CPU"
        repo = str(config.get("vision.describer_model", "")).replace("/", "--")
        repo_dir = models_dir / "huggingface" / f"models--{repo}"
        # Finished downloads appear as snapshot files; partial ones stay as *.incomplete blobs.
        complete = any(repo_dir.glob("snapshots/*/*.safetensors"))
        partial = any(repo_dir.glob("blobs/*.incomplete"))
        state = ("weights downloaded" if complete and not partial
                 else "weights partially downloaded — finishes on first use" if partial or repo_dir.exists()
                 else "weights download on first use (~3.7 GB)")
        flag = "" if config.get("vision.describer_enabled", True) else " — turned off (vision.describer_enabled: false)"
        _row("Describer (moondream2)", True, f"installed — not yet loaded (lazy), {state}, runs on {device}{flag}")

    inject = bool(config.get("vision.inject_into_prompt", False))
    _row("Vision inject", inject and enabled, "enabled" if inject and enabled else "disabled")
    return 0 if (capture_ok or not enabled) else 1


if __name__ == "__main__":
    raise SystemExit(main())
