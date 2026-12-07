"""
scripts/list_audio_devices.py — show every audio device and which ones JARVIS picks.

    python main.py devices

Use this to check how Windows names your SoundPeats C30 and, if needed, set
`jarvis.audio_device_hint` in config.yaml to a part of that name.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  — re-runs with the project .venv if needed

from core.config import load_config  # noqa: E402
from voice.audio import find_device, list_devices  # noqa: E402


def main() -> None:
    """Print a device table and the selected input/output devices."""
    config = load_config()
    print(f"{'idx':>4}  {'in':>3} {'out':>3}  {'host api':<20} name")
    for d in list_devices():
        print(f"{d['index']:>4}  {d['inputs']:>3} {d['outputs']:>3}  {d['hostapi']:<20} {d['name']}")
    print()
    print("Hint:", config.get("jarvis.audio_device_hint"), "| fallbacks:", config.get("audio.fallback_hints"))
    print("Selected input :", find_device(config, "input"), "(None = Windows default)")
    print("Selected output:", find_device(config, "output"), "(None = Windows default)")


if __name__ == "__main__":
    main()
