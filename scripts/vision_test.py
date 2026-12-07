"""
scripts/vision_test.py — test each screen-vision component on its own.

    python main.py test vision capture    # screenshot -> logs/vision/test_capture.png, print resolution
    python main.py test vision ocr        # screenshot -> OCR -> print the text
    python main.py test vision describe   # screenshot -> moondream2 -> print the description
    python main.py test vision all        # all three in sequence

Runs fully locally. The only file written is logs/vision/test_capture.png
(capture test). The first `ocr` run downloads the easyocr models (~100 MB)
and the first `describe` run downloads moondream2 (~3.7 GB) into models/.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

from core.config import load_config  # noqa: E402
from core.logger import setup_logging  # noqa: E402


def test_capture() -> bool:
    """Capture one screenshot, save it to logs/vision/test_capture.png, print the resolution."""
    from vision import capture

    started = time.perf_counter()
    frame = capture.capture_screen()
    elapsed = time.perf_counter() - started
    height, width = frame.shape[:2]
    path = capture.save_debug_frame(frame, "test_capture", timestamp=False)
    print(f"  [OK] captured {width}x{height} in {elapsed * 1000:.0f} ms -> {path}")
    return True


def test_ocr() -> bool:
    """Capture the screen and print the OCR text."""
    from vision import capture, ocr

    frame = capture.capture_screen()
    started = time.perf_counter()
    text = ocr.extract_text(frame)
    elapsed = time.perf_counter() - started
    if ocr.load_error():
        print(f"  [FAIL] OCR unavailable: {ocr.load_error()}")
        return False
    print(f"  [OK] OCR took {elapsed:.1f}s (includes model load on the first run), {len(text)} characters:")
    print("  " + ("\n  ".join(text.splitlines()[:40]) if text else "(no text found)"))
    return True


def test_describe() -> bool:
    """Capture the screen and print moondream2's description."""
    from vision import capture, describer

    frame = capture.capture_screen()
    started = time.perf_counter()
    model, _ = describer.load_model()
    if model is None:
        print(f"  [FAIL] describer unavailable: {describer.load_error()}")
        return False
    print(f"  model ready in {time.perf_counter() - started:.1f}s")
    started = time.perf_counter()
    text = describer.describe_screen(frame)
    print(f"  [{'OK' if text else 'FAIL'}] description in {time.perf_counter() - started:.1f}s: {text or '(empty)'}")
    return bool(text)


TESTS = {"capture": test_capture, "ocr": test_ocr, "describe": test_describe}


def main() -> int:
    """Run the selected test(s); exit 0 only if all pass."""
    config = load_config()
    setup_logging(config)
    from vision import CFG

    CFG.configure(config)
    parser = argparse.ArgumentParser(description="Test JARVIS screen vision components")
    parser.add_argument("component", choices=[*TESTS, "all"])
    args = parser.parse_args()

    names = list(TESTS) if args.component == "all" else [args.component]
    results = {}
    for name in names:
        print(f"\n[{name}]")
        try:
            results[name] = TESTS[name]()
        except Exception as exc:
            print(f"  [FAIL] {type(exc).__name__}: {exc}")
            results[name] = False
    print("\nSummary:", ", ".join(f"{n} {'OK' if ok else 'FAILED'}" for n, ok in results.items()))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
